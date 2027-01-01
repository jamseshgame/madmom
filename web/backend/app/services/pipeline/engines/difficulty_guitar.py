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
lane), and chords are chosen again among the notes that are left: the
`chord_share` of them that sound fullest (`chordness`; none on Easy), or,
for charts without that reading, an accent chord on every Nth note.

A riff that `guitar-lanes` charted once (events tagged `riff`) is reduced
once: every repeat keeps the same notes, frets, holds and slides. A hold ends
where the next Expert note was, also when this level dropped that note.
"""
from __future__ import annotations

import datetime as dt
from itertools import combinations
from typing import Any

from ..registry import EngineSpec, Stage, register_engine
from ..tempo_math import build_tempo_segments, tick_to_seconds
from .guitar_phrasing import (
    DEFAULT_CHORD_SHARE, DEFAULT_DENSITY, DEFAULT_HOLDS, DEFAULT_SLIDES, apply_holds, has_chord_scores, heard_chords,
    mark_slides,
    note_importance, select_notes,
)
from .guitar_riffs import twin_groups, unify_frets
from .lanes_guitar import accent_chords


DEFAULT_LEVELS: dict[str, dict[str, Any]] = {
    'hard': {'min_gap_beats': 0.5, 'min_gap_ms': 140, 'max_lane': 4, 'chord_share': DEFAULT_CHORD_SHARE,
             **DEFAULT_DENSITY['hard']},
    'medium': {'min_gap_beats': 1.0, 'min_gap_ms': 280, 'max_lane': 3, 'chord_share': DEFAULT_CHORD_SHARE,
               **DEFAULT_DENSITY['medium']},
    'easy': {'min_gap_beats': 2.0, 'min_gap_ms': 500, 'max_lane': 2, 'chord_share': 0.0, **DEFAULT_DENSITY['easy']},
}

_PARAMS = {
    'hard': {'type': 'enum', 'options': [], 'default': DEFAULT_LEVELS['hard'], 'label': 'Hard rules'},
    'medium': {'type': 'enum', 'options': [], 'default': DEFAULT_LEVELS['medium'], 'label': 'Medium rules'},
    'easy': {'type': 'enum', 'options': [], 'default': DEFAULT_LEVELS['easy'], 'label': 'Easy rules'},
    'accent_chord_every': {'type': 'number', 'min': 0, 'max': 16, 'step': 1, 'default': 4,
                           'label': 'Without a fullness reading: accent chord on every Nth kept note (0 = as Expert)'},
    'phrase_gap_beats': {'type': 'number', 'min': 0.5, 'max': 8, 'step': 0.5, 'default': 2.0,
                         'label': 'A rest this long (beats) starts a new phrase'},
    'hold_share': {'type': 'number', 'min': 0, 'max': 1, 'step': 0.05, 'default': DEFAULT_HOLDS['hold_share'],
                   'label': 'Most notes that may be held, as a share of the level (0 = no holds)'},
    'hold_min_gap_beats': {'type': 'number', 'min': 0.5, 'max': 4, 'step': 0.25,
                           'default': DEFAULT_HOLDS['hold_min_gap_beats'],
                           'label': 'Room after a note before it can be held (beats)'},
    'hold_ring_ratio': {'type': 'number', 'min': 0, 'max': 1, 'step': 0.05,
                        'default': DEFAULT_HOLDS['hold_ring_ratio'],
                        'label': 'Share of that room the note must ring through to be held'},
    'slide_share': {'type': 'number', 'min': 0, 'max': 0.5, 'step': 0.01, 'default': DEFAULT_SLIDES['slide_share'],
                    'label': 'Share of notes that slide into the next one (0 = no slides)'},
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


def importance(ev: dict, weight: int, phrase_start: bool, moves: bool = False) -> float:
    return note_importance(weight, ev.get('velocity'), int(ev.get('sustain', 0)) > 0, phrase_start, moves,
                           strike=ev.get('strike'))


def select_spaced(ticks: list[int], times: list[float], scores: list[float],
                  gap_ticks: int, gap_s: float) -> list[int]:
    """Indices of the notes kept: best score first, never closer than the gap
    (in ticks and in seconds) to a note already kept."""
    return select_notes(ticks, times, scores, gap_ticks, gap_s)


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


def _moves(ev: dict, prev: dict | None) -> bool:
    if prev is None:
        return False
    if ev.get('midi') is not None and prev.get('midi') is not None:
        return ev['midi'] != prev['midi']
    return min(ev['frets']) != min(prev['frets'])


def reduce_level(lanes: list[dict], level: dict[str, Any], grid: dict, segs, resolution: int,
                 every: int, phrase_gap_beats: float, phrasing: dict[str, Any] | None = None) -> list[dict]:
    events = sorted((ev for ev in lanes if ev.get('frets')), key=lambda e: int(e['tick']))
    if not events:
        return []
    weight = metric_weight_fn(grid, resolution)
    ticks = [int(e['tick']) for e in events]
    times = [tick_to_seconds(t, segs, resolution) for t in ticks]
    phrase_gap = int(phrase_gap_beats * resolution)
    scores = [importance(ev, weight(t), i == 0 or t - ticks[i - 1] >= phrase_gap,
                         _moves(ev, events[i - 1] if i else None))
              for i, (ev, t) in enumerate(zip(events, ticks))]
    gap_ticks = int(round(float(level.get('min_gap_beats', 0)) * resolution))
    kept = select_notes(ticks, times, scores, gap_ticks, float(level.get('min_gap_ms', 0)) / 1000.0,
                        max_nps=float(level.get('max_nps') or 0), max_peak_nps=float(level.get('max_peak_nps') or 0),
                        max_notes=int(level.get('max_notes') or 0), twins=twin_groups(events))

    max_lane = int(level.get('max_lane', 4))
    anchors = fold_lanes([min(7 if f == 7 else int(f) for f in events[i]['frets']) % 7 for i in kept], max_lane)
    notes = [{'tick': ticks[i], 'metric_weight': weight(ticks[i])} for i in kept]
    share = level.get('chord_share')
    # A chart whose Expert has no chords (chord_share 0 there) gets none at any level.
    share = DEFAULT_CHORD_SHARE if share is None else float(share)
    if not any(len(ev['frets']) > 1 for ev in events):
        share = 0.0
    chords = heard_chords([events[i].get('chordness') for i in kept], share,
                          scored=has_chord_scores([ev.get('chordness') for ev in events]))
    if chords is not None:
        pass  # the fullest-sounding notes that are left; Easy takes none
    elif every > 0:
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
        ev.pop('slide', None)
        out.append(ev)
    unify_frets(out)
    if any(ev.get('ring') is not None for ev in out):
        # Dropping notes opens room, so slides and holds are worked out again for this level. They
        # need to know how the notes ring; charts from other lane engines carry none and keep theirs.
        rules = dict(phrasing or {})
        rules.setdefault('slide_max_gap_beats', max(2.0, 2.0 * float(level.get('min_gap_beats', 0))))
        twins = twin_groups(out)
        mark_slides(out, resolution, rules, twins)
        apply_holds(out, resolution, rules, twins,
                    rooms=[ticks[i + 1] - ticks[i] if i + 1 < len(ticks) else None for i in kept])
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
            'lanes': reduce_level(inp['lanes'], level, grid, segs, resolution, every, phrase_gap, params),
        }
    on_progress('done', 100, ' / '.join(f'{d}={len(v["lanes"])}' for d, v in by_difficulty.items()))
    return {'engine': 'guitar-reduction', 'params': params, 'generated_at': _now(),
            'by_difficulty': by_difficulty}


for _stage in (Stage.LANES_HARD, Stage.LANES_MEDIUM, Stage.LANES_EASY):
    register_engine(_stage, EngineSpec(
        id='guitar-reduction', display_name='Guitar reduction (8ths / beats / half notes, density caps, folded lanes)',
        params_schema=_PARAMS, runner=run_guitar_reduction,
    ))
