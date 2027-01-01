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
chords   A chord goes where the guitar sounds like one. The pitch engine
         scores every note's `chordness` (how full its spectrum is, how long
         it rings, how loud it is, whether it repeats the pitch before it)
         and the `chord_share` of notes that score highest become two-fret
         chords on the lane the hand is on. On 19 Harmonix Expert charts 55 %
         of the chords placed this way are chords in the chart, where a
         third would be by chance; the audio ranks notes but does not say
         how many are chords, so the share is a setting (0.3). Without a
         score (another pitch engine) the older accent rule applies: the
         first note of every group of four (`01 0 0 0 01 0 0 0`), never in
         the middle of a run that changes lane every note.
riffs    first of all, bars that sound alike are found and charted as one
         riff, the same every time it comes round (`guitar_riffs.py`,
         `riff_strength`). Everything below then decides on "this note of
         the riff", not on each repeat.
density  before lanes are laid the notes are thinned to what a hand can play
         (`max_nps`, `max_peak_nps`, `max_notes`), keeping the beat, the
         accents and the notes that change pitch.
holds    a note with room after it is held until just before the next note
         when it rings through that room, the longest first, up to one
         note in ten.
slides   single notes a lane or two apart, ringing into each other, are
         joined by a slide (about one note in ten).

The density, hold and slide rules live in `guitar_phrasing.py`, shared with
`guitar-reduction`.

No open notes: the reference charts never use them and they read badly on
five lanes.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Any

import numpy as np

from ..registry import EngineSpec, Stage, register_engine
from ..tempo_math import build_tempo_segments, seconds_to_tick, tick_to_seconds
from .guitar_phrasing import (
    DEFAULT_CHORD_SHARE, DEFAULT_DENSITY, DEFAULT_HOLDS, DEFAULT_SLIDES, apply_holds, heard_chords, mark_slides,
    note_importance, select_notes, sounding_ticks,
)
from .guitar_riffs import (
    bar_spectra, bar_ticks, find_riffs, group_bars, twin_groups, unify_frets, vote_notes,
)
from .lanes_contour import _group_by_tick


DEFAULT_RIFF_STRENGTH = 0.25

