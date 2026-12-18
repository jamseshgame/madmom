"""Tests for the one-shot guitar column: onset-cnn, harmonic-cluster,
guitar-lanes, guitar-reduction and the `guitar-v1` / `auto` presets.

The CNN itself is monkeypatched (its weights live in the madmom/models
submodule); everything downstream of the activation runs for real."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from app.services.pipeline import engines  # noqa: F401  (registers engines)
from app.services.pipeline.engines import difficulty_guitar, lanes_guitar, onsets_madmom, pitches_harmonic
from app.services.pipeline.registry import Stage, get_engine
from app.services.pipeline.schemas.lanes import LaneEvent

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
    out = lanes_guitar.run_guitar_lanes(None, {'grid': _grid(), 'quantized': quant}, {}, _noop)
    assert all(RES <= ev['sustain'] <= 4 * RES - RES // 4 for ev in out['lanes'])
    short = lanes_guitar.run_guitar_lanes(None, {'grid': _grid(), 'quantized': _quantized([45, 50, 45, 50])}, {}, _noop)
    assert all(ev['sustain'] == 0 for ev in short['lanes'])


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
