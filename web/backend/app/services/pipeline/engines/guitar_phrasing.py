"""Phrasing rules shared by `guitar-lanes` (Expert) and `guitar-reduction`
(Hard / Medium / Easy): how many notes a level may carry, which notes are
held, and which pairs are joined by a slide.

density  A plastic-guitar chart is capped by the hand, not by the recording.
         Each level has a sustained cap (notes per second over any 30 s), a
         burst cap (over any 10 s) and an absolute note count. Medium and
         Easy sit at the medians of the charts the game ships (1.7 and 1.0
         notes/s). Hard and Expert are set to let a strummed eighth-note
         part through at rock tempos (a hand-made Hard chart of such a part
         runs 3.6 notes/s over 27 s, 4.2 over its busiest 10 s): Hard 3.8 /
         5.0, Expert 5.0 / 6.0. No level goes over 900 notes. Notes are
         admitted best first: on the beat, then the most clearly struck
         (`strike`), so thinning a wall of strumming drops its faint
         in-between strokes before its accents.
holds    The charts in the game hold few notes: 3 % of a Hard chart at the
         median, 7 % at the upper quartile, 1.5 beats long. A note with a
         beat of room after it can be held until just before the next note
         when the guitar keeps sounding through that room: either the note
         itself rings (`ring`), or the playing carries on in notes this
         level has dropped (`sound`). Nearly every stem offers far more
         such notes than a chart should hold, so `hold_share` caps them
         (10 %) and the longest, most ringing ones are held first.
slides   `E slide <fret>` joins a note to the next one. The charts in the
         game put one on 11 % of the notes at the median; `slide_share`
         allows 10 %: single notes a lane or
         two apart, half a beat to two beats apart, ideally ringing into
         each other. Runs of slides form one chain; the chain is written
         the way the Studio editor writes it (see `serialize.py`).
"""
from __future__ import annotations

import bisect
import math
from typing import Any


DENSITY_WINDOWS_S = (('max_peak_nps', 10.0), ('max_nps', 30.0))

DEFAULT_DENSITY: dict[str, dict[str, Any]] = {
    'expert': {'max_nps': 5.0, 'max_peak_nps': 6.0, 'max_notes': 900},
    'hard': {'max_nps': 3.8, 'max_peak_nps': 5.0, 'max_notes': 900},
    'medium': {'max_nps': 1.8, 'max_peak_nps': 2.4, 'max_notes': 900},
    'easy': {'max_nps': 1.0, 'max_peak_nps': 1.3, 'max_notes': 900},
}

DEFAULT_HOLDS: dict[str, float] = {
    'hold_min_gap_beats': 1.0, 'hold_keep_gap_beats': 0.25, 'hold_ring_ratio': 0.5, 'hold_min_beats': 0.75,
    'hold_share': 0.10,
}

SOUND_CAP_BEATS = 8

DEFAULT_SLIDES: dict[str, float] = {
    'slide_share': 0.10, 'slide_min_gap_beats': 0.5, 'slide_max_gap_beats': 2.0,
    'slide_max_lane_step': 2, 'slide_max_chain': 3,
}


DEFAULT_CHORD_SHARE = 0.3


def has_chord_scores(scores: list[float | None]) -> bool:
    """Whether a chart carries `chordness` on at least half its notes."""
    return bool(scores) and 2 * sum(1 for s in scores if s is not None) >= len(scores)


def heard_chords(scores: list[float | None], share: float, scored: bool | None = None) -> list[bool] | None:
    """Which notes are chords, from how chord-like each one sounds
    (`chordness`, from the pitch engine): the `share` that sound fullest.

    The audio ranks the notes of a song but cannot say how many of them are
    chords, so the share is a setting (Harmonix charts: about a third on
    Expert, Hard and Medium, none on Easy). None when under half the notes
    carry a score (another pitch engine): the caller keeps its own rule.
    A reduced level passes `scored`, decided once on the whole chart, so the
    few notes it keeps cannot flip it to the other rule."""
    n = len(scores)
    known = [i for i, s in enumerate(scores) if s is not None]
    if not (has_chord_scores(scores) if scored is None else scored):
        return None
    flags = [False] * n
    for i in sorted(known, key=lambda k: (-float(scores[k] or 0.0), k))[:int(round(max(0.0, share) * n))]:
        flags[i] = True
    return flags


