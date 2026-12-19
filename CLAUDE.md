# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

madmom is a Python audio signal processing library focused on music information retrieval (MIR). It provides reference implementations for beat tracking, onset detection, chord recognition, key recognition, tempo estimation, and piano note transcription. The library combines Python with Cython extensions for performance-critical paths and ships pre-trained models as a git submodule.

## Build & Development Commands

```bash
# Install in development mode (requires Cython, NumPy headers, and system deps)
# System deps (Ubuntu): sudo apt install ffmpeg libfftw3-dev
git submodule update --init --remote   # fetch pre-trained models
pip install -e .                        # editable install, compiles Cython extensions

# Build Cython extensions in-place (without full install)
python setup.py build_ext --inplace

# Run full test suite with doctests and coverage
pytest --cov --doctest-ignore-import-errors madmom tests

# Run a single test file
pytest tests/test_features_beats.py

# Run a single test function
pytest tests/test_features_beats.py::TestBeatTrackingFunction -v

# Pre-commit hooks (black, isort, flake8, pyupgrade, autoflake, prospector, codespell)
pre-commit run --all-files
```

The repo-root `conftest.py` puts both the repo root and `web/backend/` on `sys.path` so tests can use `from web.backend.app...` or the runtime-style `from app.services import ...` interchangeably. Run web-app tests from the repo root, not from `web/backend/`.

## Code Style

- **Black** formatter: line length 120, target Python 3.9+, single quotes (`-S` flag)
- **isort**: profile=black, line_length=120, custom section ordering (see `.isort.cfg`)
- All files include `from __future__ import annotations` (enforced by isort pre-commit hook)
- **Flake8**: max-line-length 120, max-complexity 18, ignores E203/W503
- F401 (unused imports) ignored in `__init__.py`; F405 (wildcard imports) ignored in `tests/`

## Architecture

### Processor Pattern

The central abstraction is `Processor` (in `madmom/processors.py`). All feature extractors follow a dual-class pattern:

- **Data class** (e.g., `Spectrogram`, `Beats`): operates on signals, holds results as numpy arrays
- **Processor class** (e.g., `SpectrogramProcessor`, `BeatTrackingProcessor`): inherits from `Processor`, implements `process()`, handles CLI argument parsing

Processors are composable via `SequentialProcessor` (chaining) and `ParallelProcessor` (fan-out). The `IOProcessor` connects input and output processors for the CLI tools in `bin/`.

### Package Layout

- **`madmom/audio/`** — Low-level signal processing: `Signal`, `FramedSignal`, `STFT`, `Spectrogram`, filters, chroma, comb filters, HPSS
- **`madmom/features/`** — High-level MIR tasks (beats, onsets, chords, downbeats, key, notes, tempo). Each module typically defines activation functions and post-processing (DBN, HMM, CRF, peak picking)
- **`madmom/ml/`** — Machine learning: HMM (Cython), CRF, GMM, neural network layers and activations
- **`madmom/evaluation/`** — Evaluation metrics for each task (beat, onset, chord, key, note, tempo)
- **`madmom/io/`** — Audio file I/O (via ffmpeg) and MIDI handling
- **`madmom/models/`** — Pre-trained model files (git submodule, must be initialized)
- **`bin/`** — 27 CLI programs supporting `single`, `batch`, `online`, and `pickle` modes. 25 are upstream madmom tools; `JamseshChartGenerator` and `JamseshMenu` are Jamsesh additions that emit Clone Hero-style chart/menu assets.

### Cython Extensions

Four modules are compiled from Cython for performance:
- `madmom/audio/comb_filters.pyx` — comb filter implementations
- `madmom/features/beats_crf.pyx` — CRF-based beat detection
- `madmom/ml/hmm.pyx` — Hidden Markov Model inference
- `madmom/ml/nn/layers.py` — neural network layers (compiled via Cython `.pxd` header)

All extensions require NumPy headers at build time.

### Doctest Normalization

The package registers custom doctest flags (`NORMALIZE_ARRAYS`, `NORMALIZE_FFT`) in `madmom/__init__.py` to handle cross-platform and cross-NumPy-version differences in array formatting. Use these flags in doctests when output includes floating-point arrays or FFT results.

## Dependencies

- **Runtime**: numpy, scipy (>=1.13), mido (MIDI)
- **Build**: cython (>=0.25), numpy (>2 for build, >=1.13.4 for runtime)
- **Optional**: pyfftw (faster FFT), pyaudio (live audio input)
- **System**: ffmpeg (audio decoding), libfftw3-dev (FFTW bindings)

## Web Application (beatmap.jamsesh.co)

The `web/` directory contains a separate web application built on top of madmom for audio analysis, beatmap generation, stem separation, and track management.

### Web Architecture

