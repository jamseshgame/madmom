"""S2 engine: `onset-cnn` — madmom's pretrained CNN onset detector, gated on
the beat grid.

`librosa-onset` is a spectral-flux peak picker. On a clean, plucked part it
is fine; on a distorted or strummed guitar (energy never drops between
strokes) it finds a fraction of the notes — 8 % of a reference chart's notes
on The Killers' "Somebody Told Me" — and its `backtrack` option moves every
onset ~20 ms early with a wide spread, which the quantizer then snaps to the
wrong slot. This repo *is* madmom, whose `CNNOnsetProcessor` is a model
trained for exactly this; on three Harmonix guitar stems its raw peaks score
F1 0.80–0.94 against the charted notes where librosa-onset scores 0.15–0.77,
with a median timing error of −5 ms.

No single peak threshold suits every stem (a clean funk guitar peaks at 1.0,
strummed distortion at 0.2–0.5), but the *metric position* separates real
notes from clutter: charted notes on a beat or an 8th are worth keeping even
when weak, while a 16th-offbeat peak is only a note when it is strong. So
when a grid is upstream each peak is assigned to its nearest 16th slot, the
strongest peak per slot wins, and the keep-threshold depends on the slot.
The thresholds are fractions of the stem's own typical peak (the median
peak height, floored at 0.3): the detector is confident on a clean funk
guitar (median peak 0.99) and hesitant on strummed distortion or a
Demucs-separated stem (0.2–0.5), and a fixed number is wrong for one of
them. Faint transients — bleed, fret noise — are removed first by a level
gate (see `rms_gate`).

Measured against three Harmonix guitar charts (onset F1, ±50 ms), original
multitrack stem / htdemucs_6s stem separated from the mix:
  v1 preset (librosa-onset)   0.62 0.83 0.15  /  0.52 0.73 0.25
  guitar-v1 (onset-cnn)       0.83 0.95 0.94  /  0.72 0.81 0.85

Requires the `madmom/models` submodule (already needed by the
`madmom-downbeat` grid engine).
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Callable

import numpy as np

from ..audio_io import load_audio
from ..registry import EngineSpec, Stage, register_engine
from ..tempo_math import build_tempo_segments, seconds_to_tick, tick_to_seconds


_PARAMS_SCHEMA = {
    'relative_thresholds': {'type': 'boolean', 'default': True,
                            'label': 'Thresholds are fractions of this stem\'s median peak (off = absolute)'},
    'threshold_beat': {'type': 'number', 'min': 0.02, 'max': 1.0, 'step': 0.01, 'default': 0.12,
                       'label': 'Keep threshold: on a beat'},
    'threshold_8th': {'type': 'number', 'min': 0.02, 'max': 1.0, 'step': 0.01, 'default': 0.12,
                      'label': 'Keep threshold: on an 8th'},
    'threshold_16th': {'type': 'number', 'min': 0.02, 'max': 1.0, 'step': 0.01, 'default': 0.6,
                       'label': 'Keep threshold: on a 16th offbeat'},
    'threshold_flat': {'type': 'number', 'min': 0.02, 'max': 1.0, 'step': 0.01, 'default': 0.3,
                       'label': 'Threshold when no grid is available'},
    'max_snap_ms': {'type': 'number', 'min': 10, 'max': 200, 'step': 5, 'default': 80,
                    'label': 'Ignore peaks further than this from a 16th slot (ms)'},
    'gate_db': {'type': 'number', 'min': -80, 'max': -6, 'step': 1, 'default': -18,
                'label': 'Bleed gate: drop onsets this far below the loud level of the surrounding passage (dB)'},
    'gate_floor_db': {'type': 'number', 'min': -80, 'max': -6, 'step': 1, 'default': -30,
                      'label': 'Silence gate: drop onsets this far below the loud level of the whole stem (dB)'},
}

_FPS = 100
_MIN_PEAK = 0.05
_MIN_SCALE = 0.3


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace('+00:00', 'Z')


def cnn_onset_activation(y: np.ndarray, sr: int) -> np.ndarray:
    """madmom CNN onset activation (100 fps) for mono float audio at 44.1 kHz.

    The audio goes in as 16-bit PCM, the scale the model was trained on (its
    log-spectrogram is not gain-invariant), and through a `Signal` so no
    ffmpeg round trip is needed for formats libsndfile already decoded."""
    from madmom.audio.signal import Signal
    from madmom.features.onsets import CNNOnsetProcessor

    pcm = (np.clip(y, -1.0, 1.0) * 32767.0).astype(np.int16)
    sig = Signal(pcm, sample_rate=sr, num_channels=1)
    return np.asarray(CNNOnsetProcessor()(sig), dtype=np.float64)


def pick_peaks(act: np.ndarray, min_peak: float = _MIN_PEAK) -> tuple[np.ndarray, np.ndarray]:
    """Local maxima of the activation → (times_s, heights). Peaks closer than
    30 ms merge into the stronger one."""
    from scipy.signal import find_peaks

    idx, props = find_peaks(act, height=min_peak, distance=3)
    return idx.astype(np.float64) / _FPS, props['peak_heights'].astype(np.float64)


def rms_gate(y: np.ndarray, sr: int, times: np.ndarray, gate_db: float,
             floor_db: float = -30.0, window_s: float = 8.0) -> np.ndarray:
    """True for onsets followed by signal at playing level.

    A stem carries faint transients the instrument did not play — bleed from
    the rest of the band in a separated stem, fret and pick noise in a clean
    one. The detector sees them as peaks; on the reference stems an onset
    more than 18 dB under the loud level is a charted note about once in
    fifty. Two tests, both on the loudest 10 ms frame in the 80 ms after the
    onset:

      * `gate_db` under the loud level (95th percentile) of the surrounding
        ±`window_s` seconds, so a quiet intro is judged against itself and
        not against the loudest chorus;
      * `floor_db` under the loud level of the whole stem, so bleed in a
        passage where the instrument rests (and the local level *is* the
        bleed) still goes."""
    if len(times) == 0:
        return np.zeros(0, dtype=bool)
    hop = max(1, sr // 100)
    n = len(y) // hop
    if n == 0:
        return np.ones(len(times), dtype=bool)
    frames = y[:n * hop].reshape(n, hop)
    rms = np.sqrt((frames.astype(np.float64) ** 2).mean(axis=1) + 1e-12)
    loud = float(np.percentile(rms, 95))
    if loud <= 1e-6:
        return np.zeros(len(times), dtype=bool)
    floor = loud * (10.0 ** (floor_db / 20.0))
    local_ratio = 10.0 ** (gate_db / 20.0)
    frames_per_s = sr / hop
    half = int(window_s * frames_per_s)
    keep = np.zeros(len(times), dtype=bool)
    for i, t in enumerate(times):
        a = int(t * frames_per_s)
        if a >= n:
            continue
        level = float(rms[a:min(n, a + 8)].max())
        local_loud = float(np.percentile(rms[max(0, a - half):min(n, a + half)], 95))
        keep[i] = level >= floor and level >= local_ratio * local_loud
    return keep


def threshold_scale(heights: np.ndarray, params: dict[str, Any]) -> float:
    """Factor applied to every threshold: the stem's median peak height,
    kept within [0.3, 1], or 1 when `relative_thresholds` is off."""
    if not bool(params.get('relative_thresholds', True)) or len(heights) == 0:
        return 1.0
    return float(np.clip(np.median(heights), _MIN_SCALE, 1.0))


def gate_on_grid(times: np.ndarray, heights: np.ndarray, grid: dict[str, Any],
                 params: dict[str, Any], scale: float = 1.0) -> list[tuple[float, float]]:
    """One (time, height) per 16th slot, kept by the slot's metric threshold
    (each threshold multiplied by `scale`)."""
    resolution = int(grid['resolution'])
    segs = build_tempo_segments(
        [{'tick': t['tick_start'], 'micro_bpm': t['micro_bpm']} for t in grid['tempo_segments']], resolution,
    )
    q = max(1, resolution // 4)
    thr = (scale * float(params.get('threshold_beat', 0.12)), scale * float(params.get('threshold_8th', 0.12)),
           scale * float(params.get('threshold_16th', 0.6)))
    max_snap = float(params.get('max_snap_ms', 80)) / 1000.0
    best: dict[int, tuple[float, float]] = {}
    for t, h in zip(times.tolist(), heights.tolist()):
        slot = int(round(seconds_to_tick(t, segs, resolution) / q)) * q
        if slot < 0 or abs(tick_to_seconds(slot, segs, resolution) - t) > max_snap:
            continue
        pos = 0 if slot % resolution == 0 else 1 if slot % (resolution // 2) == 0 else 2
        if h < thr[pos]:
            continue
        if slot not in best or h > best[slot][1]:
            best[slot] = (t, h)
    return [best[s] for s in sorted(best)]


def run_onset_cnn(
    audio_path: Path,
    upstream: dict,
    params: dict[str, Any],
    on_progress: Callable[[str, int, str], None],
) -> dict[str, Any]:
    if audio_path is None:
        raise ValueError('onset-cnn requires a stem audio file')
    on_progress('load', 5, 'Loading audio…')
    y, sr = load_audio(audio_path, target_sr=44100, mono=True)
    on_progress('detect', 20, 'Running the madmom CNN onset detector…')
    try:
        act = cnn_onset_activation(y, sr)
    except ImportError as e:  # pragma: no cover - madmom is this repo
        raise RuntimeError(f'onset-cnn needs madmom importable in the backend environment: {e}') from e
    times, heights = pick_peaks(act)
    audible = rms_gate(y, sr, times, float(params.get('gate_db', -18)), float(params.get('gate_floor_db', -30)))
    times, heights = times[audible], heights[audible]

    scale = threshold_scale(heights, params)
    grid = upstream.get('grid')
    if grid and grid.get('tempo_segments'):
        picked = gate_on_grid(times, heights, grid, params, scale)
        how = 'grid-gated'
    else:
        flat = scale * float(params.get('threshold_flat', 0.3))
        picked = [(t, h) for t, h in zip(times.tolist(), heights.tolist()) if h >= flat]
        how = 'flat threshold (no grid)'

    onsets = [{'time_s': float(t), 'confidence': float(min(1.0, h)), 'source_note_id': None} for t, h in picked]
    on_progress('done', 100, f'{len(onsets)} onsets ({how}, {len(times)} raw peaks)')
    return {'engine': 'onset-cnn', 'params': params, 'generated_at': _now(), 'onsets': onsets}


register_engine(Stage.ONSETS, EngineSpec(
    id='onset-cnn',
    display_name='madmom CNN onsets, gated on the beat grid (guitar / bass / keys)',
    params_schema=_PARAMS_SCHEMA,
    runner=run_onset_cnn,
))
