"""Deterministic .chart serialization from grid + lane events."""
from __future__ import annotations

from typing import Any


def _serialize_song(song_name: str, resolution: int) -> str:
    return (
        '[Song]\n{\n'
        f'  Name = "{song_name}"\n'
        f'  Resolution = {resolution}\n'
        '  Offset = 0\n'
        '}\n'
    )


def _serialize_synctrack(grid: dict[str, Any]) -> str:
    rows: list[tuple[int, str]] = []
    for ts in grid['time_sig_segments']:
        if ts.get('denom_pow', 2) == 2:
            rows.append((int(ts['tick_start']), f'TS {ts["num"]}'))
        else:
            rows.append((int(ts['tick_start']), f'TS {ts["num"]} {ts["denom_pow"]}'))
    for tempo in grid['tempo_segments']:
        rows.append((int(tempo['tick_start']), f'B {int(tempo["micro_bpm"])}'))
    rows.sort(key=lambda x: (x[0], 0 if x[1].startswith('TS') else 1))
    body = '\n'.join(f'  {tick} = {expr}' for tick, expr in rows)
    return f'[SyncTrack]\n{{\n{body}\n}}\n'


def _serialize_events(grid: dict[str, Any]) -> str:
    rows = [(int(s['tick_start']), f'E "section {s["label"]}"') for s in grid['sections']]
    rows.sort()
    body = '\n'.join(f'  {tick} = {expr}' for tick, expr in rows) or '  '
    return f'[Events]\n{{\n{body}\n}}\n'


def _clamp_frets(frets: list[int], collapse_wide: bool = True) -> list[int]:
    """Reduce a tick's frets to at most two gems (lanes 0-4).

    With ``collapse_wide`` (guitar, the default): keep at most two *adjacent*
    gems. The lane engines only ever emit adjacent chord pairs, so a gap-spanning
    set on a tick is a quantization collision of separate onsets, not a real
    chord. Keeping the outer two frets turned those collisions into awkward wide
    chords like yellow+orange (2,4) that reviewers flagged, so instead we keep
    the lowest adjacent pair; a set with no adjacent pair collapses to its root
    (lowest) gem.

    Without ``collapse_wide`` (drums): a same-tick set is a real simultaneous
    multi-pad hit (kick+cymbal etc.), not an artifact, so keep the outer two
    frets and allow non-adjacent pairs — only the 3-fret cap is enforced.

    Either way an open note (lane 7) yields to any gem (individual gems carry
    more detail); a lone open survives. Mirrors the editor's R1 rule so no chart
    ever ships a 3-fret chord.
    """
    gems = sorted({f for f in frets if 0 <= f <= 4})
    if gems:
        if not collapse_wide:
            return [gems[0], gems[-1]] if len(gems) > 2 else gems
        for lo, hi in zip(gems, gems[1:]):
            if hi - lo == 1:
                return [lo, hi]
        return [gems[0]]
    if any(f == 7 for f in frets):
        return [7]
    return sorted(set(frets))


# ── Drum lane semantics ───────────────────────────────────────────────────
# Mirrors the editor's DRUM_LANE_EMIT in web/frontend/src/chart/chartio.ts and
# the game's Pro Drums parser: lanes are 0 Kick, 1 Snare, 2 Hi-hat, 3 Tom,
# 4 Cymbal (crash/ride), 5 Floor Tom. Lanes 2 and 4 are pads that only read
# as cymbals when a same-tick modifier note (66 yellow / 68 green) is present;
# without it the game renders them as toms. Lane 5 rides the bare green pad.
DRUM_LANE_EMIT: dict[int, tuple[int, int | None]] = {
    0: (0, None),
    1: (1, None),
    2: (2, 66),
    3: (3, None),
    4: (4, 68),
    5: (4, None),
}
# When more than two pads land on one tick, drop in this order (most
# expendable first). Hi-hat is quasi-continuous so it goes first; the kick is
# never dropped because the editor's rule is "max 2 pads *plus* kick".
_DRUM_PAD_DROP_ORDER = (2, 5, 3, 4, 1)
_DRUM_MAX_PADS = 2


def _clamp_drum_lanes(lanes: list[int]) -> list[int]:
    """Reduce a tick's drum lanes to kick + at most two pads."""
    lanes_set = {l for l in lanes if l in DRUM_LANE_EMIT}
    pads = [l for l in lanes_set if l != 0]
    # Floor tom (5) and cymbal (4) share the green pad — they cannot coexist on
    # a tick, and the cymbal carries more information.
    if 4 in pads and 5 in pads:
        pads.remove(5)
    for drop in _DRUM_PAD_DROP_ORDER:
        if len(pads) <= _DRUM_MAX_PADS:
            break
        if drop in pads:
            pads.remove(drop)
    out = sorted(pads)
    if 0 in lanes_set:
        out.insert(0, 0)
    return out


