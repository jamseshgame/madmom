"""S3 engine: `harmonic-cluster` — one pitch per *kind* of note, not per note.

A lane chart needs to know two things about each note: is it the same thing
the player just hit, and if not, did it go up or down. Per-note pitch
trackers answer neither reliably on a guitar stem: pyin is unvoiced on most
strummed or distorted notes, and polyphonic transcription reports a
different subset of a chord's notes on every strum, so the lanes jitter
while the guitarist is holding one chord.

This engine first asks "which notes sound the same?" and only then "what
pitch is that sound?":

  1. each onset gets a spectrum: the constant-Q magnitude averaged from just
     after the attack to the next onset (at most 300 ms);
  2. the spectra are clustered (average linkage, cosine distance, cut at
     `cluster_distance`), so every strum of one chord and every repeat of
     one riff note lands in one cluster;
  3. each cluster gets a single pitch from its *mean* spectrum — the lowest
     strong peak of a harmonic-summation salience, i.e. the root of a chord
     or the fundamental of a single note. Averaging tens of notes is what
     makes that estimate stable.

Every note of a cluster reports the same `dominant_midi`, so the lane engine
keeps the lane while the chord holds and moves it when the chord changes.

Muted strums ("chucks" between funk stabs, the scratches inside a strumming
pattern) are clicks with no pitch of their own; a charter keeps them on the
lane the hand is already on. A note that dies within `ghost_max_ms` is
flagged `ghost` and reports the pitch of the last real note.
The engine also emits `duration_s` (how long the note rings, for sustains)
`velocity` (relative loudness) and, after the `onset-cnn` detector, `strike`
(its confidence that a note was struck there, which decides what survives
thinning).

librosa + scipy only.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Callable

import numpy as np

from ..audio_io import load_audio
from ..registry import EngineSpec, Stage, register_engine


_PARAMS_SCHEMA = {
    'cluster_distance': {'type': 'number', 'min': 0.02, 'max': 0.4, 'step': 0.01, 'default': 0.10,
                         'label': 'Cluster cut (cosine distance; lower = more distinct notes)'},
    'window_ms': {'type': 'number', 'min': 60, 'max': 600, 'step': 10, 'default': 300,
                  'label': 'Longest stretch of a note used for its spectrum (ms)'},
    'salience_floor': {'type': 'number', 'min': 0.2, 'max': 0.95, 'step': 0.05, 'default': 0.5,
                       'label': 'A peak counts as the root when this strong vs the strongest'},
    'ghost_max_ms': {'type': 'number', 'min': 0, 'max': 200, 'step': 5, 'default': 70,
                     'label': 'A note gone within this time is a muted strum: it keeps the previous pitch (ms)'},
    'sustain_decay': {'type': 'number', 'min': 0.05, 'max': 0.9, 'step': 0.05, 'default': 0.3,
                      'label': 'A note has ended when its level falls to this fraction of its peak'},
    'voice': {'type': 'enum', 'options': ['root', 'top'], 'default': 'root',
              'label': 'Which line to follow: root = the chord root; top = the higher guitar over a rhythm guitar'},
    'top_min_midi': {'type': 'number', 'min': 48, 'max': 76, 'step': 1, 'default': 60,
                     'label': 'voice = top: lowest pitch that counts as the higher line (MIDI; 60 = middle C)'},
    'top_share': {'type': 'number', 'min': 0.1, 'max': 1.0, 'step': 0.05, 'default': 0.5,
                  'label': 'voice = top: a note belongs to the higher line when its new upper note is this strong '
                           'vs the strongest new note'},
    'rhythm_duck': {'type': 'number', 'min': 0.0, 'max': 1.0, 'step': 0.05, 'default': 0.5,
                    'label': 'voice = top: loudness factor for strums with no upper note (they are thinned first)'},
}

_SR = 22050
_HOP = 256
_BPO = 36  # three bins per semitone
_OCTAVES = 6
_MIDI_LOW = 39.0  # MIDI pitch of CQT bin 0 (one semitone under a guitar's low E)
_MAX_CLUSTER_NOTES = 4000
_TOP_CLUSTER_BASE = 100000  # cluster ids of the higher line (voice = top) start here


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace('+00:00', 'Z')


def cqt_magnitude(y: np.ndarray, sr: int) -> np.ndarray:
    import librosa

    fmin = float(librosa.midi_to_hz(_MIDI_LOW))
    return np.abs(librosa.cqt(y, sr=sr, hop_length=_HOP, fmin=fmin,
                              n_bins=_BPO * _OCTAVES, bins_per_octave=_BPO)).astype(np.float32)


def harmonic_salience(spec: np.ndarray, harmonics: int = 5) -> np.ndarray:
    """Sum each bin with its first few harmonics (weighted 1/k): energy at a
    fundamental's bin is reinforced, energy at a lone overtone is not."""
    sal = np.zeros_like(spec, dtype=np.float64)
    n = spec.shape[0]
    for k in range(1, harmonics + 1):
        shift = int(round(_BPO * np.log2(k)))
        if shift < n:
            sal[:n - shift] += spec[shift:] / k
    return sal