def note_importance(weight: int, velocity: float | None, held: bool, phrase_start: bool, moves: bool,
                    strike: float | None = None) -> float:
    """Which notes survive thinning: the beat first, then how clearly the note
    was struck (`strike`, the onset detector's confidence, with loudness only
    to split ties; loudness alone when the chart carries no `strike`), then
    the notes that change pitch (the line the ear follows), holds and phrase
    starts."""
    loud = float(velocity) if velocity is not None else 0.5
    clear = 3.0 * loud if strike is None else 3.0 * float(strike) + 0.5 * loud
    return (10.0 * weight + clear
            + (4.0 if moves else 0.0) + (2.0 if held else 0.0) + (1.0 if phrase_start else 0.0))


def _fits(kept_times: list[float], pos: int, t: float, window_s: float, limit: int) -> bool:
    """True when a note at `t` (to be inserted at `pos`) leaves no `limit + 1`
    kept notes inside any span shorter than `window_s`."""
    around = kept_times[max(0, pos - limit):pos] + [t] + kept_times[pos:pos + limit]
    return all(around[j + limit] - around[j] >= window_s for j in range(len(around) - limit))


def _select(ticks: list[int], times: list[float], order: list[list[int]], gap_ticks: int, gap_s: float,
            windows: list[tuple[float, int]]) -> list[int]:
    kept: list[int] = []  # indices, sorted by tick
    kept_ticks: list[int] = []
    kept_times: list[float] = []
    for group in order:
        added = []
        for i in group:
            pos = bisect.bisect_left(kept_ticks, ticks[i])
            ok = True
            for j in (pos - 1, pos):
                if 0 <= j < len(kept):
                    k = kept[j]
                    if abs(ticks[k] - ticks[i]) < gap_ticks or abs(times[k] - times[i]) < gap_s - 1e-6:
                        ok = False
                        break
            if ok and all(_fits(kept_times, pos, times[i], w, limit) for w, limit in windows):
                kept.insert(pos, i)
                kept_ticks.insert(pos, ticks[i])
                kept_times.insert(pos, times[i])
                added.append(i)
        if 2 * len(added) < len(group):  # a riff loses the note everywhere rather than in most places
            for i in added:
                pos = bisect.bisect_left(kept_ticks, ticks[i])
                del kept[pos], kept_ticks[pos], kept_times[pos]
    return kept


def select_notes(ticks: list[int], times: list[float], scores: list[float], gap_ticks: int = 0, gap_s: float = 0.0,
                 max_nps: float = 0.0, max_peak_nps: float = 0.0, max_notes: int = 0,
                 twins: list[list[int]] | None = None) -> list[int]:
    """Indices of the notes kept, in tick order: best score first, never
    closer than the gap to a note already kept, never more than the density
    caps allow (0 = no cap). `ticks` and `times` must be ascending.

    `twins` (`guitar_riffs.twin_groups`) lists the notes to decide on
    together: the same note in every repeat of a riff."""
    order = sorted(twins or [[i] for i in range(len(ticks))],
                   key=lambda g: (-sum(scores[i] for i in g) / len(g), ticks[g[0]]))
    caps = {'max_nps': float(max_nps or 0.0), 'max_peak_nps': float(max_peak_nps or 0.0)}
    scale = 1.0
    kept: list[int] = []
    for _ in range(4):
        windows = [(w, max(1, int(caps[name] * scale * w))) for name, w in DENSITY_WINDOWS_S if caps[name] > 0]
        kept = _select(ticks, times, order, gap_ticks, gap_s, windows)
        if not max_notes or len(kept) <= max_notes or not windows:
            break
        scale *= 0.97 * max_notes / len(kept)
    if max_notes and len(kept) > max_notes:
        best = set(sorted(kept, key=lambda i: (-scores[i], ticks[i]))[:max_notes])
        kept = [i for i in kept if i in best]
    return kept