- **Backend** (`web/backend/`): FastAPI app with pydantic-settings config. Routers under `app/routers/`: `auth`, `beatmap`, `elevenlabs`, `feedback`, `game_songs`, `gem_meshes`, `generation_presets`, `highways`, `jobs`, `lyrics`, `pipeline`, `sample_packs`, `scene_events`, `stems`, `tracks`, `tutorial`, `users`, `versions`, `vocals`, `youtube` (mounted in `app/main.py`). Note: `routers/pipeline_order.py` is *not* a router — it's a tiny per-stage upstream-dependency lookup imported by the pipeline runner. Services under `app/services/` cover: audio processing (shells out to madmom CLI tools in `bin/`), chart generation + analysis (`chart_generator`, `chart_analyser`), the staged chart pipeline V2 (`pipeline/` package — see below), stem separation (`stems.py` + `separators.py` — see below), YouTube ingest (yt-dlp, with per-user cookie handling in `youtube_cookies.py`), lyrics + vocals alignment (faster-whisper, torchcrepe, syllabipy), Karplus-Strong "real-notes" sample-pack synthesis (`sample_packs`), Chatterbox TTS for tutorial VO (`tts`), per-beatmap reviewer `feedback` (CRUD + tagged aggregation), an Anthropic-backed `preset_proposer` that turns aggregated feedback into new generation-preset proposals, and GitHub publishing. The `gem_meshes` and `highways` routers stream FBX/texture assets straight from a sibling Unity project checkout (`JamseshQuest`) for the editor's 3D runway preview — paths live in `config.py` (`jamseshquest_gems_dir`, `jamseshquest_highways_dir`) and default to a Windows path; override per environment. `app/main.py` sets `WindowsProactorEventLoopPolicy` so Demucs/ffmpeg subprocesses work under Windows.

- **Frontend** (`web/frontend/`): React 18 + TypeScript + Vite + Tailwind CSS. Pages: `CreatePage`, `TracksPage`, `GameSongsPage`, `UsersPage`, `LogsPage`, `DependenciesPage`, `ChangelogPage`, `GenerationPresetsPage` (manage saved presets + review proposer suggestions). SPA with react-router-dom. The app version is hardcoded in `web/frontend/src/version.ts` (`STUDIO_VERSION`), currently `1.12.1` — there is no separate changelog file, so release notes live inline in this document. The in-browser beatmap editor lives in `web/frontend/src/components/BeatmapEditor.tsx` (plus `VocalEditor.tsx` for vocal beatmaps) — this is where the bulk of recent 1.x work has landed (tempo map, click track, hold-note authoring, waveform-on-highway overlay, stem vs. full-mix playback, three.js 3D runway preview, scoring HUD + live-play mode, custom scene events, per-beatmap real-notes sample packs, shift-click range select + alt-drag marquee selection, and a cross-track sequence library — `SequencesPanel.tsx` + pure helpers in `src/chart/selection.ts`/`sequences.ts`, backed by the `sequences` router persisting to `<upload_dir>/sequences.json`, with ×½/×1/×2 paste scaling and automatic tick-resolution rescale). Difficulty-section parse/serialize lives in `src/chart/chartio.ts`; slide grouping persists in editor-owned `[SlideMeta_<section>]` chart blocks (the game and Clone Hero ignore unknown sections) because the in-section `E slide` format carries no group identity — re-deriving slides from it heuristically is lossy and used to corrupt slides on every difficulty switch. Three.js (`three`, `@types/three`) drives the 3D view; `fflate` handles client-side zip work. Tutorial scene scripting, shared scene-event types, and the real-notes format are documented in `web/docs/SCENE_EVENTS.md`, `web/docs/TUTORIAL_SPEC.md`, and `web/docs/REALNOTES_SPEC.md`.
- **Deployment**: DigitalOcean droplet with nginx + systemd. `web/deploy.sh` provisions a *fresh* Ubuntu instance (clones upstream CPJKU — not for redeploys). `web/redeploy.sh` updates the *running* box in place: run it on the droplet (`ssh beatmap 'bash /opt/madmom/web/redeploy.sh'`) and it pulls, rebuilds only what changed (pip/npm/Cython), restarts the `beatmap-backend` service when backend code or deps moved, and health-checks. It aborts if a dep install would reinstall/downgrade torch/torchaudio (the torchcodec-breaking trap; `--allow-torch` overrides). nginx config in `web/nginx/`, systemd unit in `web/systemd/`. The droplet is the SSH host `beatmap` (root); frontend is the static Vite build served from `web/frontend/dist`.

### Chart Pipeline V2

`app/services/pipeline/` (shipped in web release 1.8.0) is a staged, resumable chart-generation pipeline. Stages are an enum (`registry.Stage`): `grid` → `onsets` → `pitches` → `quantized` → `lanes_expert` → `lanes_filtered` → `{lanes_hard, lanes_medium, lanes_easy}`. Per-stage upstream dependencies live in `routers/pipeline_order.py`; editing one stage marks downstream stages stale (`state.mark_downstream_stale`).

