"""Riff-first charting: find the bars a song repeats, agree on one version of
each, and chart that version every time it comes round.

A charter writes a riff once and pastes it. Working note by note from the
audio gives a different answer at every repeat, because each pass misses or
mis-hears something else, and the player has to re-learn the same bar over
and over. The steps here, in the order `guitar-lanes` runs them:

find_riffs    bars that sound alike, by the stem's own spectrum (eight slices
              per bar) rather than by the detected notes, whose errors are
              what hides the repeats. Two bars count as more alike when the
              bars on either side of them match as well.
vote_notes    one version per riff: the notes more than half of its bars have
              (both, when there are two), with the pitch most of them heard. Each note is tagged with `riff`,
              `bar` and `slot` (ticks into the bar), and the tags travel with
              the lane events to `guitar-reduction`.
unify_frets   one fingering per riff: the bar most like the others wins.

`twin_groups` turns the tags into "the same note in every repeat", which the
density, hold and slide rules in `guitar_phrasing.py` decide on as one.
"""
from __future__ import annotations

import bisect
from collections import Counter, defaultdict
from typing import Any

import numpy as np

from ..audio_io import load_audio
from ..tempo_math import tick_to_seconds


SLICES = 8              # spectrum slices per bar
NEIGHBOUR_WEIGHT = 0.5  # how much the bars on either side count when comparing two bars
SILENT_SHARE = 0.25     # never add a note where the guitar is this much quieter than in the riff's other bars

QUIET_BAR = 0.1         # a bar this much quieter than the song's typical bar is never part of a riff

_SR = 22050
_HOP = 512


def bar_ticks(grid: dict, last_tick: int, resolution: int) -> list[int]:
    """Start tick of every bar up to and past `last_tick` (one extra entry
    closes the last bar)."""
    starts = sorted({int(t) for t in (grid.get('downbeats') or [])})
    length = int(np.median(np.diff(starts))) if len(starts) > 1 else 4 * resolution
    length = max(1, length)
    if not starts:
        starts = [0]
    while starts[0] >= length:
        starts.insert(0, starts[0] - length)
    if starts[0] > 0:
        starts.insert(0, 0)
    while starts[-1] <= last_tick:
        starts.append(starts[-1] + length)
    return starts


def bar_spectra(audio_path, bars: list[int], segs, resolution: int) -> tuple[np.ndarray, np.ndarray]:
    """Per bar: its spectrogram in `SLICES` steps, flattened, centred on the
    song's average bar and of unit length; and the level of each slice."""
    import librosa

    y, sr = load_audio(audio_path, target_sr=_SR, mono=True)
    cqt = np.abs(librosa.cqt(y, sr=sr, hop_length=_HOP, fmin=float(librosa.note_to_hz('E2')), n_bins=60))
    log = np.log1p(20.0 * cqt / max(1e-9, float(cqt.max())))
    n, frames = len(bars) - 1, cqt.shape[1]
    spectra = np.zeros((n, SLICES, cqt.shape[0]))
    levels = np.zeros((n, SLICES))
    for b in range(n):
        edges = [tick_to_seconds(bars[b] + (bars[b + 1] - bars[b]) * k / SLICES, segs, resolution) * sr / _HOP
                 for k in range(SLICES + 1)]
        for k in range(SLICES):
            lo, hi = int(edges[k]), max(int(edges[k]) + 1, int(edges[k + 1]))
            if lo < frames:
                spectra[b, k] = log[:, lo:hi].mean(axis=1)
                levels[b, k] = cqt[:, lo:hi].mean()
    flat = spectra.reshape(n, -1)
    flat = flat - flat.mean(axis=0)
    return flat / (np.linalg.norm(flat, axis=1, keepdims=True) + 1e-9), levels


def group_bars(spectra: np.ndarray, strength: float, levels: np.ndarray | None = None) -> np.ndarray:
    """A label per bar; bars with the same label are the same riff. The
    higher `strength` (0–1), the less alike two bars have to sound. Bars that
    are nearly silent next to the rest (`levels`) get a label of their own:
    all they have in common is being quiet."""
    from scipy.cluster.hierarchy import fcluster, linkage
    from scipy.spatial.distance import squareform

    n = len(spectra)
    if n < 2:
        return np.arange(n)
    same = spectra @ spectra.T
    total, weight = same.copy(), np.ones_like(same)
    total[1:, 1:] += NEIGHBOUR_WEIGHT * same[:-1, :-1]
    weight[1:, 1:] += NEIGHBOUR_WEIGHT
    total[:-1, :-1] += NEIGHBOUR_WEIGHT * same[1:, 1:]
    weight[:-1, :-1] += NEIGHBOUR_WEIGHT
    # The neighbours can only speak for a match: the last time round, a riff leads somewhere else.
    distance = np.clip(1.0 - np.maximum(same, total / weight), 0.0, None)
    distance = (distance + distance.T) / 2
    np.fill_diagonal(distance, 0.0)
    labels = fcluster(linkage(squareform(distance, checks=False), 'average'), strength, 'distance')
    if levels is not None:
        bar_level = levels.mean(axis=1)
        quiet = np.flatnonzero(bar_level <= QUIET_BAR * np.median(bar_level))
        labels[quiet] = labels.max() + 1 + np.arange(len(quiet))
    return labels


