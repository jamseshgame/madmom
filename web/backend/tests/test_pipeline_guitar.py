"""Tests for the one-shot guitar column: onset-cnn, harmonic-cluster,
guitar-lanes, guitar-reduction and the `guitar-v1` / `auto` presets.

The CNN itself is monkeypatched (its weights live in the madmom/models
submodule); everything downstream of the activation runs for real."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from app.services.pipeline import engines  # noqa: F401  (registers engines)
from app.services.pipeline.engines import (
    difficulty_guitar, guitar_phrasing, guitar_riffs, lanes_guitar, onsets_madmom, pitches_harmonic,
)
from app.services.pipeline.registry import Stage, get_engine
from app.services.pipeline.schemas.lanes import LaneEvent
from app.services.pipeline.evaluate import parse_chart
from app.services.pipeline.serialize import serialize_chart

RES = 192
BEAT_S = 0.5  # 120 BPM


def _noop(*a, **k):
    pass


def _grid(bars: int = 8) -> dict:
    return {'resolution': RES, 'tempo_segments': [{'tick_start': 0, 'micro_bpm': 120000}],
            'time_sig_segments': [{'tick_start': 0, 'num': 4, 'den': 4}],
            'downbeats': [i * 4 * RES for i in range(bars)]}


# ── onset-cnn ────────────────────────────────────────────────────────────


def test_pick_peaks_returns_local_maxima_in_seconds():
    act = np.zeros(300)
    act[100], act[200] = 0.9, 0.3
    act[201] = 0.2  # shoulder of the second peak, not a peak of its own
    times, heights = onsets_madmom.pick_peaks(act)
    assert times.tolist() == pytest.approx([1.0, 2.0])
    assert heights.tolist() == pytest.approx([0.9, 0.3])


def test_grid_gate_keeps_weak_beats_and_drops_weak_sixteenths():
    times = np.array([0.5, 1.0 + 0.125, 2.0 + 0.125, 3.0 + 0.25])
    heights = np.array([0.15, 0.3, 0.8, 0.15])  # weak beat, weak 16th, strong 16th, weak 8th
    kept = onsets_madmom.gate_on_grid(times, heights, _grid(), {})
    assert [t for t, _ in kept] == pytest.approx([0.5, 2.125, 3.25])


def test_grid_gate_keeps_the_strongest_peak_per_slot_and_ignores_far_ones():
    # Two peaks 20 ms either side of beat 1 → one note, the stronger one.
    times = np.array([0.48, 0.52])
    heights = np.array([0.4, 0.9])
    kept = onsets_madmom.gate_on_grid(times, heights, _grid(), {})
    assert kept == [(pytest.approx(0.52), pytest.approx(0.9))]
    # 50 ms from the nearest 16th slot with a 40 ms limit → dropped.
    far = onsets_madmom.gate_on_grid(np.array([0.55]), np.array([0.9]), _grid(), {'max_snap_ms': 40})
    assert far == []


def _tone(seconds: float, amp: float, sr: int = 44100) -> np.ndarray:
    return (amp * np.sin(2 * np.pi * 220 * np.arange(int(seconds * sr)) / sr)).astype(np.float32)


def test_rms_gate_drops_onsets_in_silence():
    sr = 44100
    y = np.concatenate([_tone(1.0, 0.5), _tone(1.0, 1e-4)])  # playing, then -74 dB bleed
    keep = onsets_madmom.rms_gate(y, sr, np.array([0.3, 1.5]), -18, -30)
    assert keep.tolist() == [True, False]


def test_rms_gate_judges_a_quiet_passage_against_itself():
    sr = 44100
    # 20 s played softly (-20 dB under the chorus), then a loud chorus with a
    # faint transient (-26 dB) right inside it.
    y = np.concatenate([_tone(20.0, 0.05), _tone(10.0, 0.5), _tone(0.5, 0.025), _tone(10.0, 0.5)])
    keep = onsets_madmom.rms_gate(y, sr, np.array([2.0, 25.0, 30.1]), -18, -30)
    assert keep.tolist() == [True, True, False]


def test_thresholds_scale_with_the_stems_median_peak():
    confident = np.array([1.0, 0.95, 0.9, 0.2])
    hesitant = np.array([0.4, 0.3, 0.2, 0.1])
    assert onsets_madmom.threshold_scale(confident, {}) == pytest.approx(0.925)
    assert onsets_madmom.threshold_scale(hesitant, {}) == pytest.approx(0.3)  # floored
    assert onsets_madmom.threshold_scale(hesitant, {'relative_thresholds': False}) == 1.0
    # A 0.3 peak on a 16th offbeat: clutter on the confident stem, a note on the hesitant one.
    t, h = np.array([1.125]), np.array([0.3])
    assert onsets_madmom.gate_on_grid(t, h, _grid(), {}, scale=0.925) == []
    assert len(onsets_madmom.gate_on_grid(t, h, _grid(), {}, scale=0.3)) == 1


@pytest.fixture
def fake_cnn(monkeypatch):
    sr = 44100
    y = (0.5 * np.sin(2 * np.pi * 220 * np.arange(sr * 4) / sr)).astype(np.float32)
    act = np.zeros(400)
    act[50] = 0.9    # beat 1 (0.5 s)
    act[112] = 0.3   # 1.12 s ≈ a 16th offbeat (1.125 s), weak
    act[150] = 0.15  # beat 3 (1.5 s), weak
    act[250] = 0.9   # beat 5 (2.5 s)
    act[350] = 0.95  # beat 7 (3.5 s) — median peak 0.9, so thresholds scale by 0.9
    monkeypatch.setattr(onsets_madmom, 'load_audio', lambda path, target_sr, mono: (y, sr))
    monkeypatch.setattr(onsets_madmom, 'cnn_onset_activation', lambda y_, sr_: act)


def test_onset_cnn_engine_gates_on_the_upstream_grid(fake_cnn):
    out = onsets_madmom.run_onset_cnn(Path('guitar.ogg'), {'grid': _grid()}, {}, _noop)
    assert out['engine'] == 'onset-cnn'
    assert [o['time_s'] for o in out['onsets']] == pytest.approx([0.5, 1.5, 2.5, 3.5])
    assert all(0.0 <= o['confidence'] <= 1.0 for o in out['onsets'])


def test_onset_cnn_engine_falls_back_to_a_flat_threshold_without_a_grid(fake_cnn):
    out = onsets_madmom.run_onset_cnn(Path('guitar.ogg'), {}, {}, _noop)
    assert [o['time_s'] for o in out['onsets']] == pytest.approx([0.5, 1.12, 2.5, 3.5])


# ── harmonic-cluster ─────────────────────────────────────────────────────


def _pluck(midi: int, dur_s: float, sr: int) -> np.ndarray:
    t = np.arange(int(dur_s * sr)) / sr
    f0 = 440.0 * 2 ** ((midi - 69) / 12)
    tone = sum(np.sin(2 * np.pi * f0 * k * t) / k for k in range(1, 6))
    return (0.3 * tone * np.exp(-3.0 * t)).astype(np.float32)


def test_harmonic_cluster_gives_repeats_one_pitch_and_orders_pitches():
    sr = 22050
    seq = [52, 52, 57, 57, 52, 57]  # E3 E3 A3 A3 E3 A3
    y = np.concatenate([_pluck(m, 0.4, sr) for m in seq])
    times = np.arange(len(seq)) * 0.4
    notes = pitches_harmonic.analyse_notes(y, sr, times, {})
    midi = [n['dominant_midi'] for n in notes]
    assert midi[0] == midi[1] == midi[4] and midi[2] == midi[3] == midi[5]
    assert midi[2] > midi[0]
    assert abs(midi[0] - 52) <= 1 and abs(midi[2] - 57) <= 1
    assert all(n['duration_s'] > 0.1 and not n['ghost'] for n in notes)
    assert notes[0]['cluster'] == notes[1]['cluster'] != notes[2]['cluster']


def test_cluster_spectra_leaves_notes_without_energy_unlabelled():
    rng = np.random.default_rng(0)
    bins = pitches_harmonic._BPO * 6
    spectra = np.abs(rng.normal(size=(5, bins)))
    spectra[2] = 0.0
    labels = pitches_harmonic.cluster_spectra(spectra, 0.10)
    assert labels[2] == 0 and all(labels[i] > 0 for i in (0, 1, 3, 4))
    assert pitches_harmonic.cluster_spectra(np.zeros((3, bins)), 0.10).tolist() == [0, 0, 0]


def test_muted_strum_inherits_the_held_pitch():
    sr = 22050
    rng = np.random.default_rng(0)
    click = np.zeros(int(0.4 * sr), dtype=np.float32)
    click[:int(0.02 * sr)] = 0.3 * rng.standard_normal(int(0.02 * sr))  # 20 ms scratch, then nothing
    y = np.concatenate([_pluck(52, 0.4, sr), click, _pluck(57, 0.4, sr)])
    notes = pitches_harmonic.analyse_notes(y, sr, np.array([0.0, 0.4, 0.8]), {})
    assert notes[1]['ghost'] is True
    assert notes[1]['dominant_midi'] == notes[0]['dominant_midi']
    assert notes[2]['dominant_midi'] > notes[0]['dominant_midi']


def _rhythm_and_riff(riff: list[int | None], sr: int = 22050, step_s: float = 0.4) -> tuple[np.ndarray, np.ndarray]:
    """A low E strummed on every step, with `riff[i]` (or nothing) plucked over it."""
    parts = []
    for m in riff:
        strum = _pluck(40, step_s, sr) + 0.7 * _pluck(47, step_s, sr)  # E2 + B2
        parts.append(strum + (_pluck(m, step_s, sr) if m is not None else 0.0))
    return np.concatenate(parts).astype(np.float32), np.arange(len(riff)) * step_s


def test_top_voice_follows_the_riff_over_a_strummed_chord():
    riff = [62, 69, 67, 72, 69, 67, None, 62, 69, 67, 72, None, 69, 62]  # D4 A4 G4 C5 … over the same chord
    y, times = _rhythm_and_riff(riff)
    root = pitches_harmonic.analyse_notes(y, 22050, times, {})
    assert len({n['dominant_midi'] for n in root}) == 1 and root[0]['dominant_midi'] < 55  # the chord, every time
    top = pitches_harmonic.analyse_notes(y, 22050, times, {'voice': 'top'})
    for want, note, was in zip(riff, top, root):
        if want is None:
            assert note['voice'] == 'rhythm' and note['velocity'] == pytest.approx(0.5 * was['velocity'])
        else:
            assert note['voice'] == 'top' and abs(note['dominant_midi'] - want) <= 1
            assert note['velocity'] == was['velocity'] and note['ghost'] is False
    # A strum with no riff note stays on the line's last pitch, so the lane does not drop to the chord.
    assert top[6]['dominant_midi'] == top[5]['dominant_midi'] and top[11]['dominant_midi'] == top[10]['dominant_midi']


def test_top_voice_leaves_a_stem_without_a_higher_line_alone():
    y, times = _rhythm_and_riff([None] * 10 + [64, 71])
    root = pitches_harmonic.analyse_notes(y, 22050, times, {})
    top = pitches_harmonic.analyse_notes(y, 22050, times, {'voice': 'top'})
    assert top == root and all('voice' not in n for n in top)
    # An onset reported past the end of the audio is a strum with no upper note, not a crash.
    y, times = _rhythm_and_riff([62, 69, 67, 72, 69, 67, 62, 69, 67, 72])
    late = pitches_harmonic.analyse_notes(y, 22050, np.append(times, 60.0), {'voice': 'top', 'rhythm_duck': 3})
    assert late[-1]['voice'] == 'rhythm' and 0.0 <= late[-1]['velocity'] <= 1.0


# ── guitar-lanes ─────────────────────────────────────────────────────────


def _notes(pitches: list[int], step: int = RES // 2) -> list[dict]:
    out = []
    for i, p in enumerate(pitches):
        tick = i * step
        weight = 4 if tick % (4 * RES) == 0 else 3 if tick % RES == 0 else 2 if tick % (RES // 2) == 0 else 1
        out.append({'tick': tick, 'midi': p, 'pitches': [p], 'metric_weight': weight})
    return out


def test_three_pitch_riff_sits_on_three_neighbouring_lanes_from_the_first():
    # Pitches far apart in semitones still take lanes 0, 1, 2 — rank, not distance.
    pitches = [40] * 8 + [52] * 8 + [64] * 8 + [52] * 8 + [40] * 8
    lanes = lanes_guitar.assign_lanes(_notes(pitches), {})
    assert lanes[:8] == [0] * 8 and lanes[8:16] == [1] * 8 and lanes[16:24] == [2] * 8
    assert lanes[24:32] == [1] * 8 and lanes[32:] == [0] * 8


def test_one_misheard_pitch_never_throws_the_hand_across_the_neck():
    pitches = [50, 50, 50, 50, 86, 50, 50, 50] * 6  # an octave-error outlier in every bar
    lanes = lanes_guitar.assign_lanes(_notes(pitches), {})
    assert max(abs(b - a) for a, b in zip(lanes, lanes[1:])) <= 2


def test_lane_never_moves_against_the_pitch():
    rng = np.random.default_rng(1)
    pitches = [int(p) for p in rng.choice([45, 47, 50, 52, 55, 57, 59], size=200)]
    lanes = lanes_guitar.assign_lanes(_notes(pitches), {})
    assert all(0 <= lane <= 4 for lane in lanes)
    for (p0, p1), (l0, l1) in zip(zip(pitches, pitches[1:]), zip(lanes, lanes[1:])):
        if p1 == p0:
            assert l1 == l0
        elif p1 > p0:
            assert l1 >= l0
        else:
            assert l1 <= l0


def test_accent_chords_fall_on_every_fourth_note_phased_to_the_beat():
    # 8th notes starting on the "and" of 4: the accent phase must find the downbeats.
    notes = [{'tick': RES // 2 + i * (RES // 2), 'metric_weight': 0} for i in range(16)]
    for n in notes:
        t = n['tick']
        n['metric_weight'] = 4 if t % (4 * RES) == 0 else 3 if t % RES == 0 else 2
    flags = lanes_guitar.accent_chords(notes, [1] * 16, 4, RES, 2.0)
    chord_ticks = [n['tick'] for n, f in zip(notes, flags) if f]
    assert all(t % (2 * RES) == 0 for t in chord_ticks) and len(chord_ticks) == 4
    assert not any(a and b for a, b in zip(flags, flags[1:]))  # never two in a row


def test_accent_chords_skip_a_line_that_changes_lane_every_note():
    notes = [{'tick': i * (RES // 2), 'metric_weight': 3} for i in range(16)]
    lanes = [0, 1, 2, 3] * 4
    assert not any(lanes_guitar.accent_chords(notes, lanes, 4, RES, 2.0))
    assert sum(lanes_guitar.accent_chords(notes, lanes, 4, RES, 2.0, skip_moving=False)) == 4


def _quantized(pitches: list[int], step: int = RES // 2, duration_s: float = 0.1) -> dict:
    events = []
    for n in _notes(pitches, step):
        events.append({'tick': n['tick'], 'time_s_post': n['tick'] / RES * BEAT_S, 'metric_weight': n['metric_weight'],
                       'dominant_midi': n['midi'], 'all_pitches_midi': [n['midi']], 'polyphony': 1,
                       'dropped': False, 'duration_s': duration_s, 'velocity': 0.8})
    return {'events': events}


def test_guitar_lanes_engine_emits_valid_events_with_about_a_quarter_chords():
    quant = _quantized([45] * 16 + [50] * 16 + [52] * 16 + [45] * 16)
    out = lanes_guitar.run_guitar_lanes(None, {'grid': _grid(), 'quantized': quant}, {}, _noop)
    assert out['engine'] == 'guitar-lanes' and len(out['lanes']) == 64
    for ev in out['lanes']:
        LaneEvent(tick=ev['tick'], frets=ev['frets'], sustain=ev['sustain'])  # adjacent pairs only, no opens
        assert 7 not in ev['frets']
    chords = sum(1 for ev in out['lanes'] if len(ev['frets']) == 2)
    assert chords == 16
    assert out['metric_weights'][str(0)] == 4


def test_guitar_lanes_sustains_long_ringing_notes_only():
    # Whole notes that ring for 1.5 s (3 beats) → sustained, ending before the next note.
    quant = _quantized([45, 50, 45, 50], step=4 * RES, duration_s=1.5)
    out = lanes_guitar.run_guitar_lanes(None, {'grid': _grid(), 'quantized': quant}, {'hold_share': 1.0}, _noop)
    assert all(RES <= ev['sustain'] <= 4 * RES - RES // 4 for ev in out['lanes'])
    short = lanes_guitar.run_guitar_lanes(None, {'grid': _grid(), 'quantized': _quantized([45, 50, 45, 50])},
                                          {'hold_share': 1.0}, _noop)
    assert all(ev['sustain'] == 0 for ev in short['lanes'])


# ── density, holds, slides (guitar_phrasing) ─────────────────────────────

def _max_in_span(times: list[float], span_s: float) -> int:
    return max(sum(1 for u in times if t <= u < t + span_s) for t in times)


def test_select_notes_respects_burst_sustained_and_absolute_caps():
    n = 8 * 40  # 8 notes/s for 40 s
    ticks = list(range(n))
    times = [i / 8 for i in range(n)]
    scores = [float(4 - (i % 4)) for i in range(n)]
    kept = guitar_phrasing.select_notes(ticks, times, scores, max_nps=2.0, max_peak_nps=3.0)
    kept_times = [times[i] for i in kept]
    assert kept == sorted(kept)
    assert _max_in_span(kept_times, 10.0) <= 30 and _max_in_span(kept_times, 30.0) <= 60
    assert all(i % 4 == 0 for i in kept)  # the strongest positions fill the caps first
    capped = guitar_phrasing.select_notes(ticks, times, scores, max_nps=2.0, max_peak_nps=3.0, max_notes=40)
    assert 30 <= len(capped) <= 40
    assert times[capped[-1]] > 30  # thinned evenly, not cut off at the end
    assert len(guitar_phrasing.select_notes(ticks, times, scores, max_notes=25)) == 25
    assert len(guitar_phrasing.select_notes(ticks, times, scores)) == n  # no cap, nothing dropped


def test_a_note_that_changes_pitch_outranks_a_repeat():
    repeat = guitar_phrasing.note_importance(2, 0.8, False, False, moves=False)
    assert guitar_phrasing.note_importance(2, 0.8, False, False, moves=True) > repeat
    assert guitar_phrasing.note_importance(3, 0.8, False, False, moves=False) > repeat + 4  # the beat still wins


def test_hold_ticks_holds_ringing_notes_that_have_room():
    hold = guitar_phrasing.hold_ticks
    assert hold(RES, RES, RES) == RES - RES // 4          # a beat of room, ringing through it
    assert hold(RES, RES // 2, RES) == 0                  # no room
    assert hold(RES // 4, RES, RES) == 0                  # a stab: died early
    assert hold(RES + RES // 4, 6 * RES, RES) == 2 * RES - RES // 4  # long rest: at least to the second beat
    assert hold(5 * RES, 6 * RES, RES) == 5 * RES         # long rest, long ring: as long as it rings
    assert hold(3 * RES, None, RES) == 3 * RES            # last note of the chart
    assert hold(RES // 2, None, RES) == 0
    assert hold(RES, RES, RES, {'hold_min_gap_beats': 2.0}) == 0


def test_sound_carries_on_through_notes_that_ring_into_each_other():
    ticks = [0, RES, 2 * RES, 3 * RES, 8 * RES]
    rings = [RES, RES, RES // 4, RES, RES // 2]  # the third note is a stab: the sound stops there
    sound = guitar_phrasing.sounding_ticks(ticks, rings, RES)
    assert sound == [2 * RES + RES // 4, RES + RES // 4, RES // 4, RES, RES // 2]


def test_apply_holds_holds_at_most_the_share_ringing_notes_first():
    # Every fourth note rings on its own; the others only have room because the playing carries on.
    events = [{'tick': i * RES, 'frets': [0], 'sustain': 99, 'ring': RES if i % 4 == 1 else RES // 8,
               'sound': 4 * RES} for i in range(20)]
    events[1]['slide'] = {'id': 1, 'role': 'start'}
    events[19]['sound'] = events[19]['ring']  # nothing follows the last note to carry it on
    assert guitar_phrasing.apply_holds(events, RES) == 2  # 10 % of 20
    held = [i for i, ev in enumerate(events) if ev['sustain']]
    assert set(held) < {5, 9, 13, 17}  # the ringing ones go first; never a slide start
    assert guitar_phrasing.apply_holds(events, RES, {'hold_share': 0.3}) == 6
    held = [i for i, ev in enumerate(events) if ev['sustain']]
    assert {5, 9, 13, 17} <= set(held) and 1 not in held  # then notes the playing carries on from
    assert all(events[i]['sustain'] == RES - RES // 4 for i in held)
    assert guitar_phrasing.apply_holds(events, RES, {'hold_share': 1.0}) == 18
    # With few holds to give out, a long note is held before a short one.
    long_first = [{'tick': t, 'frets': [0], 'sustain': 0, 'ring': r} for t, r in
                  ((0, RES), (RES, RES), (2 * RES, RES), (3 * RES, 4 * RES), (7 * RES, RES), (8 * RES, RES // 8))]
    assert guitar_phrasing.apply_holds(long_first, RES, {'hold_share': 0.15}) == 1
    assert long_first[3]['sustain'] == 4 * RES - RES // 4
    assert guitar_phrasing.apply_holds(events, RES, {'hold_share': 0}) == 0
    assert not any(ev['sustain'] for ev in events)


def _line(lanes: list[int], step: int = RES, ring: int = RES) -> list[dict]:
    return [{'tick': i * step, 'frets': [lane], 'sustain': 0, 'ring': ring, 'midi': 50 + 2 * lane, 'velocity': 0.7}
            for i, lane in enumerate(lanes)]


def test_mark_slides_joins_one_note_in_ten_in_short_chains():
    events = _line([0, 1, 2, 1] * 25)
    events[10]['frets'] = [1, 2]  # a chord never slides
    count = guitar_phrasing.mark_slides(events, RES)
    assert count == 10
    roles = [(ev.get('slide') or {}).get('role') for ev in events]
    assert sum(1 for r in roles if r in ('start', 'middle')) == count
    assert roles[10] is None and roles[9] not in ('start', 'middle')  # neither from nor into the chord
    run = 0
    for i, role in enumerate(roles):
        if role in ('start', 'middle'):
            run += 1
            assert events[i]['sustain'] == 0 and len(events[i]['frets']) == 1
            assert roles[i + 1] in ('middle', 'end')
            assert events[i + 1]['slide']['id'] == events[i]['slide']['id']
            assert 1 <= abs(events[i + 1]['frets'][0] - events[i]['frets'][0]) <= 2
        else:
            run = 0
        assert run <= 3
    assert guitar_phrasing.mark_slides(events, RES, {'slide_share': 0}) == 0
    assert all('slide' not in ev for ev in events)


def test_mark_slides_needs_a_lane_step_and_a_gap_in_range():
    assert guitar_phrasing.mark_slides(_line([2] * 40), RES) == 0            # same lane
    assert guitar_phrasing.mark_slides(_line([0, 1] * 20, step=RES // 4), RES) == 0  # too fast
    assert guitar_phrasing.mark_slides(_line([0, 1] * 20, step=4 * RES), RES) == 0   # too far apart
    assert guitar_phrasing.mark_slides(_line([0, 4] * 20), RES) == 0         # too wide a jump


def test_slides_are_serialized_the_way_the_editor_writes_them():
    lanes = [
        {'tick': 0, 'frets': [0], 'sustain': 0, 'slide': {'id': 1, 'role': 'start'}},
        {'tick': RES, 'frets': [1], 'sustain': 0, 'slide': {'id': 1, 'role': 'middle'}},
        {'tick': 2 * RES, 'frets': [2], 'sustain': RES, 'slide': {'id': 1, 'role': 'end'}},
        {'tick': 4 * RES, 'frets': [3], 'sustain': 0},
    ]
    grid = {**_grid(), 'sections': []}
    chart = serialize_chart(grid, {'ExpertSingle': {'lanes': lanes}}, 'song', RES)
    section = chart.split('[ExpertSingle]')[1].split('}')[0]
    rows = [r.strip() for r in section.splitlines() if '=' in r]
    assert rows == ['0 = E slide 0', f'{RES} = N 1 0', f'{RES} = E slide 1', f'{2 * RES} = N 2 {RES}',
                    f'{4 * RES} = N 3 0']
    meta = chart.split('[SlideMeta_ExpertSingle]')[1].split('}')[0]
    meta_rows = [r.strip() for r in meta.splitlines() if '=' in r]
    assert meta_rows == ['0 = SL 0 1', f'{RES} = SL 1 1', f'{2 * RES} = SL 2 1']
    plain = serialize_chart(grid, {'ExpertSingle': {'lanes': [lanes[3]]}}, 'song', RES)
    assert 'SlideMeta' not in plain and 'E slide' not in plain
    # The evaluator counts a slide start (no N row) as a note.
    parsed = parse_chart(chart).sections['ExpertSingle']
    assert [(t, f) for t, f, _s in parsed] == [(0, 0), (RES, 1), (2 * RES, 2), (4 * RES, 3)]


def test_a_slide_chain_broken_after_marking_is_written_as_plain_notes():
    lanes = [
        {'tick': 0, 'frets': [0], 'sustain': 0, 'slide': {'id': 1, 'role': 'start'}},
        {'tick': RES, 'frets': [0], 'sustain': 0, 'slide': {'id': 1, 'role': 'end'}},  # re-laned onto the same lane
        {'tick': 2 * RES, 'frets': [1], 'sustain': 0, 'slide': {'id': 2, 'role': 'start'}},
        {'tick': 3 * RES, 'frets': [2, 3], 'sustain': 0, 'slide': {'id': 2, 'role': 'end'}},  # turned into a chord
        {'tick': 4 * RES, 'frets': [1], 'sustain': 0, 'slide': {'role': 'start'}},            # no id, no partner
    ]
    chart = serialize_chart({**_grid(), 'sections': []}, {'ExpertSingle': {'lanes': lanes}}, 'song', RES)
    assert 'E slide' not in chart and 'SlideMeta' not in chart
    assert len(parse_chart(chart).sections['ExpertSingle']) == 6


def test_guitar_lanes_thins_a_wall_of_sixteenths_to_a_playable_density():
    quant = _quantized([45, 45, 47, 45] * 120, step=RES // 4)  # 8 notes/s for 60 s
    up = {'grid': _grid(120), 'quantized': quant}
    out = lanes_guitar.run_guitar_lanes(None, up, {}, _noop)['lanes']
    times = [ev['tick'] / RES * BEAT_S for ev in out]
    assert _max_in_span(times, 10.0) <= 60 and _max_in_span(times, 30.0) <= 150
    assert 250 <= len(out) <= 300
    assert len(lanes_guitar.run_guitar_lanes(None, up, {'max_notes': 100}, _noop)['lanes']) <= 100
    uncapped = lanes_guitar.run_guitar_lanes(None, up, {'max_nps': 0, 'max_peak_nps': 0, 'max_notes': 0}, _noop)
    assert len(uncapped['lanes']) == 480


def test_a_clearly_struck_note_outranks_a_loud_one():
    faint = guitar_phrasing.note_importance(2, 0.9, False, False, False, strike=0.2)
    clear = guitar_phrasing.note_importance(2, 0.1, False, False, False, strike=0.9)
    assert clear > faint
    # Charts without `strike` (other pitch engines, older runs) still rank by loudness.
    assert guitar_phrasing.note_importance(2, 0.9, False, False, False) > guitar_phrasing.note_importance(
        2, 0.1, False, False, False)
    assert guitar_phrasing.note_importance(3, 0.1, False, False, False, strike=0.0) > clear  # the beat still wins


def test_guitar_lanes_thinning_keeps_the_clearly_struck_sixteenths():
    quant = _quantized([45] * 480, step=RES // 4)  # 8 notes/s for 60 s
    for k, ev in enumerate(quant['events']):
        # The 16ths before each 8th are faint but loud; the ones after it clear but quiet.
        ev['strike'], ev['velocity'] = {1: (0.9, 0.1), 3: (0.1, 0.9)}.get(k % 4, (0.8, 0.5))
    out = lanes_guitar.run_guitar_lanes(None, {'grid': _grid(120), 'quantized': quant}, {}, _noop)['lanes']
    kept = {ev['tick'] // (RES // 4) % 4 for ev in out}
    assert 1 in kept and 3 not in kept
    assert all(ev['strike'] in (0.8, 0.9) for ev in out)
    # A dropped event's strike is not taken over by the note on its tick.
    quant['events'].append({**quant['events'][0], 'dropped': True, 'strike': 1.0})
    quant['events'][0]['strike'] = 0.3
    again = lanes_guitar.run_guitar_lanes(None, {'grid': _grid(120), 'quantized': quant},
                                          {'max_nps': 0, 'max_peak_nps': 0, 'max_notes': 0}, _noop)['lanes']
    assert again[0]['tick'] == 0 and again[0]['strike'] == 0.3


def test_harmonic_cluster_reports_strike_and_the_quantizer_passes_it_on(tmp_path):
    import soundfile as sf
    from app.services.pipeline.engines import quantized_engines

    sr = 22050
    seq = [52, 57, 52, 57]
    sf.write(str(tmp_path / 'guitar.wav'), np.concatenate([_pluck(m, 0.5, sr) for m in seq]), sr)
    onsets = [{'time_s': 1.0, 'confidence': 0.25}, {'time_s': 0.0, 'confidence': 0.9},  # not in time order
              {'time_s': 1.5, 'confidence': 1.7}, {'time_s': 0.5}]
    up = {'onsets': {'engine': 'onset-cnn', 'onsets': onsets + [{'time_s': 1.75, 'confidence': float('nan')}]}}
    pitches = pitches_harmonic.run_harmonic_cluster(tmp_path / 'guitar.wav', up, {}, _noop)
    pitches['per_onset'].pop()  # the NaN onset: no strike
    assert [n['time_s'] for n in pitches['per_onset']] == [0.0, 0.5, 1.0, 1.5]
    assert [n.get('strike') for n in pitches['per_onset']] == [0.9, None, 0.25, 1.0]
    quant = quantized_engines.run_nearest_grid(None, {'grid': _grid(), 'pitches': pitches}, {}, _noop)
    assert [e.get('strike') for e in quant['events']] == [0.9, None, 0.25, 1.0]
    # Another detector's confidence is on another scale: no strike, thinning goes by loudness.
    other = pitches_harmonic.run_harmonic_cluster(tmp_path / 'guitar.wav',
                                                  {'onsets': {'engine': 'aubio', 'onsets': onsets}}, {}, _noop)
    assert all('strike' not in n for n in other['per_onset'])


def test_reduction_ranks_by_strike_and_a_riff_note_takes_the_mean_strike():
    clear = difficulty_guitar.importance({'velocity': 0.1, 'strike': 0.9}, 2, False)
    assert clear > difficulty_guitar.importance({'velocity': 0.9, 'strike': 0.2}, 2, False)
    bars = [0, 4 * RES, 8 * RES, 12 * RES]
    notes = [{'tick': b + k * RES, 'midi': 45, 'pitches': [45], 'velocity': 0.5, 'duration_s': 0.1,
              'metric_weight': 1, 'strike': s}
             for b, s in zip(bars[:3], (0.2, 0.6, 1.0)) for k in range(4)]
    voted = guitar_riffs.vote_notes(notes, bars, [[0, 1, 2]], None)
    assert len(voted) == 12 and all(abs(n['strike'] - 0.6) < 1e-9 for n in voted)


def test_guitar_lanes_holds_and_slides_a_ringing_line():
    # Quarter notes walking over three pitches, each ringing into the next.
    quant = _quantized([45, 47, 49, 47] * 16, step=RES, duration_s=0.5)
    out = lanes_guitar.run_guitar_lanes(None, {'grid': _grid(16), 'quantized': quant}, {}, _noop)['lanes']
    assert len(out) == 64
    slides = [ev for ev in out if (ev.get('slide') or {}).get('role') in ('start', 'middle')]
    holds = [ev for ev in out if ev['sustain'] >= RES // 2]
    assert len(slides) == 6 and len(holds) == 7   # 10 % of the notes each, though every note rings into the next
    assert all(ev['sustain'] == RES - RES // 4 for ev in holds if ev is not out[-1])
    assert not any(ev['sustain'] for ev in slides)
    assert all(ev['ring'] == RES for ev in out)


# ── guitar-reduction ─────────────────────────────────────────────────────


def test_select_spaced_keeps_the_best_notes_at_least_a_gap_apart():
    ticks = [0, 48, 96, 144, 192]
    times = [t / RES * BEAT_S for t in ticks]
    kept = difficulty_guitar.select_spaced(ticks, times, [40, 10, 20, 10, 30], RES // 2, 0.0)
    assert [ticks[i] for i in kept] == [0, 96, 192]


def test_fold_lanes_is_monotone_and_keeps_the_most_changes():
    lanes = [0, 1, 0, 1, 3, 4, 3, 4, 2]
    folded = difficulty_guitar.fold_lanes(lanes, 2)
    assert max(folded) <= 2 and min(folded) >= 0
    for (a0, a1), (b0, b1) in zip(zip(lanes, lanes[1:]), zip(folded, folded[1:])):
        assert (b1 - b0) * (a1 - a0) >= 0  # never reverses a direction
    # 0↔1 and 3↔4 are the changes in use: both must survive the fold.
    assert folded[0] != folded[1] and folded[4] != folded[5]
    assert difficulty_guitar.fold_lanes(lanes, 4) == lanes
    assert difficulty_guitar.fold_lanes([0, 5, 6], 4) == [0, 4, 4]  # out-of-range lanes are clamped


# ── chords where the guitar plays them ────────────────────────────────────

def test_heard_chords_takes_the_fullest_share_and_defers_without_scores():
    scores = [0.1, 2.0, None, -1.0, 1.5, 0.0, 0.4, -0.3, 0.9, 0.2]
    assert [i for i, c in enumerate(guitar_phrasing.heard_chords(scores, 0.3)) if c] == [1, 4, 8]
    assert guitar_phrasing.heard_chords(scores, 0.0) == [False] * 10
    # Under half the notes scored (another pitch engine): the caller keeps its own rule.
    assert guitar_phrasing.heard_chords([None] * 6 + [1.0] * 4, 0.3) is None
    assert guitar_phrasing.heard_chords([], 0.3) is None
    # A handful of fully scored notes is still scored; a reduced level is told what the whole chart was.
    assert guitar_phrasing.heard_chords([0.1, 0.9, 0.2], 0.0) == [False, False, False]
    assert guitar_phrasing.heard_chords([None, None, 0.9], 0.34, scored=True) == [False, False, True]
    assert guitar_phrasing.heard_chords([0.1, 0.9, 0.2], 0.34, scored=False) is None


def test_chord_scores_rank_full_spectra_above_single_strings():
    frame_s = pitches_harmonic._HOP / pitches_harmonic._SR
    times = np.arange(16) * 0.5 + 0.1
    cqt = np.full((pitches_harmonic._BPO * pitches_harmonic._OCTAVES, int(9.0 / frame_s)), 1e-4, dtype=np.float32)
    for i, t in enumerate(times):
        for root in ([12, 33, 45, 60] if i % 2 else [12]):  # every other note: four strings, not one
            for h in range(1, 13):  # each string with its overtones
                k = root + int(round(pitches_harmonic._BPO * np.log2(h)))
                cqt[k, int(t / frame_s):int((t + 0.3) / frame_s)] += 1.0 / h
    same = np.ones(16)
    scores = pitches_harmonic.chord_scores(cqt, times, same, same, [45] * 16)
    assert min(scores[1::2]) > max(scores[0::2])
    # A note that moves to a new pitch is less chord-like than one that repeats it, all else equal.
    flat = np.full_like(cqt, 1.0)
    moving = pitches_harmonic.chord_scores(flat, times, same, same, [45] * 8 + [47] + [47] * 7)
    assert moving[8] < moving[9] and moving[9] == pytest.approx(moving[7])
    # Ringing longer and sounding louder both count towards a chord.
    more = np.where(np.arange(16) == 5, 3.0, 1.0)
    for ring, level in ((more, same), (same, more)):
        other = pitches_harmonic.chord_scores(flat, times, level, ring, [45] * 16)
        assert other[5] > other[4] and other[4] == pytest.approx(other[6])
    assert pitches_harmonic.chord_scores(cqt, times[:5], same[:5], same[:5], [45] * 5) == [None] * 5
    silent = pitches_harmonic.chord_scores(np.zeros_like(cqt), times, same, same, [45] * 16)
    assert silent == [None] * 16


def test_harmonic_cluster_scores_strummed_chords_above_single_notes(tmp_path):
    import soundfile as sf
    from app.services.pipeline.engines import quantized_engines

    sr = 22050
    single = _pluck(52, 0.5, sr)
    chord = (_pluck(52, 0.5, sr) + _pluck(56, 0.5, sr) + _pluck(59, 0.5, sr) + _pluck(64, 0.5, sr)) / 2.0
    sf.write(str(tmp_path / 'guitar.wav'), np.concatenate([chord if i % 2 else single for i in range(16)]), sr)
    up = {'onsets': {'engine': 'onset-cnn', 'onsets': [{'time_s': 0.5 * i, 'confidence': 0.8} for i in range(16)]}}
    notes = pitches_harmonic.run_harmonic_cluster(tmp_path / 'guitar.wav', up, {}, _noop)
    scores = [n['chordness'] for n in notes['per_onset']]
    assert min(scores[1::2]) > max(scores[0::2])
    quant = quantized_engines.run_nearest_grid(None, {'grid': _grid(), 'pitches': notes}, {}, _noop)
    assert [e['chordness'] for e in quant['events']] == scores


def test_guitar_lanes_puts_chords_where_the_notes_sound_full():
    quant = _quantized([45] * 64)
    for k, ev in enumerate(quant['events']):
        ev['chordness'] = 2.0 if 16 <= k < 32 else -0.5
    up = {'grid': _grid(), 'quantized': quant}
    out = lanes_guitar.run_guitar_lanes(None, up, {'chord_share': 0.25, 'riff_strength': 0}, _noop)['lanes']
    assert [len(ev['frets']) == 2 for ev in out] == [16 <= k < 32 for k in range(64)]
    assert all(ev['chordness'] in (2.0, -0.5) for ev in out)
    none = lanes_guitar.run_guitar_lanes(None, up, {'chord_share': 0, 'riff_strength': 0}, _noop)['lanes']
    assert all(len(ev['frets']) == 1 for ev in none)


def test_reduction_keeps_chords_on_the_full_notes_and_none_on_easy():
    lanes = [{'tick': i * RES, 'frets': [1, 2] if i % 4 == 1 else [1], 'sustain': 0, 'velocity': 0.7,
              'chordness': 2.0 if i % 4 == 1 else -0.5} for i in range(64)]
    up = {'grid': _grid(16), 'lanes_filtered': {'lanes': lanes}}
    out = difficulty_guitar.run_guitar_reduction(None, up, {'hard': {'chord_share': 0.25}}, _noop)['by_difficulty']
    hard = out['hard']['lanes']
    assert len(hard) == 64 and [len(ev['frets']) == 2 for ev in hard] == [i % 4 == 1 for i in range(64)]
    assert out['easy']['lanes'] and all(len(ev['frets']) == 1 for ev in out['easy']['lanes'])
    # Three notes are enough to go by, a missing share means the default, and Medium keeps to its lane range.
    few = {'grid': _grid(16), 'lanes_filtered': {'lanes': [dict(ev, frets=[3, 4]) for ev in lanes[:3]]}}
    small = difficulty_guitar.run_guitar_reduction(None, few, {'hard': {'chord_share': None}}, _noop)['by_difficulty']
    assert [len(ev['frets']) for ev in small['hard']['lanes']] == [1, 2, 1]
    assert all(len(ev['frets']) == 1 for ev in small['easy']['lanes'])
    assert all(max(ev['frets']) <= 3 for ev in out['medium']['lanes'])
    assert any(len(ev['frets']) == 2 for ev in out['medium']['lanes'])
    # An Expert chart written without chords stays without them at every level.
    bare = {'grid': _grid(16), 'lanes_filtered': {'lanes': [dict(ev, frets=[1]) for ev in lanes]}}
    for level in difficulty_guitar.run_guitar_reduction(None, bare, {}, _noop)['by_difficulty'].values():
        assert level['lanes'] and all(len(ev['frets']) == 1 for ev in level['lanes'])
    # Without a fullness reading the accent rule still applies, Easy included.
    for ev in lanes:
        del ev['chordness']
    plain = difficulty_guitar.run_guitar_reduction(None, up, {}, _noop)['by_difficulty']
    assert any(len(ev['frets']) == 2 for ev in plain['easy']['lanes'])


def _expert_sixteenths(bars: int = 4) -> dict:
    lanes = []
    for i in range(bars * 16):
        lane = (i // 16) % 5
        lanes.append({'tick': i * (RES // 4), 'frets': [lane], 'sustain': 0, 'velocity': 0.7})
    return {'lanes': lanes}


def test_guitar_reduction_spacing_and_lane_ranges():
    up = {'grid': _grid(), 'lanes_filtered': _expert_sixteenths()}
    out = difficulty_guitar.run_guitar_reduction(None, up, {}, _noop)['by_difficulty']
    spec = {'hard': (RES // 2, 4), 'medium': (RES, 3), 'easy': (2 * RES, 2)}
    for diff, (gap, max_lane) in spec.items():
        evs = out[diff]['lanes']
        ticks = [e['tick'] for e in evs]
        assert ticks == sorted(ticks) and len(ticks) > 0
        assert min(b - a for a, b in zip(ticks, ticks[1:])) >= gap
        assert all(t % gap == 0 for t in ticks)  # the strongest positions win
        for e in evs:
            LaneEvent(tick=e['tick'], frets=e['frets'], sustain=e['sustain'])
            assert max(e['frets']) <= max_lane
        chords = sum(1 for e in evs if len(e['frets']) == 2)
        assert 0 < chords <= len(evs) // 2
    assert len(out['hard']['lanes']) > len(out['medium']['lanes']) > len(out['easy']['lanes'])


def test_guitar_reduction_keeps_an_isolated_syncopation():
    # A lone note on the "and" of 2 has no stronger neighbour: every level keeps it.
    lanes = [{'tick': 0, 'frets': [0], 'sustain': 0}, {'tick': RES + RES // 2, 'frets': [1], 'sustain': 0},
             {'tick': 4 * RES, 'frets': [0], 'sustain': 0}]
    out = difficulty_guitar.run_guitar_reduction(None, {'grid': _grid(), 'lanes_filtered': {'lanes': lanes}},
                                                 {'accent_chord_every': 0}, _noop)['by_difficulty']
    assert [e['tick'] for e in out['medium']['lanes']] == [0, RES + RES // 2, 4 * RES]
    assert [e['tick'] for e in out['easy']['lanes']] == [0, 4 * RES]


# ── presets ──────────────────────────────────────────────────────────────


def test_guitar_v1_preset_uses_registered_engines():
    from app.routers.generation_presets import BUILTIN_PRESETS, GUITAR_PRESET

    preset = next(p for p in BUILTIN_PRESETS if p['name'] == GUITAR_PRESET)
    gen = preset['generation']
    for key, stage in (('grid', Stage.GRID), ('onsets', Stage.ONSETS), ('pitches', Stage.PITCHES),
                       ('quantized', Stage.QUANTIZED), ('lanes_expert', Stage.LANES_EXPERT),
                       ('lanes_filtered', Stage.LANES_FILTERED), ('difficulty', Stage.LANES_HARD)):
        assert get_engine(stage, gen[key]['engine']) is not None
    assert gen['onsets']['engine'] == 'onset-cnn' and gen['difficulty']['engine'] == 'guitar-reduction'


def test_auto_preset_resolves_per_stem():
    from app.routers.generation_presets import BUILTIN_PRESETS, GUITAR_PRESET, auto_preset_for

    for stem in ('guitar', 'bass', 'piano', 'other', 'rhythm', 'song'):
        auto = auto_preset_for(stem)
        assert auto is not None and auto['name'] == 'auto' and auto['resolves_to'] == GUITAR_PRESET
        assert auto['generation']['lanes_expert']['engine'] == 'guitar-lanes'
    drums = auto_preset_for('drums')
    assert drums is not None and drums['resolves_to'].startswith('drums-v')
    assert any(p['name'] == drums['resolves_to'] and 'drums' in p['stems'] for p in BUILTIN_PRESETS)
    assert drums['generation']['lanes_expert']['engine'] == 'drum-gm'


def test_guitar_reduction_caps_density_and_reholds_the_notes_it_keeps():
    # Expert: 120 BPM for 60 s; every other bar is 8ths, the rest one note a beat. All ring two beats.
    ticks = [b * 4 * RES + k * (RES // 2) for b in range(30) for k in range(0, 8, 1 + b % 2)]
    lanes = [{'tick': t, 'frets': [(i // 8) % 5], 'sustain': 0, 'ring': 2 * RES, 'midi': 45 + (i // 8) % 5,
              'velocity': 0.7} for i, t in enumerate(ticks)]
    up = {'grid': _grid(30), 'lanes_filtered': {'lanes': lanes}}
    out = difficulty_guitar.run_guitar_reduction(None, up, {}, _noop)['by_difficulty']
    caps = {'hard': (50, 114), 'medium': (24, 54), 'easy': (13, 30)}
    for diff, (burst, sustained) in caps.items():
        evs = out[diff]['lanes']
        times = [e['tick'] / RES * BEAT_S for e in evs]
        assert _max_in_span(times, 10.0) <= burst and _max_in_span(times, 30.0) <= sustained
        held = [e for e in evs if e['sustain'] >= RES // 2]
        assert 0 < len(held) <= -(-len(evs) // 10)
        for a, b in zip(evs, evs[1:]):
            assert a['tick'] + a['sustain'] < b['tick']
            # Never held over an Expert note that this level dropped.
            assert not any(a['tick'] < t < a['tick'] + a['sustain'] for t in ticks)
            if (a.get('slide') or {}).get('role') in ('start', 'middle'):
                assert a['sustain'] == 0 and b['slide']['id'] == a['slide']['id']
    assert len(out['hard']['lanes']) > len(out['medium']['lanes']) > len(out['easy']['lanes'])
    assert all(len(v['lanes']) <= 900 for v in out.values())


# ── guitar_riffs ─────────────────────────────────────────────────────────

RIFF_A = [(0, 45), (192, 48), (288, 50), (384, 45), (576, 52), (672, 50)]  # (ticks into the bar, MIDI)
RIFF_B = [(0, 57), (96, 55), (192, 52), (384, 57), (480, 60), (576, 59)]


def _riff_song(tmp_path, order: str, riffs: dict) -> tuple[Path, list[dict]]:
    """Audio of one bar per letter of `order`, and the notes a perfect ear would hear."""
    import soundfile as sf

    sr = 22050
    audio = np.zeros(int((len(order) * 4 * BEAT_S + 1) * sr), dtype=np.float32)
    events = []
    for b, name in enumerate(order):
        for slot, midi in riffs.get(name, []):
            t = (b * 4 + slot / RES) * BEAT_S
            x = np.arange(int(0.35 * sr)) / sr
            f = 440.0 * 2 ** ((midi - 69) / 12)
            tone = sum(np.sin(2 * np.pi * f * h * x) / h for h in (1, 2, 3)) * np.exp(-5 * x) * 0.2
            i = int(t * sr)
            audio[i:i + len(tone)] += tone.astype(np.float32)
            events.append({'tick': b * 4 * RES + slot, 'dominant_midi': midi, 'all_pitches_midi': [midi],
                           'velocity': 0.7, 'duration_s': 0.35, 'metric_weight': 1})
    path = tmp_path / 'guitar.wav'
    sf.write(path, audio, sr)
    return path, events


def _bars(events: list[dict]) -> dict[int, list[tuple]]:
    out: dict[int, list[tuple]] = {}
    for ev in events:
        out.setdefault(ev['tick'] // (4 * RES), []).append(
            (ev['tick'] % (4 * RES), tuple(ev['frets']), ev['sustain'], (ev.get('slide') or {}).get('role')))
    return out


def test_repeated_riff_is_charted_the_same_at_every_level(tmp_path):
    order = 'AABBAABB'
    path, events = _riff_song(tmp_path, order, {'A': RIFF_A, 'B': RIFF_B})
    # Each repeat is heard with a different mistake: a note missed, a wrong pitch, a note too many.
    heard = [dict(e) for e in events if e['tick'] != 4 * RES + 288]
    wrong = next(e for e in heard if e['tick'] == 5 * 4 * RES + 192)
    wrong.update(dominant_midi=64, all_pitches_midi=[64])
    heard.append({**heard[0], 'tick': 6 * 4 * RES + 48, 'velocity': 0.4})
    heard.sort(key=lambda e: e['tick'])
    up = {'grid': _grid(len(order)), 'quantized': {'events': heard}}

    expert = lanes_guitar.run_guitar_lanes(path, up, {}, _noop)
    rows = _bars(expert['lanes'])
    assert [slot for slot, *_ in rows[1]] == [slot for slot, _ in RIFF_A]  # the missed note is back
    assert [slot for slot, *_ in rows[6]] == [slot for slot, _ in RIFF_B]  # the stray one is gone
    assert all(str(e['tick']) in expert['metric_weights'] for e in expert['lanes'])
    filtered = get_engine(Stage.LANES_FILTERED, 'identity').runner(None, {'lanes_expert': expert}, {}, _noop)
    levels = difficulty_guitar.run_guitar_reduction(
        None, {'grid': up['grid'], 'lanes_filtered': filtered}, {}, _noop)['by_difficulty']
    for lanes in (expert['lanes'], *(level['lanes'] for level in levels.values())):
        rows = _bars(lanes)
        assert rows[0] == rows[1] == rows[4] == rows[5] and rows[2] == rows[3] == rows[6] == rows[7]
        assert rows[0] != rows[2]

    off = lanes_guitar.run_guitar_lanes(path, up, {'riff_strength': 0}, _noop)['lanes']
    assert [e['tick'] for e in off] == [e['tick'] for e in heard]
    assert off == lanes_guitar.run_guitar_lanes(None, up, {}, _noop)['lanes']  # no audio: charted as heard


def _note(tick: int, midi: int, velocity: float = 0.7) -> dict:
    return {'tick': tick, 'midi': midi, 'pitches': [midi], 'velocity': velocity, 'duration_s': 0.3, 'metric_weight': 1}


def test_vote_notes_leaves_other_bars_alone_and_adds_nothing_where_the_guitar_is_silent():
    bar = 4 * RES
    bars = [i * bar for i in range(5)]
    notes = [_note(0, 45), _note(RES, 47), _note(bar, 45), _note(bar + RES, 47), _note(2 * bar, 45),
             _note(3 * bar + 5, 60)]
    out = guitar_riffs.vote_notes(notes, bars, [[0, 1, 2]])
    assert [n['tick'] for n in out] == [0, RES, bar, bar + RES, 2 * bar, 2 * bar + RES, 3 * bar + 5]
    assert out[-1] == notes[-1] and 'riff' not in out[-1]
    assert {(n['riff'], n['bar'], n['slot']) for n in out[4:6]} == {(0, 2, 0), (0, 2, RES)}
    levels = np.ones((4, guitar_riffs.SLICES))
    levels[2, 2:] = 0.0  # the guitar stops after the first beat of the third bar
    ticks = [n['tick'] for n in guitar_riffs.vote_notes(notes, bars, [[0, 1, 2]], levels)]
    assert 2 * bar in ticks and 2 * bar + RES not in ticks


def test_vote_notes_with_two_repeats_keeps_what_both_have():
    bar = 4 * RES
    first, second = [0, RES, 2 * RES, 480], [0, RES, 2 * RES, 3 * RES]
    notes = [_note(t, 45) for t in first] + [_note(bar + t, 45) for t in second]
    out = guitar_riffs.vote_notes(notes, [0, bar, 2 * bar], [[0, 1]])
    assert [n['tick'] for n in out] == [0, RES, 2 * RES, bar, bar + RES, bar + 2 * RES]
    # Too little in common to be the same riff: charted as heard.
    notes = [_note(t, 45) for t in (0, 96, 288, 480)] + [_note(bar + t, 45) for t in (0, 192, 384, 576)]
    assert guitar_riffs.vote_notes(notes, [0, bar, 2 * bar], [[0, 1]]) == notes


def test_bars_of_another_length_or_without_notes_are_not_a_repeat():
    bar = 4 * RES
    bars = [0, bar, 2 * bar, 2 * bar + 3 * RES, 3 * bar + 3 * RES]
    notes = [_note(0, 45), _note(bar, 45), _note(2 * bar, 45)]
    assert guitar_riffs.find_riffs([1, 1, 1, 1], bars, notes) == [[0, 1]]
    assert guitar_riffs.bar_ticks({'downbeats': [RES, 5 * RES]}, 9 * RES, RES) == [0, RES, 5 * RES, 9 * RES, 13 * RES]
    assert guitar_riffs.bar_ticks({}, RES, RES) == [0, 4 * RES]


def test_select_notes_keeps_or_drops_a_riff_note_everywhere():
    ticks = [0, 48, 768, 816, 1536, 1584]
    times = [t / RES * BEAT_S for t in ticks]
    scores = [10.0, 1.0, 1.0, 10.0, 10.0, 1.0]  # the second repeat was heard the other way round
    assert guitar_phrasing.select_notes(ticks, times, scores, gap_ticks=RES) == [0, 3, 4]
    twins = [[0, 2, 4], [1, 3, 5]]
    assert guitar_phrasing.select_notes(ticks, times, scores, gap_ticks=RES, twins=twins) == [0, 2, 4]


def test_nearly_silent_bars_are_not_taken_for_one_riff():
    rng = np.random.default_rng(3)
    spectra = np.vstack([np.tile(rng.normal(size=40), (4, 1)), np.full((4, 40), -0.5)])
    spectra /= np.linalg.norm(spectra, axis=1, keepdims=True)
    levels = np.ones((8, guitar_riffs.SLICES))
    levels[4:] = 0.02
    assert len(set(guitar_riffs.group_bars(spectra, 0.25)[4:])) == 1
    labels = guitar_riffs.group_bars(spectra, 0.25, levels)
    assert len(set(labels[:4])) == 1 and len(set(labels)) == 5