def root_pitch(mean_spec: np.ndarray, floor: float = 0.5) -> tuple[float, float]:
    """(MIDI pitch, confidence) of the lowest strong salience peak."""
    sal = harmonic_salience(mean_spec)
    top = float(sal.max())
    if top <= 0:
        return float('nan'), 0.0
    thr = floor * top
    for k in range(1, len(sal) - 1):
        if sal[k] >= thr and sal[k] >= sal[k - 1] and sal[k] >= sal[k + 1]:
            return _MIDI_LOW + k / (_BPO / 12.0), float(min(1.0, sal[k] / top))
    return _MIDI_LOW + float(np.argmax(sal)) / (_BPO / 12.0), 1.0


# Weights of fullness, ring, level and "the pitch moved", fitted on the Expert charts of 19 Harmonix songs.
_CHORD_WEIGHTS = (1.0, 0.4, 0.3, -0.36)


def chord_scores(cqt: np.ndarray, times: np.ndarray, levels: np.ndarray, durations: np.ndarray,
                 midis: list[int | None]) -> list[float | None]:
    """How much each note sounds like a strummed chord and not one string,
    against the other notes of the same stem (0 = a typical note).

    Fullness is the flatness of the semitone power spectrum just after the
    strike: the overtones of several strings fill most of the spectrum, one
    string leaves most of it empty. Chords also ring longer, sound louder and
    repeat the pitch before them more often than the notes of a moving line.
    Every term is a z-score within the stem, because distortion shifts all
    of them from one recording to the next; the score ranks the notes of a
    song and says nothing about how many of them are chords."""
    n = len(times)
    if n < 8:
        return [None] * n
    frame_s = _HOP / _SR
    n_frames = cqt.shape[1]
    per_semitone = _BPO // 12
    full = np.full(n, np.nan)
    for i, t in enumerate(times):
        t_next = float(times[i + 1]) if i + 1 < n else float('inf')
        a = min(n_frames - 1, int(round((t + 0.02) / frame_s)))
        b = max(a + 2, min(n_frames, int(round(min(t_next - 0.010, t + 0.14) / frame_s))))
        power = (cqt[:, a:b].astype(np.float64).mean(axis=1) ** 2).reshape(-1, per_semitone).sum(axis=1)
        if power.sum() > 0:
            full[i] = float(np.exp(np.mean(np.log(power + 1e-12))) / (power.mean() + 1e-12))
    heard = np.isfinite(full)
    if heard.sum() < 8:
        return [None] * n
    moved = np.array([float(i > 0 and midis[i] != midis[i - 1]) for i in range(n)])
    level = np.log10(np.asarray(levels, dtype=np.float64) + 1e-9)
    terms = (full, np.asarray(durations, dtype=np.float64), level, moved)
    score = np.zeros(n)
    for weight, values in zip(_CHORD_WEIGHTS, terms):
        spread = float(values[heard].std())
        if spread > 0:
            score += weight * (values - float(values[heard].mean())) / spread
    return [float(score[i]) if heard[i] else None for i in range(n)]