Each stage has multiple interchangeable **engines** under `pipeline/engines/`:
- Early stages have one file per engine (`grid_librosa`/`grid_allinone`/`grid_manual`, `onsets_aubio`/`onsets_basic_pitch`/`onsets_librosa`, `pitches_crepe`/`pitches_yin`/`pitches_basic_pitch`/`pitches_centroid`/`pitches_passthrough`). `pitches_centroid` is a drum-friendly spectral-centroid engine that maps kick/snare/cymbal to fake MIDI pitches so the lane engine's percentile binning spreads them across frets.
- Later stages are grouped by file: `quantized_engines.py` (snap onsets to grid), `lanes_engines.py` (`lanes_expert`/`lanes_filtered`), `playability_engines.py` and `difficulty_engines.py` (`lanes_hard`/`medium`/`easy`).

Engine modules side-effect-register themselves into `registry._REGISTRY` at import time via `register_engine`; the router and UI read the catalog through `engines_catalog()`. `engines/__init__.py` wraps optional engines (`grid_allinone`, `*_basic_pitch`, `onsets_aubio`, `pitches_crepe`) in `try/except ImportError` so they silently drop out of the catalog when their extras aren't installed — the catalog adapts to the install. Stage I/O is validated against pydantic schemas in `pipeline/schemas/`. The `pipeline` router mounts a uniform per-stage GET/POST/DELETE sub-resource (active file + versioned snapshots) from the `_make_stage_subrouter` factory, plus meta endpoints (engine catalog, pipeline state, `run-from`, `build-chart`). The final `build-chart` step serializes to a Clone Hero `notes.chart`.

The V2 pipeline has three frontend entry points: the editor's **Generate** tab (`frontend/src/components/pipeline/GenerateTab.tsx` + `StageCard.tsx`) for per-stage tweaking, and — since v1.9.0 — one-shot V2 modals on (a) the Tracks page's GENERATION section and (b) per-stem cog buttons on the Create page (`StemGenerationModal.tsx`). Both modals drive the whole pipeline end-to-end via the `/generate-beatmap-v2` endpoint on `tracks.py`; drums now route through V2 alongside the other stems. The modal uses saved **generation presets** (v1.10.0): built-in presets are baked into the `generation_presets` router; user-saved presets persist to `<upload_dir>/generation_presets.json`. A preset is a `{engine, params}` bundle for the five modal-surfaced stages (`onsets`, `pitches`, `quantized`, `lanes_expert`, `lanes_filtered`). Presets may carry an optional `stems` list to restrict which stem rows surface them (e.g. the built-in `drums-v1` preset uses `pitches_centroid` + a raised chord threshold and only shows on drums); the `GET /api/generation-presets?stem=<name>` query applies that filter.

### Pipeline V3 engines (beat-anchored grid, drum column, contour lanes)

Shipped as additional engines + presets (`v12`, `v13`, `v14`, `drums-v2`) so they can be A/B'd against `v1`–`v11` / `drums-v1` on the same stem; nothing in the earlier engines changed.

