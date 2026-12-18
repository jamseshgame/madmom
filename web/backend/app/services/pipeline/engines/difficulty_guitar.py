"""S7 engine: `guitar-reduction` — Hard / Medium / Easy the way hand-made
five-fret charts are reduced.

In the reference charts the difficulties are not "the loudest N notes per
window" (importance-score) nor "every note above a metric weight"
(metric-weight). They are the Expert part re-read on a coarser rhythmic
grid with a smaller hand:

            closest two notes   lanes   like
  Hard      an 8th note         0–4     Expert without the 16ths
  Medium    a beat              0–3     the pulse, plus isolated syncopations
  Easy      two beats           0–2     half notes

Each level keeps the most important notes that respect its spacing —
downbeats before beats before offbeats, louder and sustained notes first —
so a syncopated note survives when nothing stronger is next to it. A
millisecond floor does the same job at very fast tempos. Lanes are then
folded onto the level's range by the monotone fold that collapses the
fewest lane changes (up still means up; the same note is still the same
lane), and accent chords are re-laid over the notes that are left so every
level has the same "chord every Nth note" feel as Expert.
"""
from __future__ import annotations

import bisect
import datetime as dt
from itertools import combinations
from typing import Any

from ..registry import EngineSpec, Stage, register_engine
from ..tempo_math import build_tempo_segments, tick_to_seconds
from .lanes_guitar import accent_chords


DEFAULT_LEVELS: dict[str, dict[str, Any]] = {
    'hard': {'min_gap_beats': 0.5, 'min_gap_ms': 140, 'max_lane': 4},
    'medium': {'min_gap_beats': 1.0, 'min_gap_ms': 280, 'max_lane': 3},
    'easy': {'min_gap_beats': 2.0, 'min_gap_ms': 500, 'max_lane': 2},
}

_PARAMS = {
    'hard': {'type': 'enum', 'options': [], 'default': DEFAULT_LEVELS['hard'], 'label': 'Hard rules'},
    'medium': {'type': 'enum', 'options': [], 'default': DEFAULT_LEVELS['medium'], 'label': 'Medium rules'},
    'easy': {'type': 'enum', 'options': [], 'default': DEFAULT_LEVELS['easy'], 'label': 'Easy rules'},
    'accent_chord_every': {'type': 'number', 'min': 0, 'max': 16, 'step': 1, 'default': 4,
                           'label': 'Accent chord on every Nth kept note (0 = single notes only)'},
    'phrase_gap_beats': {'type': 'number', 'min': 0.5, 'max': 8, 'step': 0.5, 'default': 2.0,
                         'label': 'A rest this long (beats) starts a new phrase'},
}


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace('+00:00', 'Z')