_PARAMS = {
    'riff_strength': {'type': 'number', 'min': 0, 'max': 0.6, 'step': 0.05, 'default': DEFAULT_RIFF_STRENGTH,
                      'label': 'Chart repeated bars the same: higher = bars may sound less alike (0 = off)'},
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
    'chord_share': {'type': 'number', 'min': 0, 'max': 1, 'step': 0.05, 'default': DEFAULT_CHORD_SHARE,
                    'label': 'Share of notes written as chords: the ones that sound fullest (0 = single notes only)'},
    'accent_chord_every': {'type': 'number', 'min': 0, 'max': 16, 'step': 1, 'default': 4,
                           'label': 'Without a fullness reading: accent chord on every Nth note of a phrase (0 = no)'},
    'phrase_gap_beats': {'type': 'number', 'min': 0.5, 'max': 8, 'step': 0.5, 'default': 2.0,
                         'label': 'A rest this long (beats) starts a new phrase'},
    'max_nps': {'type': 'number', 'min': 0, 'max': 12, 'step': 0.1,
                'default': DEFAULT_DENSITY['expert']['max_nps'],
                'label': 'Most notes per second over any 30 s (0 = no cap)'},
    'max_peak_nps': {'type': 'number', 'min': 0, 'max': 16, 'step': 0.1,
                     'default': DEFAULT_DENSITY['expert']['max_peak_nps'],
                     'label': 'Most notes per second over any 10 s (0 = no cap)'},
    'max_notes': {'type': 'number', 'min': 0, 'max': 5000, 'step': 50,
                  'default': DEFAULT_DENSITY['expert']['max_notes'],
                  'label': 'Most notes in the chart (0 = no cap)'},
    'hold_min_gap_beats': {'type': 'number', 'min': 0.5, 'max': 4, 'step': 0.25,
                           'default': DEFAULT_HOLDS['hold_min_gap_beats'],
                           'label': 'Room after a note before it can be held (beats)'},
    'hold_ring_ratio': {'type': 'number', 'min': 0, 'max': 1, 'step': 0.05,
                        'default': DEFAULT_HOLDS['hold_ring_ratio'],
                        'label': 'Share of that room the note must ring through to be held'},
    'hold_min_beats': {'type': 'number', 'min': 0.25, 'max': 4, 'step': 0.25,
                       'default': DEFAULT_HOLDS['hold_min_beats'],
                       'label': 'Shortest hold (beats)'},
    'hold_share': {'type': 'number', 'min': 0, 'max': 1, 'step': 0.05, 'default': DEFAULT_HOLDS['hold_share'],
                   'label': 'Most notes that may be held, as a share of the chart (0 = no holds)'},
    'hold_keep_gap_beats': {'type': 'number', 'min': 0, 'max': 1, 'step': 0.125,
                            'default': DEFAULT_HOLDS['hold_keep_gap_beats'],
                            'label': 'Gap kept between a hold and the next note (beats)'},
    'slide_share': {'type': 'number', 'min': 0, 'max': 0.5, 'step': 0.01, 'default': DEFAULT_SLIDES['slide_share'],
                    'label': 'Share of notes that slide into the next one (0 = no slides)'},
    'slide_max_gap_beats': {'type': 'number', 'min': 0.5, 'max': 8, 'step': 0.5,
                            'default': DEFAULT_SLIDES['slide_max_gap_beats'],
                            'label': 'Longest gap a slide can span (beats)'},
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


def mark_strikes(notes: list[dict], events: list[dict]) -> list[dict]:
    """`notes` with `strike`: how clearly the clearest note quantized onto each
    tick was struck (the onset detector's confidence), and `chordness`: how
    chord-like the fullest one sounds, where the pitch engine reported them."""
    best: dict[int, float] = {}
    for ev in events:
        if not ev.get('dropped') and ev.get('strike') is not None:
            tick = int(ev['tick'])
            best[tick] = max(best.get(tick, 0.0), float(ev['strike']))
    full: dict[int, float] = {}
    for ev in events:
        if not ev.get('dropped') and ev.get('chordness') is not None:
            tick = int(ev['tick'])
            full[tick] = max(full.get(tick, float('-inf')), float(ev['chordness']))
    for note in notes:
        if int(note['tick']) in best:
            note['strike'] = best[int(note['tick'])]
        if int(note['tick']) in full:
            note['chordness'] = full[int(note['tick'])]
    return notes


def thin_notes(notes: list[dict], segs, resolution: int, params: dict[str, Any],
               phrase_gap_beats: float) -> list[dict]:
    """The notes a hand can play: `notes` thinned to the density caps."""
    caps = {k: params.get(k, v) for k, v in DEFAULT_DENSITY['expert'].items()}
    if not notes or not any(float(v or 0) > 0 for v in caps.values()):
        return notes
    ticks = [int(x['tick']) for x in notes]
    times = [tick_to_seconds(t, segs, resolution) for t in ticks]
    phrase_gap = int(phrase_gap_beats * resolution)
    scores = []
    for i, note in enumerate(notes):
        prev = notes[i - 1] if i else None
        moves = (prev is not None and note['midi'] is not None and prev['midi'] is not None
                 and note['midi'] != prev['midi'])
        room = ticks[i + 1] - ticks[i] if i + 1 < len(notes) else 4 * resolution
        scores.append(note_importance(int(note.get('metric_weight') or 0), note.get('velocity'),
                                      room >= resolution, i == 0 or ticks[i] - ticks[i - 1] >= phrase_gap, moves,
                                      strike=note.get('strike')))
    kept = select_notes(ticks, times, scores, max_nps=float(caps['max_nps'] or 0),
                        max_peak_nps=float(caps['max_peak_nps'] or 0), max_notes=int(caps['max_notes'] or 0),
                        twins=twin_groups(notes))
    return [notes[i] for i in kept]


def ring_ticks(note: dict, segs, resolution: int) -> int:
    """How long the note rings, in ticks (0 when unknown)."""
    dur = float(note.get('duration_s') or 0.0)
    if dur <= 0:
        return 0
    start_s = tick_to_seconds(note['tick'], segs, resolution)
    return max(0, int(seconds_to_tick(start_s + dur, segs, resolution)) - int(note['tick']))


def repeat_riffs(notes: list[dict], audio_path, grid: dict, segs, resolution: int,
                 strength: float) -> tuple[list[dict], int, int]:
    """`notes` with every repeated bar charted from its riff's agreed
    version, and (number of riffs, bars they cover). Without audio, or with
    `strength` 0, the notes come back as they are."""
    if strength <= 0 or audio_path is None or not notes:
        return notes, 0, 0
    bars = bar_ticks(grid, max(int(x['tick']) for x in notes), resolution)
    spectra, levels = bar_spectra(audio_path, bars, segs, resolution)
    riffs = find_riffs(group_bars(spectra, strength, levels), bars, notes)
    return vote_notes(notes, bars, riffs, levels), len(riffs), sum(len(r) for r in riffs)


def run_guitar_lanes(audio_path, upstream, params, on_progress):
    grid = upstream['grid']
    quant = upstream['quantized']
    resolution = int(grid.get('resolution', 192))
    segs = build_tempo_segments(
        [{'tick': t['tick_start'], 'micro_bpm': t['micro_bpm']} for t in grid['tempo_segments']], resolution,
    )
    every = int(params.get('accent_chord_every', 4))
    phrase_gap = float(params.get('phrase_gap_beats', 2.0))

    heard = mark_strikes(_group_by_tick(quant['events']), quant['events'])
    strength = params.get('riff_strength')
    strength = DEFAULT_RIFF_STRENGTH if strength is None else float(strength)
    if strength > 0:
        on_progress('riffs', 5, 'Looking for repeated riffs…')
    heard, riffs, riff_bars = repeat_riffs(heard, audio_path, grid, segs, resolution, strength)
    for note in heard:
        note['ring'] = ring_ticks(note, segs, resolution)
    for note, sound in zip(heard, sounding_ticks([x['tick'] for x in heard], [x['ring'] for x in heard], resolution)):
        note['sound'] = sound
    notes = thin_notes(heard, segs, resolution, params, phrase_gap)
    on_progress('dp', 30, f'Assigning lanes to {len(notes)} of {len(heard)} notes…')
    lanes = assign_lanes(notes, params)
    share = params.get('chord_share')
    chords = heard_chords([x.get('chordness') for x in notes], DEFAULT_CHORD_SHARE if share is None else float(share))
    if chords is None:  # the pitch engine did not say how full the notes sound
        chords = accent_chords(notes, lanes, every, resolution, phrase_gap)

    out = []
    for i, (note, lane) in enumerate(zip(notes, lanes)):
        ev = {'tick': note['tick'], 'frets': chord_frets(lane) if chords[i] else [lane], 'sustain': 0,
              'section': 'song', 'midi': note['midi'], 'pitches': note['pitches'],
              'ring': note['ring'], 'sound': note['sound']}
        if note.get('velocity') is not None:
            ev['velocity'] = note['velocity']
        if note.get('strike') is not None:
            ev['strike'] = note['strike']
        if note.get('chordness') is not None:
            ev['chordness'] = note['chordness']
        if note.get('riff') is not None:
            ev.update(riff=note['riff'], bar=note['bar'], slot=note['slot'])
        out.append(ev)
    unify_frets(out)
    twins = twin_groups(out)
    slides = mark_slides(out, resolution, params, twins)
    holds = apply_holds(out, resolution, params, twins)
    metric_weights = {str(e['tick']): int(e.get('metric_weight', 0)) for e in quant['events'] if not e.get('dropped')}
    metric_weights.update({str(x['tick']): int(x['metric_weight']) for x in heard if x.get('riff') is not None})
    on_progress('done', 100, f'{len(out)} lane events, {riffs} riffs over {riff_bars} bars, {holds} holds, '
                             f'{slides} slides, {sum(1 for e in out if len(e["frets"]) == 2)} chords')
    return {'engine': 'guitar-lanes', 'params': params, 'generated_at': _now(),
            'lanes': out, 'metric_weights': metric_weights}


register_engine(Stage.LANES_EXPERT, EngineSpec(
    id='guitar-lanes', display_name='Guitar lanes (repeated riffs, density cap, pitch-rank Viterbi, accent chords, holds, slides)',
    params_schema=_PARAMS, runner=run_guitar_lanes,
))
