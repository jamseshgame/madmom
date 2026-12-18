"""S5 engine: `guitar-lanes` — lanes, accent chords and sustains for a
five-fret guitar-style part.

lanes    A Viterbi pass like `contour-dp` (the same note keeps its lane, up
         never reads as down), but the lane a pitch *prefers* comes from its
         rank among the pitches in use around it, not from its distance in
         semitones. A riff on three notes sits on three neighbouring lanes
         starting from the first, however far apart the notes are, and one
         mis-heard pitch moves the hand one lane instead of flinging it
         across the neck. Jumps of more than two lanes are penalised at any
         speed.
chords   In hand-made charts for this game a chord is an *accent*, not a
         transcription of polyphony: the first note of every group of four
         is a two-fret chord on the lane the hand is already holding
         (`01 0 0 0 01 0 0 0`, `23 2 2 2 23 2 2 1 12 1 1 1`). Roughly a
         quarter of the notes, always an adjacent pair, never two in a row,
         and not in the middle of a run that is changing lane every note.
         That is exactly what this engine writes.
sustains a note that rings for at least `min_sustain_beats` with nothing
         played over it becomes a sustain, ending a little before the next
         note.

No open notes: the reference charts never use them and they read badly on
five lanes.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Any

import numpy as np

from ..registry import EngineSpec, Stage, register_engine
from ..tempo_math import build_tempo_segments
from .lanes_contour import _group_by_tick, _sustain_ticks


_PARAMS = {
    'register_window_notes': {'type': 'number', 'min': 8, 'max': 512, 'step': 8, 'default': 96,
                              'label': 'Notes around each note that define the pitches in use'},
    'main_pitch_share': {'type': 'number', 'min': 0, 'max': 0.2, 'step': 0.01, 'default': 0.04,
                         'label': 'A pitch needs this share of the window to get a lane of its own'},
    'w_register': {'type': 'number', 'min': 0, 'max': 10, 'step': 0.25, 'default': 1.0,
                   'label': 'Weight: stay on the lane the pitch prefers'},
    'w_same_pitch': {'type': 'number', 'min': 0, 'max': 30, 'step': 1, 'default': 12.0,
                     'label': 'Penalty: repeated pitch changes lane'},
    'w_direction': {'type': 'number', 'min': 0, 'max': 20, 'step': 1, 'default': 8.0,
                    'label': 'Penalty: lane moves against pitch direction'},
    'w_stay': {'type': 'number', 'min': 0, 'max': 10, 'step': 0.5, 'default': 1.5,
               'label': 'Penalty: pitch changed but the lane did not'},
    'w_jump': {'type': 'number', 'min': 0, 'max': 20, 'step': 1, 'default': 4.0,
               'label': 'Penalty per lane beyond a 2-lane jump'},
    'accent_chord_every': {'type': 'number', 'min': 0, 'max': 16, 'step': 1, 'default': 4,
                           'label': 'Accent chord on every Nth note of a phrase (0 = no chords)'},
    'phrase_gap_beats': {'type': 'number', 'min': 0.5, 'max': 8, 'step': 0.5, 'default': 2.0,
                         'label': 'A rest this long (beats) starts a new phrase'},
    'min_sustain_beats': {'type': 'number', 'min': 0.5, 'max': 4, 'step': 0.25, 'default': 1.0,
                          'label': 'Min note length for a sustain (beats)'},
    'sustain_gap_beats': {'type': 'number', 'min': 0, 'max': 1, 'step': 0.125, 'default': 0.25,
                          'label': 'Gap kept before the next note (beats)'},
}

_N_LANES = 5


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace('+00:00', 'Z')


def preferred_lanes(pitches: list[int | None], window: int, main_share: float) -> np.ndarray:
    """Preferred lane per note from the rank of its pitch among the main
    pitches of the surrounding window (bottom-anchored up to five pitches,
    spread over the five lanes beyond that)."""
    n = len(pitches)
    pref = np.full(n, 2.0)
    half = max(1, window // 2)
    for i, p in enumerate(pitches):
        if p is None:
            continue
        counts = Counter(q for q in pitches[max(0, i - half):i + half + 1] if q is not None)
        need = max(2, int(np.ceil(main_share * sum(counts.values()))))
        main = sorted(q for q, c in counts.items() if c >= need) or sorted(counts)
        nearest = min(main, key=lambda q: (abs(q - p), q))
        rank = main.index(nearest)
        k = len(main)
        pref[i] = float(rank) if k <= _N_LANES else round((_N_LANES - 1) * rank / (k - 1))
    return pref


def assign_lanes(notes: list[dict], params: dict[str, Any]) -> list[int]:
    """Viterbi over the five lanes. Returns one lane per note."""
    n = len(notes)
    if n == 0:
        return []
    w_reg = float(params.get('w_register', 1.0))
    w_same = float(params.get('w_same_pitch', 12.0))
    w_dir = float(params.get('w_direction', 8.0))
    w_stay = float(params.get('w_stay', 1.5))
    w_jump = float(params.get('w_jump', 4.0))
    pitches = [x['midi'] for x in notes]
    pref = preferred_lanes(pitches, int(params.get('register_window_notes', 96)),
                           float(params.get('main_pitch_share', 0.04)))
    lanes = np.arange(_N_LANES, dtype=np.float64)
    d_lane = lanes[None, :] - lanes[:, None]  # [from, to]
    jump = w_jump * np.maximum(0.0, np.abs(d_lane) - 2.0)
    cost = w_reg * np.abs(lanes - pref[0])
    back = np.zeros((n, _N_LANES), dtype=np.int64)
    for i in range(1, n):
        a, b = pitches[i - 1], pitches[i]
        if a is None or b is None:
            trans = jump
        elif a == b:
            trans = w_same * np.abs(d_lane) + jump
        else:
            against = (d_lane < 0) if b > a else (d_lane > 0)
            trans = jump + w_dir * against + w_stay * (d_lane == 0)
        total = cost[:, None] + trans
        back[i] = np.argmin(total, axis=0)
        cost = total[back[i], np.arange(_N_LANES)] + w_reg * np.abs(lanes - pref[i])
    out = [0] * n
    s = int(np.argmin(cost))
    for i in range(n - 1, -1, -1):
        out[i] = s
        s = int(back[i, s])
    return out


def split_phrases(ticks: list[int], gap_ticks: int) -> list[tuple[int, int]]:
    """[start, end) index ranges of notes separated by rests ≥ gap_ticks."""
    if not ticks:
        return []
    out, start = [], 0
    for i in range(1, len(ticks)):
        if ticks[i] - ticks[i - 1] >= gap_ticks:
            out.append((start, i))
            start = i
    out.append((start, len(ticks)))
    return out


def accent_chords(notes: list[dict], lanes: list[int], every: int, resolution: int,
                  phrase_gap_beats: float, skip_moving: bool = True) -> list[bool]:
    """Which notes become accent chords.

    Every `every`-th note of a phrase, phased so the accents fall on the
    strongest beats the phrase offers. A note in the middle of a moving line
    (its lane differs from both neighbours and the next note follows within
    a beat) stays single: a chord there is a grab, not an accent. Reduced
    difficulties, whose notes are slow already, pass `skip_moving=False`."""
    n = len(notes)
    flags = [False] * n
    if every <= 0 or n == 0:
        return flags
    ticks = [int(x['tick']) for x in notes]
    for start, end in split_phrases(ticks, int(phrase_gap_beats * resolution)):
        best_phase, best_score = 0, -1.0
        for phase in range(min(every, end - start)):
            score = sum(float(notes[i].get('metric_weight') or 0) for i in range(start + phase, end, every))
            if score > best_score:
                best_phase, best_score = phase, score
        for i in range(start + best_phase, end, every):
            held = (i > start and lanes[i - 1] == lanes[i]) or (i + 1 < end and lanes[i + 1] == lanes[i])
            rings = i + 1 >= end or ticks[i + 1] - ticks[i] >= resolution
            flags[i] = held or rings or not skip_moving
    return flags


def chord_frets(lane: int) -> list[int]:
    return [lane, lane + 1] if lane < 4 else [3, 4]


def run_guitar_lanes(audio_path, upstream, params, on_progress):
    grid = upstream['grid']
    quant = upstream['quantized']
    resolution = int(grid.get('resolution', 192))
    segs = build_tempo_segments(
        [{'tick': t['tick_start'], 'micro_bpm': t['micro_bpm']} for t in grid['tempo_segments']], resolution,
    )
    every = int(params.get('accent_chord_every', 4))
    phrase_gap = float(params.get('phrase_gap_beats', 2.0))
    min_sus = float(params.get('min_sustain_beats', 1.0))
    gap = int(round(float(params.get('sustain_gap_beats', 0.25)) * resolution))
    step = max(1, resolution // 4)

    notes = _group_by_tick(quant['events'])
    on_progress('dp', 30, f'Assigning lanes to {len(notes)} notes…')
    lanes = assign_lanes(notes, params)
    chords = accent_chords(notes, lanes, every, resolution, phrase_gap)

    out = []
    for i, (note, lane) in enumerate(zip(notes, lanes)):
        next_tick = notes[i + 1]['tick'] if i + 1 < len(notes) else None
        sustain = _sustain_ticks(note, next_tick, segs, resolution, min_sus, gap)
        ev = {'tick': note['tick'], 'frets': chord_frets(lane) if chords[i] else [lane],
              'sustain': (sustain // step) * step, 'section': 'song',
              'midi': note['midi'], 'pitches': note['pitches']}
        if note.get('velocity') is not None:
            ev['velocity'] = note['velocity']
        out.append(ev)
    metric_weights = {str(e['tick']): int(e.get('metric_weight', 0)) for e in quant['events'] if not e.get('dropped')}
    on_progress('done', 100, f'{len(out)} lane events, {sum(1 for e in out if e["sustain"])} sustains, '
                             f'{sum(1 for e in out if len(e["frets"]) == 2)} chords')
    return {'engine': 'guitar-lanes', 'params': params, 'generated_at': _now(),
            'lanes': out, 'metric_weights': metric_weights}


register_engine(Stage.LANES_EXPERT, EngineSpec(
    id='guitar-lanes', display_name='Guitar lanes (pitch-rank Viterbi, accent chords, sustains)',
    params_schema=_PARAMS, runner=run_guitar_lanes,
))