def note_features(cqt: np.ndarray, times: np.ndarray, window_s: float,
                  decay: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per onset: mean spectrum, level, ring-out duration (s)."""
    n_frames = cqt.shape[1]
    frame_s = _HOP / _SR
    level = cqt.astype(np.float64).sum(axis=0)
    spectra = np.zeros((len(times), cqt.shape[0]), dtype=np.float64)
    levels = np.zeros(len(times))
    durations = np.zeros(len(times))
    for i, t in enumerate(times):
        t_next = float(times[i + 1]) if i + 1 < len(times) else float('inf')
        a = min(n_frames - 1, int(round((t + 0.015) / frame_s)))
        b = int(round((min(t_next - 0.010, t + window_s)) / frame_s))
        b = max(a + 2, min(n_frames, b))
        seg = cqt[:, a:b]
        if seg.shape[1] == 0:
            continue
        spectra[i] = seg.mean(axis=1)
        levels[i] = float(level[a:b].mean())
        # Ring-out: first frame under `decay` × the note's own peak, looking
        # no further than the next onset (the lane engine trims the tail).
        peak = float(level[a:min(n_frames, a + 8)].max())
        end = n_frames if t_next == float('inf') else min(n_frames, int(round(t_next / frame_s)))
        tail = level[a:end]
        under = np.nonzero(tail < decay * peak)[0]
        stop = int(under[0]) if len(under) else len(tail)
        durations[i] = max(0.0, (a + stop) * frame_s - t)
    return spectra, levels, durations


def cluster_spectra(spectra: np.ndarray, distance: float) -> np.ndarray:
    """Cluster label per note (labels are arbitrary positive ints)."""
    from scipy.cluster.hierarchy import fcluster, linkage

    n = len(spectra)
    if n == 0:
        return np.zeros(0, dtype=np.int64)
    # Semitone resolution + log compression: robust to tuning drift and to
    # how hard a note was hit; unit length so cosine distance compares shape.
    semis = spectra.reshape(n, -1, _BPO // 12).sum(axis=2)
    x = np.log1p(20.0 * semis / (float(semis.max()) + 1e-9))
    norm = np.linalg.norm(x, axis=1, keepdims=True)
    silent = norm[:, 0] < 1e-9
    x = x / np.maximum(norm, 1e-9)
    labels = np.zeros(n, dtype=np.int64)
    # A note with no energy has no direction to compare (cosine distance is
    # NaN): it keeps label 0 and is left out of the clustering.
    voiced = np.flatnonzero(~silent)
    offset = 0
    # Linkage is O(n²) in memory; very long parts are clustered in blocks.
    for start in range(0, len(voiced), _MAX_CLUSTER_NOTES):
        idx = voiced[start:start + _MAX_CLUSTER_NOTES]
        if len(idx) == 1:
            lab = np.ones(1, dtype=np.int64)
        else:
            lab = fcluster(linkage(x[idx], method='average', metric='cosine'), t=distance, criterion='distance')
        labels[idx] = lab + offset
        offset += int(lab.max())
    return labels


def attack_spectra(cqt: np.ndarray, times: np.ndarray) -> np.ndarray:
    """Per onset: what is newly struck — the spectrum just after the onset
    minus the spectrum just before it, floored at zero."""
    n_frames = cqt.shape[1]
    frame_s = _HOP / _SR
    out = np.zeros((len(times), cqt.shape[0]), dtype=np.float64)
    for i, t in enumerate(times):
        if t >= n_frames * frame_s:
            continue  # past the end of the audio: nothing is struck
        a = min(n_frames - 1, int(round((t + 0.015) / frame_s)))
        b = min(n_frames, a + 8)
        p1 = max(0, int(round((t - 0.015) / frame_s)))
        p0 = max(0, p1 - 7)
        post = cqt[:, a:b].mean(axis=1)
        pre = cqt[:, p0:p1].mean(axis=1) if p1 > p0 else 0.0
        out[i] = np.maximum(0.0, post - pre)
    return out


def follow_top_voice(cqt: np.ndarray, times: np.ndarray, notes: list[dict[str, Any]],
                     params: dict[str, Any]) -> int:
    """Re-pitch `notes` in place to the higher of two guitars in one stem.

    A stem with a rhythm guitar and a riff over it gives `root_pitch` nothing
    but chord roots: the riff's notes are tones of the chord under them, so
    every note of a bar lands in one cluster. Here each onset is asked what
    was *newly struck* at or above `top_min_midi`, with a note discounted when
    it is an overtone (octave, twelfth, double octave) of a stronger lower
    one. An onset whose new upper note is at least `top_share` as strong as
    its strongest new note belongs to the higher line; those are clustered on
    their upper spectrum and take the cluster's strongest pitch. A strum with
    no upper note keeps the line's last pitch and is made quieter
    (`rhythm_duck`), so the density cap drops it before a riff note.

    Only for stems that hold such a second, higher guitar: on a single guitar
    playing below `top_min_midi` this follows overtones. Returns how many
    notes belong to the higher line; under 8 the notes are left as they are.
    """
    if len(times) == 0:
        return 0
    bps = _BPO // 12
    floor = float(params.get('top_min_midi', 60))
    split = int(np.clip(round((floor - _MIDI_LOW) * bps), 0, cqt.shape[0] - bps))
    sal = np.array([harmonic_salience(a) for a in attack_spectra(cqt, times)])
    guarded = sal.copy()
    for semis in (12, 19, 24):
        shift = semis * bps
        lower = np.zeros_like(sal)
        lower[:, shift:] = sal[:, :-shift]
        guarded = np.where(lower > sal, guarded * 0.2, guarded)
    upper = guarded[:, split:]
    upper = upper[:, :(upper.shape[1] // bps) * bps]
    strongest = guarded.max(axis=1)
    share = np.divide(upper.max(axis=1), strongest, out=np.zeros(len(times)), where=strongest > 0)
    in_line = (strongest > 0) & (share >= float(params.get('top_share', 0.5)))
    idx = np.nonzero(in_line)[0]
    if len(idx) < 8:
        return 0
    labels = cluster_spectra(upper[idx], float(params.get('cluster_distance', 0.10)))
    pitch: dict[int, int] = {}
    for lab in np.unique(labels):
        mean = upper[idx][labels == lab].mean(axis=0)
        pitch[int(lab)] = int(np.clip(round(_MIDI_LOW + (split + int(np.argmax(mean))) / bps), 21, 108))
    duck = float(np.clip(float(params.get('rhythm_duck', 0.5)), 0.0, 1.0))
    line = {int(i): int(lab) for i, lab in zip(idx, labels)}
    held, held_cluster = pitch[int(labels[0])], _TOP_CLUSTER_BASE + int(labels[0])
    for i, note in enumerate(notes):
        if i in line:
            held, held_cluster = pitch[line[i]], _TOP_CLUSTER_BASE + line[i]
            note['ghost'] = False
            note['voice'] = 'top'
        else:
            note['velocity'] = float(note['velocity']) * duck
            note['voice'] = 'rhythm'
        note['cluster'] = held_cluster
        note['dominant_midi'] = held
        note['dominant_confidence'] = float(min(1.0, share[i]))
        note['all_pitches_midi'] = [held]
    return len(idx)


def analyse_notes(y: np.ndarray, sr: int, times: np.ndarray, params: dict[str, Any]) -> list[dict[str, Any]]:
    cqt = cqt_magnitude(y, sr)
    spectra, levels, durations = note_features(
        cqt, times, float(params.get('window_ms', 300)) / 1000.0, float(params.get('sustain_decay', 0.3)),
    )
    labels = cluster_spectra(spectra, float(params.get('cluster_distance', 0.10)))
    floor = float(params.get('salience_floor', 0.5))
    pitch_of: dict[int, tuple[float, float]] = {}
    for lab in np.unique(labels):
        if lab == 0:
            pitch_of[0] = (float('nan'), 0.0)
            continue
        pitch_of[int(lab)] = root_pitch(spectra[labels == lab].mean(axis=0), floor)
    loud = float(np.percentile(levels, 95)) if len(levels) else 0.0
    ghost_s = float(params.get('ghost_max_ms', 70)) / 1000.0
    out: list[dict[str, Any]] = []
    held: tuple[int | None, float | None, int] = (None, None, 0)  # last real note: midi, confidence, cluster
    for i, t in enumerate(times):
        midi, conf = pitch_of[int(labels[i])]
        pitched = not np.isnan(midi)
        m = int(np.clip(round(midi), 21, 108)) if pitched else None
        c: float | None = float(conf) if pitched else None
        cluster = int(labels[i])
        ghost = bool(durations[i] < ghost_s or not pitched)
        if ghost and held[0] is not None:
            m, c, cluster = held
        elif not ghost:
            held = (m, c, cluster)
        out.append({
            'time_s': float(t),
            'dominant_midi': m,
            'dominant_confidence': c,
            'polyphony': 1,
            'all_pitches_midi': [m] if m is not None else [],
            'duration_s': float(durations[i]),
            'velocity': float(min(1.0, levels[i] / loud)) if loud > 0 else 0.5,
            'cluster': cluster,
            'ghost': ghost,
        })
    for entry, chordness in zip(out, chord_scores(cqt, times, levels, durations, [e['dominant_midi'] for e in out])):
        if chordness is not None:
            entry['chordness'] = chordness
    # Ghost notes before the first real note take the pitch that follows.
    nxt: tuple[int | None, float | None, int] | None = None
    for entry in reversed(out):
        if not entry['ghost']:
            nxt = (entry['dominant_midi'], entry['dominant_confidence'], entry['cluster'])
        elif entry['dominant_midi'] is None and nxt is not None and nxt[0] is not None:
            entry['dominant_midi'], entry['dominant_confidence'], entry['cluster'] = nxt
            entry['all_pitches_midi'] = [nxt[0]]
    if params.get('voice') == 'top' and out:
        follow_top_voice(cqt, np.asarray(times, dtype=np.float64), out, params)
    return out


def run_harmonic_cluster(
    audio_path: Path,
    upstream: dict,
    params: dict[str, Any],
    on_progress: Callable[[str, int, str], None],
) -> dict[str, Any]:
    if audio_path is None:
        raise ValueError('harmonic-cluster requires a stem audio file')
    onsets = upstream.get('onsets')
    if onsets is None:
        raise ValueError('harmonic-cluster requires upstream onsets')
    struck = sorted(onsets['onsets'], key=lambda o: float(o['time_s']))
    times = np.asarray([float(o['time_s']) for o in struck], dtype=np.float64)
    on_progress('load', 5, 'Loading audio…')
    y, sr = load_audio(audio_path, target_sr=_SR, mono=True)
    on_progress('analyse', 25, f'Clustering {len(times)} notes by sound…')
    per_onset = analyse_notes(y, sr, times, params)
    if onsets.get('engine') == 'onset-cnn':  # a 0-1 activation; other detectors report other scales
        duck = float(np.clip(float(params.get('rhythm_duck', 0.5)), 0.0, 1.0))
        for entry, onset in zip(per_onset, struck):
            conf = onset.get('confidence')
            if conf is None or not np.isfinite(float(conf)):
                continue
            # A strum under the followed line is ducked like its loudness, so thinning drops it first.
            entry['strike'] = float(np.clip(float(conf), 0.0, 1.0)) * (duck if entry.get('voice') == 'rhythm' else 1.0)
    n_clusters = len({p['cluster'] for p in per_onset})
    on_progress('done', 100, f'{len(per_onset)} notes in {n_clusters} clusters')
    return {'engine': 'harmonic-cluster', 'params': params, 'generated_at': _now(), 'per_onset': per_onset}


register_engine(Stage.PITCHES, EngineSpec(
    id='harmonic-cluster',
    display_name='Harmonic clustering (one pitch per kind of note; guitar / bass / keys)',
    params_schema=_PARAMS_SCHEMA,
    runner=run_harmonic_cluster,
))