- **Grid.** `pipeline/beat_grid.py::beats_to_grid` turns beat *times* into a piecewise tempo map where every beat sits on a tick multiple of `resolution` (one `B` marker per run of near-constant tempo, lead-in segment so tick 0 stays at t=0, downbeats on the grid by construction, `TS` re-anchored at the first downbeat). The earlier grid engines kept only a BPM number anchored at t=0, so downbeats never hit the grid and `metric_weight` was close to random — the root cause of near-empty Easy/Medium charts and drift. Engines: `madmom-downbeat` (this repo's RNN+DBN downbeat tracker — bar positions, needs the models submodule), `librosa-anchored`, `all-in-one-anchored`. Presets may now carry optional `grid` and `difficulty` keys; `generate-beatmap-v2` accepts `grid_engine/grid_params` and `difficulty_engine/difficulty_params` and activates (or computes once) the grid version for that engine before the stem stages run. The grid is track-level, so switching it marks other stems stale — that is expected during an A/B. Because the tick-0 marker of these charts is the *lead-in* segment (an arbitrary tempo covering the audio before the first detected beat), nothing in the editor may treat it as "the song's BPM": the Audio-sync tempo fine-tune and Tap sync's Apply tempo work on the chart's average tempo (`src/chart/tempoScale.ts`: beats ÷ seconds over the charted span, all markers scaled by `target / average`). Scaling by `target / tick-0 marker` turned a correctly tapped 152 BPM into a 146 BPM song — drums progressively late in the game, fine at the start.
- **Drums.** `pipeline/drum_detect.py` (numpy/scipy only) detects kick / snare / hihat / tom / cymbal by band-split onset detection with class refinement (snap-to-body ratio, decay, Otsu split, bleed suppression). `engines/drums_engines.py` carries classes through the existing slots as General MIDI percussion numbers (`drum-bandsplit` → `drum-class` → `drum-gm` → `drum-class-removal`). `serialize_chart(drums=True)` emits Pro Drums notation: fixed pads + 66/68 cymbal modifiers (without them the game reads lanes 2/4 as toms — the editor self-migrates, the game does not), kick + max two pads per tick, no sustains. Known limits, measured on two Harmonix references with `compare_chart.py`: onset F1 0.85–0.90 and kick ~100 %, but pad classification is poor and *inconsistent between songs* (Elton John: snare→tom, hats lost under snares; The Killers: snare→hat/cymbal, hats→cymbal) because the band-ratio thresholds measure the onset-frame *mixture* and most real hits coincide — a classifier over those features can't separate pads even within a song. The fix is a model that decomposes mixtures: `onsets_adtof.py` (`drum-adtof` engine, `drums-v3` preset) runs the pretrained ADTOF CRNN (trained on rhythm-game charts; `adtof-pytorch` from `requirements-extras.txt`) and emits the same `drum_classes` payload, so the rest of the column is shared. Keep `drums-v2` as the no-model fallback. Measured on the same two references, drums-v3 lifts Expert snare F1 0.63→0.94 / 0.34→0.88, hi-hat 0.66→0.83 / 0.29→0.65 and exact pad-set 36→76 % / 19→50 %, with onset precision 1.00. `drum-class` then pitches each tom hit (`tom_fundamentals` / `split_floor_toms`) so floor toms become GM 41 → editor lane 5 → green pad, as charts put them; `drum-class-removal` defaults are derived from Harmonix's measured survival rates (Hard drops 16ths, Medium keeps beat-position notes of every class, Easy keeps snare/hat/crash on beats and kicks only on downbeats). `drums-v3 — ADTOF sensitive` lowers the model's peak thresholds for recall. Five references (Elton John, The Killers, Paramore, Uptown Funk, The Wolf) with drums-v3: grid p50 3–8 ms, onset F1 0.85–0.96, kick 0.96–1.00, snare 0.78–0.95. Two cross-song corrections came out of that set: (1) the tracked beat grid runs ~26–30 ms *early* relative to the drum transients on every song (Harmonix notes sit within ±5 ms of them), so the beat-anchored grid engines now calibrate — `grid_support.calibrate_beats` measures the median beat→transient offset on the drum stem beside the mix (≈2 ms accurate; the mix itself ≈±10 ms) and shifts the whole beat list (`snap_to_transients`, `beat_offset_ms`); (2) Harmonix keeps each difficulty near a notes-per-second budget (Medium 2.4–3.2 /s, Easy 2.0–2.7 /s) on top of the metric rules, so `drum-class-removal` relaxes hats then kicks one subdivision at a time until `medium_min_density` / `easy_min_density` is met. Known model limits: ride is heard as hi-hat (blue pad F1 stays ≤ 0.5), and tambourine/shaker is heard as hi-hat (The Wolf).
- **Pitched.** `lanes_contour.py::contour-dp` replaces percentile binning with a Viterbi pass over lanes (contour/direction/same-pitch/register-window/hand-movement/open-note costs), real chords from polyphony, sustains from `duration_s`. `phrase_consistency.py` copies the lane pattern of a phrase's first occurrence onto every exact repeat (tokens = pitch interval + IOI class) and records edits. `difficulty_importance.py::importance-score` reduces each difficulty to a notes-per-second target per window of bars by note importance. `basic-pitch` pitches now emit `duration_s`/`velocity`; the quantizer forwards `all_pitches_midi`/`duration_s`/`velocity`/`dominant_confidence`.
- **Guitar (and the default for every pitched stem).** The `guitar-v1` preset is the one-shot column: `madmom-downbeat` grid → `onsets_madmom.py::onset-cnn` → `pitches_harmonic.py::harmonic-cluster` → `nearest-grid` (16ths) → `lanes_guitar.py::guitar-lanes` → `identity` → `difficulty_guitar.py::guitar-reduction`. What each one fixes, measured on three Harmonix guitar charts (You Make Loving Fun, Uptown Funk, Somebody Told Me): (1) *onsets* — librosa's spectral-flux detector found 8 % of the notes on a wall of distorted strumming; `onset-cnn` runs this repo's `CNNOnsetProcessor` and thresholds each peak by the metric position of its grid slot (beats/8ths low, 16ths high — charts rarely put a note on a 16th), as a fraction of the stem's median peak height (floored at 0.3) because the detector is confident on a clean funk guitar and hesitant on distortion or a separated stem; `rms_gate` first drops transients 18 dB under the loud level of the surrounding ±8 s (bleed, fret noise). (2) *pitch* — a monophonic tracker on a strummed chord hops between chord tones, which read as random lane changes; `harmonic-cluster` averages a CQT over each note, clusters the spectra (cosine, average linkage) and gives every note of a cluster the same root pitch, so "same chord" is literally the same value downstream; muted strums (ring-out < 70 ms) inherit the previous note's pitch. (3) *lanes* — `guitar-lanes` ranks the passage's main pitches onto lanes (bottom-anchored when there are ≤ 5), then a Viterbi pass holds the lane while the pitch holds, moves in the direction the pitch moves and penalises jumps > 2 lanes. Chords are *accents*, not polyphony: in the reference charts every 4th note of a phrase is an adjacent two-fret chord on the held lane (`01 0 0 0 01 …`), 14–25 % of notes, never two in a row — `accent_chords` reproduces that, on the phase with the most metric weight. (4) *difficulty* — `guitar-reduction` keeps the most important notes (metric weight, velocity, sustain, phrase start) at a minimum spacing per level (Hard 8ths, Medium beats, Easy half notes, each with a seconds floor), folds lanes to 5 / 4 / 3 with the monotone map that collapses the fewest lane changes, and re-lays the accent chords per level. Result (Expert onset F1 ±50 ms / contour agreement; v1 in brackets): original multitrack stems 0.83 / 0.95 / 0.94 and 0.59 / 0.72 / 0.90 (0.62 / 0.83 / 0.15 and 0.42 / 0.63 / 0.59); `htdemucs_6s` stems separated from the mix 0.72 / 0.81 / 0.85 (0.52 / 0.73 / 0.25). No lane jump > 2, chord share 0.21–0.24 (reference 0.14–0.25). Known limits: a separated stem with another instrument bleeding at playing level over-detects (You Make Loving Fun: precision 0.59); exact-lane agreement stays 0.17–0.30 because the charter's choice of *which* lane a riff sits on is not in the audio. (5) *density, holds, slides* (`guitar_phrasing.py`, shared by `guitar-lanes` and `guitar-reduction`; calibrated on the 81 charts in `JamseshSongContent/SongInbox`, where the Harmonix imports run Expert 3.8 / Hard 2.9 / Medium 1.7 / Easy 1.0 notes/s ; holds and slides across the whole library, quartile / median / quartile on Hard: holds (≥ ½ beat) 1 / 3 / 7 % of notes, slide rows 5 / 11 / 19 %, notes that are a hold or part of a slide 9 / 20 / 33 %, median hold 1.5 beats; the Jamsesh-charted ones sit lower still (holds 0 / 0 / 3 %, slides 0 / 3 / 4 %). 1.20.0 shipped `hold_share` 0.30 / `slide_share` 0.16, tuned on two outliers (Long Gone 39 % holds, Caught Up In You 22 %): 54 % of a Hard chart was a hold or in a slide, above the library's upper quartile, and read as far too many) — a level is capped by the hand, not by the recording: `select_notes` admits notes best first (metric weight, velocity, **+4 for a note that changes pitch**, hold, phrase start) under a sustained cap (any 30 s), a burst cap (any 10 s) and an absolute count: Expert 4.0 / 5.5 notes/s, Hard 2.8 / 3.8, Medium 1.8 / 2.4, Easy 1.0 / 1.3, 900 notes at every level (`max_nps`, `max_peak_nps`, `max_notes`; 0 = off; when the count binds the rate caps are scaled down so the song is thinned evenly, never truncated). Expert is thinned *before* lanes and chords are laid, so those are computed on the notes that survive. `harmonic-cluster` measures a ring-out only up to the next onset, so each lane event carries `ring` (its own ring-out, ticks) and `sound` (`sounding_ticks`: the ring carried on through following notes for as long as each rings ≥ 80 % of the way into the next, capped at 8 beats). `apply_holds`: a note with ≥ 1 beat of room can be held to ¼ beat before the next note (≥ ¾ beat long). `hold_share` (0.10) is a hard cap on the share of a level that is held (rounded up, so a short level still gets one): candidates are notes that ring through their room on their own or whose room is filled by playing that the level dropped, and the longest, most ringing ones are held first. On almost every stem there are more candidates than the cap admits, so the cap *is* the amount — raise or lower it to taste. `mark_slides` joins single notes 1–2 lanes and ½–2 beats apart (up to 4 beats on Easy), most legato first, up to `slide_share` (0.10) of the notes (also reached on almost every stem), chains of at most 3; a slide start/middle carries no hold. Both are recomputed per difficulty because dropping notes opens room. `serialize.py` writes slides exactly as the editor does (`chart/chartio.ts::emitNoteSectionLines`): start → `E slide <fret>` only, middle → `N <fret> 0` + `E slide <fret>`, end → a plain note, plus the `[SlideMeta_<Section>]` sidecar (`<tick> = SL <fret> <id>`) the editor needs to regroup chains exactly; the game's `GuitarChartParser` creates the implicit start note and ignores the sidecar. A chain that a later filter breaks (re-laned onto one lane, turned into a chord) is written as plain notes (`serialize.py::_valid_slides`), and `evaluate.py::parse_chart` counts an N-less slide start as a note. Measured on seven stems: Expert 603–814 notes, Hard 408–666 (2.5–2.7 notes/s where the cap binds), holds 10 % and slide rows 10 % on almost every level (≈ 25 % of notes a hold or part of a slide; a staccato funk part holds 1–2 % on Expert/Hard); Expert onset F1 against the Harmonix references is 0.71–0.92 (0.72–0.95 before the caps): the denser references lose most (Somebody Told Me 0.94 → 0.83) because notes they have are now dropped on purpose. (6) *two guitars in one stem* — preset **`guitar-lead-v1`** = `guitar-v1` with `harmonic-cluster {voice: 'top'}`. A stem with a rhythm guitar and a riff over it gives `root_pitch` nothing but chord roots (the riff's notes are tones of the chord under them, so a whole bar lands in one cluster): on the Studio track “Better Off” the first 30 s of `guitar-v1` are E2 ×30 then G2 ×28, one lane. `follow_top_voice` asks each onset what was *newly struck* at or above `top_min_midi` (60): `attack_spectra` (90 ms after the onset minus 80 ms before, floored at 0) → harmonic salience → a bin is discounted ×0.2 when the bin an octave, a twelfth or two octaves below is stronger (an overtone, not a note). An onset whose new upper note is ≥ `top_share` (0.5) of its strongest new note belongs to the higher line; those are clustered on their upper spectrum and take the cluster's strongest pitch. A strum with no upper note keeps the line's last pitch and has its velocity scaled by `rhythm_duck` (0.5), so the density cap drops it before a riff note. On “Better Off” (confirmed by ear against the stem, first 30 s): 19 distinct pitches instead of 6, lanes spread over all five (10/29/30/21/8 % vs 39/40/15/3/0 %). **Opt-in only, never what `auto` resolves to:** forced onto the reference songs it follows overtones and direction agreement with the hand-made charts collapses (Somebody Told Me 0.86 → 0.25, Uptown Funk 0.71 → 0.27), and none of the statistics tried (share of onsets with an upper note, root register, root-to-top interval) separates “Better Off” from them, so there is no auto-detection. Known limits: a riff note exactly one or two octaves above a louder chord root can be taken for its overtone; a stem with *only* a strummed rhythm guitar has no line to follow under either preset. `GET /api/generation-presets?stem=X` leads with a synthetic `auto` preset that resolves per stem (`recommended_preset_name`: drums → `drums-v3 — ADTOF model` when `adtof_pytorch` is importable, else `drums-v2`; everything else → `guitar-v1`); the Generate modal defaults to `auto` (`generationStorage.ts` migrates an untouched stored `['v1']` once) and `queueBuilder.ts` records the resolved name on the beatmap.
- **Measuring.** `web/backend/scripts/compare_chart.py REFERENCE AUTO…` is the one-command drum comparison: REFERENCE may be a Clone Hero `.sng`, zip, folder, `.chart` or Rock Band `notes.mid` (`pipeline/reference_charts.py` unpacks/converts; a 4-lane MIDI without tom markers is compared at pad level); AUTO is a Jamsesh beatmap zip/folder. When both sides have audio, `pipeline/align.py` finds speed + lag by spectral-flux cross-correlation (reference drum stems preferred) and verifies it per window, so charts from different masters are scored on one clock — a YouTube rip vs a game master typically differs by a few seconds and ~0.2 % speed, which is 600 ms over a song. `evaluate.compare_drums` reports onset P/R/F1, per-pad F1, a pad confusion matrix and tempo-grid agreement per difficulty. Lower level, `pipeline/evaluate.py` + `scripts/eval_chart.py REF.chart CAND.chart…` score a generated chart against a reference (onset F1 at ±50 ms, per-lane F1 for drums, contour agreement / exact-lane accuracy for guitar, bar self-consistency, density, chord/sustain rates). `GET /api/feedback/scoreboard?stem=` rolls reviewer feedback up per preset. Use both before retiring any preset.
- Synthetic test fixtures: `tests/synth_drums.py` renders a kit from a hit list; `tests/test_pipeline_drums_e2e.py` runs the whole drum column through `run_stage`.

Reviewers attach per-beatmap `feedback` (a rating + tags from `FEEDBACK_TAGS` + free text) via the `feedback` router; the admin-only `/api/feedback/.../aggregate` endpoint rolls this up per stem. The `preset_proposer` service feeds that aggregate, the current preset library, and the engine catalog to Claude (with prompt caching on the large prefix) and returns schema-validated new-preset proposals, surfaced for review on `GenerationPresetsPage`. This needs an Anthropic API key in the backend config.

### Stem separation engines

`app/services/stems.py` owns the Demucs backend plus the shared post-processing helpers (`collect_demucs_outputs`, `finalize_game_ready`, `_convert_to_ogg`, `_write_peaks_file`, `write_song_ini`). `app/services/separators.py` is the multi-engine layer on top and imports from it — keep that dependency one-directional.

Three engines, dispatched by `separate_with_engine(engine=..., params=...)`:

- **`hybrid`** (default) — a Roformer pass extracts vocals, then Demucs splits the *Roformer instrumental* (not the original mix) into the remaining instruments, so no instrument stem carries vocal bleed. Demucs's own vocals stem is discarded. Two full inference passes.
- **`audio-separator`** — [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator), wrapping MDXC (BS-Roformer / Mel-Band Roformer), MDX-Net, VR Arch and its own Demucs bridge. Driven as a subprocess via `sys.executable -c` (the CLI module has no `__main__` guard in every release and the console script isn't reliably on PATH under systemd). `--custom_output_names` forces deterministic output filenames; `_collect_separator_outputs` falls back to parsing the default `<track>_(Stem)_<model>.<ext>` convention. Most of its best models are two-stem.
- **`demucs`** — the original path. Still the only engine yielding six instrument stems in one pass.

Each engine declares a `list[Param]` schema (label, type, range, default, help, group, `advanced`, `applies_to`) exposed at `GET /api/stems/engines`. `SeparationSettings.tsx` renders that payload generically, so **adding a knob to `ENGINES` surfaces it in the UI with no frontend change**. Defaults are max-quality; `QUALITY_PRESETS` in the frontend layers Balanced/Fast on top.

The audio-separator model catalog is read at runtime via `Separator.list_supported_model_files()` and normalized by `_normalize_catalog`, which tolerates the several JSON shapes that package has shipped. audio-separator is optional: when it's absent, `audio_separator_catalog()` reports `available: False` with the pip command and the two new engines grey out — Demucs keeps working. It installs `--no-deps` from `requirements-extras.txt` because its metadata hard-requires `diffq`/`diffq-fixed` (broken sdist) and caps `beartype<0.19` (which cannot parse Roformer's type hints on Python 3.13+); both only affect its bundled Demucs bridge, which is unused. Its real dependencies live in `requirements.txt`.

**torch + torchaudio are pinned to the 2.12/2.11 line in `constraints.txt`** (`torch==2.12.*`, not an exact patch — the dev box runs 2.12.0, the droplet 2.12.1, both fine; an exact pin forces a torchcodec-breaking downgrade on the droplet). A minor bump is what actually breaks `torchcodec` (the path `torchaudio.save()` takes), so `.*` blocks that while allowing the patch. **torchvision is NOT in the main requirements or constraints** — it hard-pins a torch patch, so `onnx2torch`/`torchvision` (needed only by audio-separator's MDX-Net models) live in `requirements-extras.txt` installed `--no-deps`, dropping the wheels in against whatever torch is present. Roformer/MDXC and VR Arch — the default hybrid engine and every top vocal model — need none of it, so MDX-Net is an optional bonus that never risks the torch install.

**FFmpeg shared libraries.** torchcodec dlopen's `libavcodec`/`libavformat`, so `torchaudio.save()` (and therefore every Demucs stem write) fails with `Could not load libtorchcodec` unless they are loadable. Two distinct traps, both seen on Windows:

1. A **static** ffmpeg build (e.g. winget's `Gyan.FFmpeg`) ships only `ffmpeg.exe` — no DLLs. It passes an "is ffmpeg on PATH" check but torchcodec still can't load. Install a shared build (`Gyan.FFmpeg.Shared`, `brew install ffmpeg`, or apt's `ffmpeg`). `install.py` detects this and prints the per-OS fix.
2. Even with a shared build, the Windows DLL search only reliably reaches entries near the **front** of PATH — an install sitting at the end of a long PATH still fails. `stems.ffmpeg_lib_dir()` locates the directory by scanning PATH for `avcodec*.dll` / `libavcodec.so*`, and `stems.separator_child_env()` hoists it to the front of the environment handed to every separator subprocess. Both `_stream_demucs` and `_stream_audio_separator` use it, so the app no longer depends on PATH ordering.

### Draft tracks (resumable imports)

A `Track` (`app/services/tracks.py`) has a `status` field: `draft` (master audio staged, separation not yet run) or `ready` (stems exist — the normal state). Missing = `ready`, so pre-existing `track.json` files need no migration. `create_draft_track` persists the untouched master under `<track>/source/` (separate from `stems/` so publish/zip helpers never pick it up) and lists the track immediately; `promote_draft` flips it to `ready` in place once stems exist, keeping the same id so links stay valid. The master is kept after separation, so a track can be re-split with a different engine without re-uploading.

The Create page (`CreateSection.tsx`) POSTs staged audio to `POST /api/tracks/draft` the moment it's staged (YouTube pull or dropped file), *before* the settings screen — previously a multi-minute YouTube download lived only as a browser `File` and was lost if the tab was abandoned. Drafts show in the Studio Library with an "In progress" badge and a Resume button that deep-links to `/?draft=<id>`; the Create page hydrates from the draft and, on Generate, calls `POST /api/tracks/{id}/separate` (stored master → `separate_with_engine` → promote) rather than the upload-based `/api/stems/separate`. `GET /api/tracks/{id}/source` streams the stored master back.

### Multi-beatmap chart publishing

A single stem can carry multiple beatmaps (one primary + numbered alternates) and `chart_generator.merge_beatmap_charts` collapses them into one `notes.chart` at publish time. The first beatmap per stem gets unnumbered section names (`[ExpertDrums]`, `[HardSingle]`, …) and remains the CH-playable default; subsequent beatmaps for the same stem get numeric suffixes (`[ExpertDrums2]`, `[ExpertDrums3]`, …). All four difficulties of one beatmap share the same N, so a missing difficulty just omits its section without burning the slot. A trailing `[Beatmaps]` metadata block enumerates every emitted section with its source preset, active/alt tag, and beatmap_id — Clone Hero ignores unknown sections, but the editor reads it back to know which alternates to expose.

### Web Development Commands

```bash
# One-shot local-dev install (cross-platform):
python install.py
# Verifies prereqs (python>=3.9, node>=18, npm, ffmpeg, git; warns if deno
# is missing — yt-dlp needs Deno to solve YouTube's signature challenges,
# without it downloads fail with "Requested format is not available"),
# inits the
# madmom/models git submodule, creates web/backend/venv, pip-installs
# Cython + madmom (editable) + requirements.txt, builds the Cython
# extensions in-place, runs npm install, and scaffolds web/.env from
# .env.example. Idempotent — safe to re-run.

# Backend dev server — from web/backend/:
venv/Scripts/python.exe run.py     # Windows
./venv/bin/python run.py           # macOS/Linux
# → http://localhost:8000  (Swagger at /docs)

# Frontend dev server — from web/frontend/:
npm run dev    # Vite dev server on :5173
npm run build  # production build (tsc + vite build)
```

The backend install is heavy: `torch`, `torchcodec`, `demucs`, `chatterbox-tts`, `faster-whisper`, `torchcrepe`. Several models (Chatterbox ~3 GB, Whisper "medium" ~1.5 GB, CREPE "full" ~30 MB) lazy-download on the first call to their respective endpoints — first-request latency is dominated by the download, not inference.

### Web Environment Variables

The backend reads from `web/.env` (path overridable via `BEATMAP_ENV`). See `web/.env.example` and `web/backend/app/config.py` for the full list. Notable variables:

- **Server**: `HOST`, `PORT`, `ALLOWED_ORIGINS`
- **File handling**: `UPLOAD_DIR`, `MAX_UPLOAD_MB`, `JOB_TTL_MINUTES`
- **Auth**: `STUDIO_USERNAME`, `STUDIO_PASSWORD` (seed admin)
- **GitHub publishing**: `GITHUB_TOKEN`, `GITHUB_OWNER`, `GITHUB_REPO`, `GITHUB_BRANCH`, `GITHUB_INBOX_PREFIX`
- **External services**: `ELEVENLABS_API_KEY`, `DO_API_TOKEN`, `ANTHROPIC_API_KEY` (+ `ANTHROPIC_MODEL`, `ANTHROPIC_MAX_TOKENS`) for the preset proposer
- **Stem separation**: `AUDIO_SEPARATOR_MODEL_DIR` (checkpoint cache for the Roformer / MDX-Net / VR engines; blank = `<upload_dir>/audio-separator-models`. Never point it at `/tmp`)
- **Library / Unity coupling**: `MADMOM_ROOT` (parent of `web/`, used to locate the `bin/` CLI tools), `JAMSESHQUEST_GEMS_DIR` and `JAMSESHQUEST_HIGHWAYS_DIR` (paths to the local Unity project the editor pulls 3D meshes/textures from — default to a Windows path)

## Licensing

Dual license: BSD for source code, CC BY-NC-SA 4.0 for model/data files. Commercial use of models requires contacting the original authors.

## CI

GitHub Actions (`.github/workflows/ci.yml`) runs pytest on Python 3.9–3.12 (Ubuntu). Tests require the models submodule to be initialized.