def find_riffs(labels, bars: list[int], notes: list[dict]) -> list[list[int]]:
    """Bars per riff, for every riff heard at least twice. Bars without
    notes, and bars of another length, are never part of one."""
    played = {bisect.bisect_right(bars, int(x['tick'])) - 1 for x in notes}
    groups: dict[tuple[int, int], list[int]] = defaultdict(list)
    for b in sorted(played):
        if 0 <= b < len(labels):
            groups[(int(labels[b]), bars[b + 1] - bars[b])].append(b)
    return sorted((g for g in groups.values() if len(g) > 1), key=lambda g: g[0])


def vote_notes(notes: list[dict], bars: list[int], riffs: list[list[int]],
               levels: np.ndarray | None = None) -> list[dict]:
    """`notes` with every repeated bar replaced by its riff's agreed version.
    Bars that are not repeated keep their notes untouched, and so do bars
    that sound alike but agree on less than half of their notes."""
    by_bar: dict[int, dict[int, dict]] = defaultdict(dict)
    for note in notes:
        b = bisect.bisect_right(bars, int(note['tick'])) - 1
        by_bar[b][int(note['tick']) - bars[b]] = note
    out = []
    agreed_bars: set[int] = set()
    for riff, members in enumerate(riffs):
        votes: dict[int, list[dict]] = defaultdict(list)
        for b in members:
            for slot, note in by_bar[b].items():
                votes[slot].append(note)
        size = int(round(float(np.median([len(by_bar[b]) for b in members]))))
        ranked = sorted((-len(v) / len(members) * (0.5 + _loudness(v)), slot) for slot, v in votes.items()
                        if 2 * len(v) > len(members))
        if 2 * len(ranked) < size:
            continue
        agreed_bars.update(members)
        for _neg, slot in ranked[:size]:
            heard = votes[slot]
            pitch = Counter(x['midi'] for x in heard).most_common(1)[0][0]
            model = max((x for x in heard if x['midi'] == pitch), key=lambda x: float(x.get('velocity') or 0.0))
            agreed = {**model, 'velocity': _loudness(heard),
                      'duration_s': float(np.median([float(x.get('duration_s') or 0.0) for x in heard])),
                      'metric_weight': max(int(x.get('metric_weight') or 0) for x in heard)}
            strikes = [float(x['strike']) for x in heard if x.get('strike') is not None]
            if strikes:
                agreed['strike'] = float(np.mean(strikes))
            fullness = [float(x['chordness']) for x in heard if x.get('chordness') is not None]
            if fullness:
                agreed['chordness'] = float(np.mean(fullness))
            for b in members:
                if slot not in by_bar[b] and levels is not None:
                    k = min(SLICES - 1, slot * SLICES // (bars[b + 1] - bars[b]))
                    if levels[b, k] < SILENT_SHARE * float(np.median(levels[members, k])):
                        continue
                out.append({**agreed, 'pitches': list(agreed.get('pitches') or []), 'tick': bars[b] + slot,
                            'riff': riff, 'bar': b, 'slot': slot})
    out.extend(dict(x) for b, row in by_bar.items() if b not in agreed_bars for x in row.values())
    return sorted(out, key=lambda x: int(x['tick']))


def _loudness(notes: list[dict]) -> float:
    return float(np.mean([0.5 if x.get('velocity') is None else float(x['velocity']) for x in notes]))


def twin_groups(events: list[dict]) -> list[list[int]] | None:
    """Indices of `events` grouped into "the same note in every repeat";
    None when nothing is tagged."""
    if not any(ev.get('riff') is not None for ev in events):
        return None
    groups: dict[Any, list[int]] = defaultdict(list)
    for i, ev in enumerate(events):
        groups[('note', i) if ev.get('riff') is None else (ev['riff'], ev['slot'])].append(i)
    return list(groups.values())


def unify_frets(events: list[dict]) -> None:
    """Give every bar of a riff the fingering of its most typical bar, in place."""
    riffs: dict[int, dict[int, dict[int, dict]]] = defaultdict(lambda: defaultdict(dict))
    for ev in events:
        if ev.get('riff') is not None:
            riffs[ev['riff']][ev['bar']][ev['slot']] = ev
    for by_bar in riffs.values():
        shapes = {b: {(slot, tuple(ev['frets'])) for slot, ev in row.items()} for b, row in by_bar.items()}
        counts = Counter(frozenset(s) for s in shapes.values())

        def typical(b: int) -> tuple[int, float, int]:
            likeness = sum(n * len(shapes[b] & s) / len(shapes[b] | s) for s, n in counts.items())
            return counts[frozenset(shapes[b])], likeness, -b

        model = by_bar[max(shapes, key=typical)]
        for row in by_bar.values():
            for slot, ev in row.items():
                if slot in model:
                    ev['frets'] = list(model[slot]['frets'])