def metric_weight_fn(grid: dict, resolution: int):
    downbeats = {int(t) for t in (grid.get('downbeats') or [])}

    def weight(tick: int) -> int:
        if tick in downbeats or (not downbeats and tick % (4 * resolution) == 0):
            return 4
        if tick % resolution == 0:
            return 3
        if tick % max(1, resolution // 2) == 0:
            return 2
        if tick % max(1, resolution // 4) == 0:
            return 1
        return 0
    return weight


def importance(ev: dict, weight: int, phrase_start: bool) -> float:
    vel = ev.get('velocity')
    return (10.0 * weight + 3.0 * (float(vel) if vel is not None else 0.5)
            + (2.0 if int(ev.get('sustain', 0)) > 0 else 0.0) + (1.0 if phrase_start else 0.0))


def select_spaced(ticks: list[int], times: list[float], scores: list[float],
                  gap_ticks: int, gap_s: float) -> list[int]:
    """Indices of the notes kept: best score first, never closer than the gap
    (in ticks and in seconds) to a note already kept."""
    order = sorted(range(len(ticks)), key=lambda i: (-scores[i], ticks[i]))
    kept: list[int] = []  # indices, sorted by tick
    kept_ticks: list[int] = []
    for i in order:
        pos = bisect.bisect_left(kept_ticks, ticks[i])
        ok = True
        for j in (pos - 1, pos):
            if 0 <= j < len(kept):
                k = kept[j]
                if abs(ticks[k] - ticks[i]) < gap_ticks or abs(times[k] - times[i]) < gap_s - 1e-6:
                    ok = False
                    break
        if ok:
            kept.insert(pos, i)
            kept_ticks.insert(pos, ticks[i])
    return kept


def fold_lanes(lanes: list[int], max_lane: int) -> list[int]:
    """Monotone map of lanes 0–4 onto 0–max_lane that turns the fewest
    lane *changes* into repeats (ties: keep the low lanes distinct)."""
    if max_lane >= 4 or not lanes:
        return [min(4, max(0, lane)) for lane in lanes]
    lanes = [min(4, max(0, lane)) for lane in lanes]
    changes: dict[tuple[int, int], int] = {}
    for a, b in zip(lanes, lanes[1:]):
        if a != b:
            key = (min(a, b), max(a, b))
            changes[key] = changes.get(key, 0) + 1
    best_map, best_cost = None, None
    # A monotone surjection 5 → k+1 is a choice of k cut points among the 4
    # boundaries between neighbouring lanes.
    for cuts in combinations(range(1, 5), max_lane):
        mapping = [sum(1 for c in cuts if lane >= c) for lane in range(5)]
        cost = sum(n for (a, b), n in changes.items() if mapping[a] == mapping[b])
        if best_cost is None or cost < best_cost:
            best_map, best_cost = mapping, cost
    assert best_map is not None
    return [best_map[lane] for lane in lanes]


def reduce_level(lanes: list[dict], level: dict[str, Any], grid: dict, segs, resolution: int,
                 every: int, phrase_gap_beats: float) -> list[dict]:
    events = sorted((ev for ev in lanes if ev.get('frets')), key=lambda e: int(e['tick']))
    if not events:
        return []
    weight = metric_weight_fn(grid, resolution)
    ticks = [int(e['tick']) for e in events]
    times = [tick_to_seconds(t, segs, resolution) for t in ticks]
    phrase_gap = int(phrase_gap_beats * resolution)
    scores = [importance(ev, weight(t), i == 0 or t - ticks[i - 1] >= phrase_gap)
              for i, (ev, t) in enumerate(zip(events, ticks))]
    gap_ticks = int(round(float(level.get('min_gap_beats', 0)) * resolution))
    kept = select_spaced(ticks, times, scores, gap_ticks, float(level.get('min_gap_ms', 0)) / 1000.0)

    max_lane = int(level.get('max_lane', 4))
    anchors = fold_lanes([min(7 if f == 7 else int(f) for f in events[i]['frets']) % 7 for i in kept], max_lane)
    notes = [{'tick': ticks[i], 'metric_weight': weight(ticks[i])} for i in kept]
    if every > 0:
        # A phrase break has to be a real rest at this level's spacing, or
        # every Easy note would open a phrase of its own and become a chord.
        level_gap = max(phrase_gap_beats, 4.0 * float(level.get('min_gap_beats', 0)))
        chords = accent_chords(notes, anchors, every, resolution, level_gap, skip_moving=False)
    else:
        chords = [len(events[i]['frets']) > 1 for i in kept]
    out = []
    for n, i in enumerate(kept):
        lane = anchors[n]
        ev = dict(events[i])
        if chords[n] and max_lane >= 1:
            ev['frets'] = [lane, lane + 1] if lane < max_lane else [max_lane - 1, max_lane]
        else:
            ev['frets'] = [lane]
        out.append(ev)
    return out


def run_guitar_reduction(audio_path, upstream, params, on_progress):
    inp = upstream.get('lanes_filtered')
    if inp is None:
        raise ValueError('S7 requires upstream lanes_filtered')
    grid = upstream.get('grid') or {}
    resolution = int(grid.get('resolution', 192))
    tempo = grid.get('tempo_segments') or [{'tick_start': 0, 'micro_bpm': 120000}]
    segs = build_tempo_segments([{'tick': t['tick_start'], 'micro_bpm': t['micro_bpm']} for t in tempo], resolution)
    every = int(params.get('accent_chord_every', 4))
    phrase_gap = float(params.get('phrase_gap_beats', 2.0))
    by_difficulty = {}
    for diff in ('easy', 'medium', 'hard'):
        level = {**DEFAULT_LEVELS[diff], **(params.get(diff) or {})}
        by_difficulty[diff] = {
            'engine': 'guitar-reduction', 'params': level, 'generated_at': _now(),
            'lanes': reduce_level(inp['lanes'], level, grid, segs, resolution, every, phrase_gap),
        }
    on_progress('done', 100, ' / '.join(f'{d}={len(v["lanes"])}' for d, v in by_difficulty.items()))
    return {'engine': 'guitar-reduction', 'params': params, 'generated_at': _now(),
            'by_difficulty': by_difficulty}


for _stage in (Stage.LANES_HARD, Stage.LANES_MEDIUM, Stage.LANES_EASY):
    register_engine(_stage, EngineSpec(
        id='guitar-reduction', display_name='Guitar reduction (8ths / beats / half notes, folded lanes)',
        params_schema=_PARAMS, runner=run_guitar_reduction,
    ))