def hold_ticks(ring_ticks: int, gap_ticks: int | None, resolution: int, params: dict[str, Any] | None = None) -> int:
    """Sustain length for a note that rings `ring_ticks` and has `gap_ticks`
    before the next note (None: last note of the chart). 0 = no hold."""
    p = {**DEFAULT_HOLDS, **{k: v for k, v in (params or {}).items() if k in DEFAULT_HOLDS and v is not None}}
    step = max(1, resolution // 4)
    keep = max(1, int(round(float(p['hold_keep_gap_beats']) * resolution)))  # a hold never touches the next note
    long_gap = 2 * resolution
    if gap_ticks is None:
        length = min(int(ring_ticks), 2 * long_gap) if ring_ticks >= resolution else 0
    elif gap_ticks < float(p['hold_min_gap_beats']) * resolution:
        return 0
    elif ring_ticks < float(p['hold_ring_ratio']) * min(gap_ticks, long_gap):
        return 0  # the note died early: a stab, not a hold
    elif gap_ticks <= long_gap:
        length = gap_ticks - keep
    else:
        length = min(gap_ticks - keep, max(int(ring_ticks), long_gap - keep))
    length = (length // step) * step
    return int(length) if length >= float(p['hold_min_beats']) * resolution else 0


def sounding_ticks(ticks: list[int], rings: list[int], resolution: int) -> list[int]:
    """How long the guitar keeps sounding from each note, in ticks: its own
    ring, carried on through the following notes for as long as each one
    rings into the next (capped at `SOUND_CAP_BEATS`)."""
    n = len(ticks)
    out = [0] * n
    cap = SOUND_CAP_BEATS * resolution
    for i in range(n - 1, -1, -1):
        out[i] = int(rings[i])
        if i + 1 < n:
            gap = ticks[i + 1] - ticks[i]
            if rings[i] >= 0.8 * gap:
                out[i] = min(cap, gap + out[i + 1])
    return out


def apply_holds(events: list[dict], resolution: int, params: dict[str, Any] | None = None,
                twins: list[list[int]] | None = None, rooms: list[int | None] | None = None) -> int:
    """Set `sustain` on `events` (one per tick, ascending, each with `ring`
    and optionally `sound`) and return how many are held. At most
    `hold_share` of the notes are held, best first: the longer the hold and
    the more of its room the note rings through on its own (and not only
    because the playing carries on), the better. Notes that
    carry a slide are left alone: the chart format has no sustain for them.

    `rooms` is the room after each note on the level above: a hold never
    reaches over a note that was dropped from there. `twins` are the same
    note in every repeat of a riff: held equally long wherever it can be, if
    that is at least half of them, or in none."""
    share = (params or {}).get('hold_share')
    share = float(DEFAULT_HOLDS['hold_share'] if share is None else share)
    n = len(events)
    options: dict[int, tuple[float, int]] = {}  # index -> (score, length)
    for i, ev in enumerate(events):
        ev['sustain'] = 0
        if (ev.get('slide') or {}).get('role') in ('start', 'middle'):
            continue
        room = int(events[i + 1]['tick']) - int(ev['tick']) if i + 1 < n else None
        if rooms is not None and rooms[i] is not None:
            room = rooms[i] if room is None else min(room, rooms[i])
        own = int(ev.get('ring') or 0)
        own_length = hold_ticks(own, room, resolution, params)
        length = own_length or hold_ticks(int(ev.get('sound') or own), room, resolution, params)
        if length <= 0:
            continue
        rings = min(1.0, own / (room if room is not None else length))
        # Long notes first: with few holds to give out, they go to the notes a player would expect to hold.
        score = rings + 0.5 * min(4.0, length / resolution)
        options[i] = (score, length)
    candidates = []
    for group in twins or [[i] for i in options]:
        able = [i for i in group if i in options]
        if able and 2 * len(able) >= len(group):
            candidates.append((-sum(options[i][0] for i in able) / len(able), able))
    # Rounded up, so a short level (a handful of long notes) is not left with no hold at all.
    budget = n if share >= 1.0 else (math.ceil(share * n - 1e-9) if share > 0 else 0)
    held = 0
    for _neg, able in sorted(candidates):
        if held + len(able) > budget:
            continue
        held += len(able)
        length = min(options[i][1] for i in able)
        for i in able:
            events[i]['sustain'] = length
    return held


def _slide_score(a: dict, b: dict, gap: int, resolution: int) -> float:
    ring = a.get('ring')
    legato = min(1.0, float(ring) / gap) if ring else 0.0
    score = 2.0 * legato - 0.3 * gap / resolution
    if abs(b['frets'][0] - a['frets'][0]) == 1:
        score += 0.5
    if a.get('midi') is not None and b.get('midi') is not None and 1 <= abs(int(b['midi']) - int(a['midi'])) <= 4:
        score += 1.0
    if a.get('velocity') is not None and b.get('velocity') is not None and float(b['velocity']) < float(a['velocity']):
        score += 1.0  # a slid-into note has a softer attack than a picked one
    return score


def mark_slides(events: list[dict], resolution: int, params: dict[str, Any] | None = None,
                twins: list[list[int]] | None = None) -> int:
    """Tag `events` (one per tick, ascending) in place with
    `slide = {'id', 'role'}` (`start` / `middle` / `end`) and return how many
    notes carry a slide. A slide start or middle cannot hold (the chart
    format has no sustain for it), so its sustain is cleared; call
    `apply_holds` afterwards.

    With `twins` (the same note in every repeat of a riff) a riff slides in
    the same places every time, so never across its bar line: what follows
    differs from one repeat to the next."""
    p = {**DEFAULT_SLIDES, **{k: v for k, v in (params or {}).items() if k in DEFAULT_SLIDES and v is not None}}
    for ev in events:
        ev.pop('slide', None)
    n = len(events)
    budget = int(float(p['slide_share']) * n)
    if budget <= 0 or n < 2:
        return 0
    lo, hi = float(p['slide_min_gap_beats']) * resolution, float(p['slide_max_gap_beats']) * resolution
    max_step, max_chain = int(p['slide_max_lane_step']), int(p['slide_max_chain'])
    options: dict[int, float] = {}
    for i in range(n - 1):
        a, b = events[i], events[i + 1]
        if (a.get('riff') is not None or b.get('riff') is not None) and a.get('bar') != b.get('bar'):
            continue
        gap = int(b['tick']) - int(a['tick'])
        if gap <= 0 or len(a['frets']) != 1 or len(b['frets']) != 1 or not lo <= gap <= hi:
            continue
        if not 1 <= abs(b['frets'][0] - a['frets'][0]) <= max_step:
            continue
        options[i] = _slide_score(a, b, gap, resolution)
    carries = [False] * n  # carries[i]: note i slides into note i + 1

    def chain(i: int) -> int:
        run = 1
        j = i - 1
        while j >= 0 and carries[j]:
            run, j = run + 1, j - 1
        j = i + 1
        while j < n and carries[j]:
            run, j = run + 1, j + 1
        return run

    candidates = []
    for group in twins or [[i] for i in options]:
        able = [i for i in group if i in options]
        if able and 2 * len(able) >= len(group):
            candidates.append((-sum(options[i] for i in able) / len(able), able))
    count = 0
    for _neg, able in sorted(candidates):
        if count + len(able) > budget or any(chain(i) > max_chain for i in able):
            continue
        for i in able:
            carries[i] = True
        count += len(able)
    slide_id = 0
    for i in range(n - 1):
        if not carries[i]:
            continue
        if i == 0 or not carries[i - 1]:
            slide_id += 1
            events[i]['slide'] = {'id': slide_id, 'role': 'start'}
        else:
            events[i]['slide'] = {'id': slide_id, 'role': 'middle'}
        events[i]['sustain'] = 0
        if not carries[i + 1]:
            events[i + 1]['slide'] = {'id': slide_id, 'role': 'end'}
    return count