def _valid_slides(events: list[dict]) -> dict[int, dict[str, Any]]:
    """`{tick: slide}` for the slide chains in `events` that can still be
    written: every member a single note, consecutive members on different
    lanes, one start, one end. A filter that re-lanes notes after
    `mark_slides` (or a hand edit) can break a chain; a broken chain is
    dropped whole and its notes are written as plain notes."""
    chains: dict[Any, list[dict]] = {}
    for ev in sorted((e for e in events if isinstance(e.get('slide'), dict)), key=lambda e: int(e['tick'])):
        chains.setdefault(ev['slide'].get('id'), []).append(ev)
    out: dict[int, dict[str, Any]] = {}
    for slide_id, chain in chains.items():
        roles = [ev['slide'].get('role') for ev in chain]
        ticks = [int(ev['tick']) for ev in chain]
        ok = (slide_id is not None and len(chain) >= 2 and len(set(ticks)) == len(ticks)
              and roles == ['start'] + ['middle'] * (len(chain) - 2) + ['end']
              and all(len(ev['frets']) == 1 for ev in chain)
              and all(a['frets'][0] != b['frets'][0] for a, b in zip(chain, chain[1:])))
        if ok:
            out.update({tick: ev['slide'] for tick, ev in zip(ticks, chain)})
    return out


def _serialize_difficulty(section_name: str, lanes_payload: dict[str, Any],
                          collapse_wide: bool = True, drums: bool = False) -> str:
    lanes = lanes_payload.get('lanes', [])
    # Merge every event on a tick before emitting: polyphonic presets stack
    # several events on one tick, and only the union tells us the true chord.
    frets_by_tick: dict[int, set[int]] = {}
    sustain_by_tick: dict[int, int] = {}
    slide_by_tick: dict[int, dict[str, Any]] = {} if drums else _valid_slides(lanes)
    for ev in lanes:
        tick = int(ev['tick'])
        sustain = int(ev.get('sustain', 0))
        frets_by_tick.setdefault(tick, set()).update(ev['frets'])
        sustain_by_tick[tick] = max(sustain_by_tick.get(tick, 0), sustain)
    rows = []
    meta = []
    for tick, frets in frets_by_tick.items():
        sustain = sustain_by_tick[tick]
        if drums:
            # Drums never sustain; emit pad + cymbal modifier per lane.
            for lane in _clamp_drum_lanes(list(frets)):
                pad, modifier = DRUM_LANE_EMIT[lane]
                rows.append((tick, pad, 0, f'N {pad} 0'))
                if modifier is not None:
                    rows.append((tick, modifier, 0, f'N {modifier} 0'))
            continue
        # Slides, written the way the Studio editor writes them (chart/chartio.ts):
        # start -> `E slide` only, middle -> `N <fret> 0` + `E slide`, end -> a plain note.
        role = (slide_by_tick.get(tick) or {}).get('role')
        length = 0 if role == 'middle' else sustain
        for fret in _clamp_frets(list(frets), collapse_wide):
            if role != 'start':
                rows.append((tick, fret, 0, f'N {fret} {length}'))
            if role in ('start', 'middle'):
                rows.append((tick, fret, 1, f'E slide {fret}'))
            if role:
                meta.append((tick, fret, int(slide_by_tick[tick]['id'])))
    rows.sort()
    body = '\n'.join(f'  {tick} = {expr}' for tick, _f, _o, expr in rows) or '  '
    out = f'[{section_name}]\n{{\n{body}\n}}\n'
    if meta:
        # Sidecar the editor reads to regroup the slides exactly; the game ignores it.
        meta_body = '\n'.join(f'  {tick} = SL {fret} {sid}' for tick, fret, sid in sorted(meta))
        out += f'[SlideMeta_{section_name}]\n{{\n{meta_body}\n}}\n'
    return out


def serialize_chart(
    grid: dict[str, Any],
    lanes_per_difficulty: dict[str, dict[str, Any]],
    song_name: str,
    resolution: int,
    collapse_wide: bool = True,
    drums: bool = False,
) -> str:
    """Serialize lanes to a .chart.

    ``collapse_wide`` enforces adjacent-only chords (guitar). ``drums`` switches
    to Pro Drums semantics: lanes are fixed pads (see ``DRUM_LANE_EMIT``), the
    hi-hat and cymbal lanes get their 66/68 modifier notes so the game reads
    them as cymbals rather than toms, sustains are dropped, and a tick keeps the
    kick plus at most two pads (the editor's drum R1 rule). ``drums=True``
    implies ``collapse_wide=False``; the older ``collapse_wide=False`` alone is
    kept for callers that pre-date drum mode.
    """
    parts = [
        _serialize_song(song_name, resolution),
        _serialize_synctrack(grid),
        _serialize_events(grid),
    ]
    for section in ('ExpertSingle', 'HardSingle', 'MediumSingle', 'EasySingle'):
        if section in lanes_per_difficulty:
            parts.append(_serialize_difficulty(
                section, lanes_per_difficulty[section],
                collapse_wide=collapse_wide and not drums, drums=drums,
            ))
    return ''.join(parts)
