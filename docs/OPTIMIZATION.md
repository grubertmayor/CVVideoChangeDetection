# Parameter optimization harness (Phase 0)

Tools live in `tools/opt/`, data in `datasets/` (git-ignored, except
`datasets/MANIFEST.json`). Phase 0 builds the harness, the datasets and a
baseline with the current defaults. No default changes in this phase.

Run everything with `bgslibrary\.pixi\envs\default\python.exe`.

```
python -m tools.opt.fetch_cdnet                 # A1: download + verify CDnet 2014 (4.3 GB)
python -m tools.opt.build_datasets              # A1, A4-A7: clips, sprites, composites, manifest
python -m tools.opt.spaces                      # B4: write tools/opt/spaces/*.json
python -m tools.opt.cost_table --out datasets/baseline/cost_table.json   # B4: p95 at key ends
python -m tools.opt.baseline --out datasets/baseline        # C (resumable)
python -m tools.opt.baseline --out datasets/baseline --reprobe   # C: redo timing only
python -m tools.opt.report --baseline datasets/baseline     # C: plain-text tables
python -m tools.opt.search --algorithm subsense --tracker simple --preset day \
    --split tune --outer 50 --inner 300 --workers 4 --out datasets/search/subsense_simple_day   # B5
```

## Data

CDnet 2014 categories dynamicBackground, baseline, shadow, badWeather and
nightVideos (26 videos). Citation requested by the authors:

> Y. Wang, P.-M. Jodoin, F. Porikli, J. Konrad, Y. Benezeth, P. Ishwar,
> "CDnet 2014: An Expanded Change Detection Benchmark Dataset",
> CVPR Workshops 2014, pp. 387-394. www.changedetection.net

### Frame rate

CDnet does not publish per-video frame rates. All videos are assumed to be
30 FPS and decimated with a constant step of 2 to 15 FPS
(`fps_assumed: true`, [ПРИПУЩЕННЯ]). Vehicle motion in GT is used only to
find outliers (`tools/opt/fps_plan.py`):

- speed estimate from lateral vehicles of known length, calibrated so that
  the median video is 30 FPS (the typical vehicle speed is unknown);
- share of consecutive frames with identical GT foreground (duplicated
  frames of an upsampled low-rate camera).

A video below 20 FPS or with more than 50 % duplicated frames keeps its
native rate (step 1). Outliers: `nightVideos/busyBoulvard` (estimate 9.3,
fps 9), `nightVideos/tramStation` (11.2, fps 11), `nightVideos/bridgeEntry`
(62 % duplicated frames, timing kept at 30). The native-rate (30 FPS)
versions of the other videos form the 25/30 FPS robustness subset
(`robustness: true`).

### Resolution and encoding

Frames are resized with the app's rule (longest side 320, INTER_AREA,
rounded to even sizes) and encoded as H.264 (libx264, zerolatency, no
B-frames, GOP 2 s) at 0.15 bit per pixel per frame [ПРИПУЩЕННЯ]. GT masks
are resized with INTER_NEAREST and analysed at 320 px.

### Labels

`datasets/clips/labels.json` rows stay compatible with `tools.eval_events`
(`clip`, `first_object_frame`, `motion_start_frame`, `fps`, `negative`,
`kind`, `corrupted_frames`) and add `events`, `split`, `night`, `source`,
`eval_first`/`eval_last` (CDnet temporal ROI), `gt` and `roi`. Each
CDnet-based clip has `<clip>.gt.json` with per-frame boxes of every GT
object (`objects`) and unknown-motion zones (`dontcare`).

GT events (`tools/opt/gt_events.py`): connected components of GT 255 in the
ROI, linked over time. An instance is a new moving object when it is not
present at the start of the temporal ROI, not split off another instance,
lives >= 0.5 s, is >= 8 px tall, and its centre moves >= 0.5 of its height
or its area changes monotonically by >= 1.5x (all [ПРИПУЩЕННЯ]). GT 170
(unknown motion) is a don't-care zone (the official CDnet convention).

### Synthetic objects (A4, A5)

- Sprites: people and vehicles cut from CDnet GT (RGBA, alpha = GT 255)
  of the day videos; each split composes only with its own sprites, so no
  two splits share a synthetic object (HOLDOUT sprites serve only HOLDOUT).
- Birds: procedural, wing flapping with a period of 4-8 frames at 15 FPS.
- Sizes and speeds as specified (person 12-120 px, car 25-180 px, truck
  50-250 px, passing bird 6-30 px at 8-20 m/s, approaching bird ~5 -> 50+ px
  within ~1 s), converted with the object's own px/m (person 1.7 m, car
  4.5 m, truck 9 m, bird 0.3-0.6 m). People walk (0.5-1.5 m/s) 70 % of the
  time [ПРИПУЩЕННЯ].
- Motion blur along the motion: day 0.2, night 0.5 of the px moved per
  frame [ПРИПУЩЕННЯ].
- Scenarios: single (20 % approaching/receding with perspective scaling),
  two side by side, crossing, pause mid-way (1-3 s), two objects 0.5-3 s
  apart. Groups follow each other with 3-6 s gaps.
- Labels come from the pixels actually drawn (alpha > 1/2, >= 4 px).
- Tiers: required (person, car, truck), desired_high (approaching bird),
  desired (passing bird).
- Minimum required size (decision after stage 3, `tools/opt/size_spec.py`):
  the pipeline keeps blobs of >= 80 processing pixels (320 px frame), so a
  required person counts from 16 px height and a vehicle from 14 px longest
  side. Measured: sprite median area 80 px at person height ~20 px and
  vehicle length ~14 px; drawn labels: person 14-16 px -> 74 px, 16-18 px ->
  108 px; vehicle 14-16 px -> 96 px. Smaller objects are don't care (neither
  misses nor false alarms): an object never reaching the size is a
  `dontcare_small` event (0 in every split of the current dataset); on frames
  where it is smaller its pixels are not scored and its detection window
  starts on the first frame it reaches the size. Required objects starting
  below the size: day TUNE 10/36 (<= 0.53 s below), day VALIDATION 7/16
  (<= 0.13 s), night TUNE 72/132 (21 of them >= 1.0 s, up to 1.93 s), night
  VALIDATION 29/66 (<= 0.2 s). The approaching bird stays desired; its time to
  alert is reported, not only hit/miss.

### Night

Night is a separate preset (DAY and NIGHT are optimized separately).

- Real night: CDnet nightVideos (colour street scenes with headlights).
- Synthetic IR night: the same objects composed on dynamicBackground,
  badWeather and nightVideos backgrounds, then grayscale, darker, lower
  contrast, illuminator falloff (bright centre, dark edges) and sensor
  noise; birds are bright under IR.
- Night negatives: IR backgrounds with insects near the lens, moving
  headlight pools and glare, or rain/snow lit by the illuminator.
- Bird detection at night is reported separately and is not a requirement.

### Splits (A7)

| split | videos |
|---|---|
| TUNE | dynamicBackground overpass, boats, fountain01; baseline highway, office; shadow backdoor, bungalows, cubicle; badWeather blizzard, snowFall; nightVideos busyBoulvard, fluidHighway, streetCornerAtNight |
| VALIDATION | dynamicBackground canoe, fountain02; baseline PETS2006; shadow peopleInShade, copyMachine; badWeather skating, wetSnow; nightVideos winterStreet |
| HOLDOUT | dynamicBackground fall; baseline pedestrians; shadow busStation; nightVideos tramStation, bridgeEntry |

TUNE and VALIDATION never share a background video, a sprite or a seed
(base seeds 100000 / 200000 / 300000). HOLDOUT is never used for tuning.
Night split: tramStation is the only night video with people, so it stays
in HOLDOUT as the untouched real check of night people (night people for
tuning come from the IR composites); streetCornerAtNight has the most
object-free minutes (headlights, glare) and tunes false alarms;
winterStreet (snow) validates.

The procedural clips of `tools.make_eval_clips` are kept (A6) without the
corrupted, exposure-step, IR-switch and jitter clips; VALIDATION and
HOLDOUT get copies with other names and therefore other seeds.

## Metrics (B1)

`tools/opt/evaluate.py`. Frames outside the CDnet temporal ROI are warm-up.

- An alert overlapping a GT object (an event or a filtered short fragment)
  is attributed to it; one overlapping only a 170 zone, or whose box centre
  is outside the CDnet ROI, is ignored; anything else is a false alarm.
  GT boxes of the alert frame and the 2 frames before it are used (tracker
  lag) [ПРИПУЩЕННЯ]. In composites a synthetic object wins over a CDnet one.
- False alarms are counted on ALL frames of plain CDnet clips
  (real-background minutes = full evaluated duration). The old basis
  (object-free minutes) is reported next to it.
- Real FA/h: plain CDnet clips. Synthetic FA/h: procedural clips, IR
  composites and night negatives. Day composites (real backgrounds already
  counted as real) are reported separately and not used for selection.
- Required misses, weighted desired detections (approaching bird 2,
  passing bird 1), time to alert from the first visible frame and from the
  motion start (median, p90, required events), duplicates (later alerts on
  an alerted object), per-stage cost p95 and frame p95.
- GROUP misses (decision after stage 3, `tools/opt/event_groups.py`): new
  required objects that appear within 1 s of each other and whose boxes, on
  the frame the later one appears, are within the blob merge distance (or
  overlap) form a group (transitively); a group is caught when at least one
  member is detected. From stage 4 on the selection rule uses the GROUP miss
  count; the strict count is reported next to it for information.

## Selection rule (B2)

`tools/opt/objective.py`, lexicographic:

1. frame p95 <= 40 ms (absolute cap);
2. fewest required misses;
3. most weighted desired detections;
4. p95 <= 30 ms preferred: a slower candidate wins only when strictly
   better in 2) or 3);
5. fewest false alarms per hour (real backgrounds first, then synthetic);
6. lowest time-to-alert p90.

One integer score preserves this order (higher is better):

```
score = -misses * 10^19 + desired * 10^15 - over_30ms * 10^14
        - fa_real(0.1/h units, cap 99 999) * 10^9
        - fa_synthetic(0.1/h units, cap 99 999) * 10^4
        - tta_p90(10 ms units, cap 9 999)
over 40 ms: -10^24 - round(p95 * 1000)
```

NaN or infinite metrics rank worst.

## Search (B3-B6)

- B3 `tools/opt/replay.py`: model masks are recorded once per model
  configuration and replayed for post-model parameters; replay equals a
  direct run in deterministic mode.
- B4 `tools/opt/spaces/*.json`: outer = model keys, inner = post-model keys
  (and per-tracker keys). Fixed: processing 320, gsoc_samples,
  subsense_bg_samples, gsoc_motion_compensation (expensive); corrupted-frame
  filter, exposure guard, stabilization (out of scope, ON with defaults);
  blob_merge_distance 16 and alert_cooldown_s 0.1 (product decisions);
  tracker keys the code no longer reads.
- B5 `tools/opt/search.py`: random search, then one-step local refinement
  around the best, per loop (60 % random [ПРИПУЩЕННЯ]); outer loop = model
  params, inner loop = post-model params; fixed seeds; resumable
  (`results.jsonl`); clips in a process pool. The p95 used for selection is
  an isolated timing probe (default threading, a 60-frame warm-up run, then
  2 clips x 300 frames) per outer candidate, because pool workers contend
  for the CPU. Each pool process gets its own app data directory: pybgs
  SuBSENSE reads and writes `config/SuBSENSE.xml` there, and concurrent
  processes on one file crash OpenCV's FileStorage.
- B6 `tools/opt/robustness.py`: every searched key one step down and up;
  the worst neighbour under the selection rule.

## Cost and baseline (B4, C)

- `tools/opt/cost_table.py`: isolated p95 with every outer key at its min
  and its max (others at defaults), on TUNE day CDnet clips, simple
  tracker; flags > 30 ms and > 40 ms. The default is probed first and last
  (probe noise).
- `tools/opt/baseline.py`: app defaults, every algorithm x tracker x preset
  x split (VALIDATION, HOLDOUT). Metrics come from deterministic pool runs;
  the isolated p95 is measured over every clip of the split (300 frames
  each, after a warm-up) and reported per clip; `--live-sim` runs the
  slowest 15 FPS clip and the first 15 FPS CDnet clip for at most 60 s each.
  The search-time estimate times one recording and one replay of the
  longest TUNE clip per tracker (1 process) plus one timing probe:
  outer trial = recording over TUNE + probe, inner trial = replay over
  TUNE. The per-worker column assumes linear scaling (not measured).

Evaluation runs in deterministic mode (one OpenCV thread, C `rand()`
reseeded per processor); timing runs use the default threading.
`--live-sim` (`tools/opt/live_sim.py`) releases frames at the clip FPS in
real time through the app's `LatestFrameReader`.

# Stage-wise optimization

Replaces the joint 50 x 300 search (its harness stays for later stages).
Stages: 1) background model + blur; 2) morphology; 3) blob merge and
filters; 4) tracker and motion confirmation; 5) short joint refinement
(VALIDATION, then HOLDOUT). Stage 1 keeps its top 3 per search and passes a
beam (defaults, best, logical) on; stage 2 passes its best 2; results
are committed as `tools/opt/results/<stage>_<algorithm>_<preset>.json`
(top 3 with TUNE and VALIDATION metrics, cost, worst neighbour, dataset
hash, commit, date). App defaults do not change during the stages.

```
python -m tools.opt.stage1_data                                   # stage-1 clips + masks
python -m tools.opt.stage_search --algorithm gsoc --preset day --speedup
python -m tools.opt.stage_search --algorithm gsoc --preset day    # resumable
python -m tools.opt.stage_report                                  # tables
```

## Stage 1: background model + blur

- Pipeline (`tools/opt/stages.py`): corruption filter, exposure guard,
  stabilizer, ROI and morphology (0/0) off; the mask is captured in place
  of blob extraction, so blobs, filters and tracker see nothing. The
  captured mask equals the model output; MOG2 shadows (127) are background.
- Data (`tools/opt/stage1_data.py`, `datasets/stage1/`), no repeated
  background loops (fewer minutes, user decision):
  - day TUNE: composites on overpass (trees) and boats (water) + the
    15 FPS procedural slice; VALIDATION: canoe and fountain02 + the
    VALIDATION procedural copy (canoe stays in VALIDATION);
  - night TUNE: colour composites on fluidHighway and streetCornerAtNight,
    IR composites on overpass and boats, night negatives (IR + insects /
    headlights / precipitation) on boats, fluidHighway and overpass;
    VALIDATION: colour on winterStreet, IR on canoe and fountain02, night
    negatives on canoe, skating and PETS2006. HOLDOUT and fall untouched.
- Masks (`tools/opt/object_masks.py`): per frame uint8 labels; scored
  instances (synthetic tracks, CDnet GT events) with class and tier; OTHER
  (unscored objects); DONTCARE (GT 170, GT 85 / outside ROI, moving shapes
  of procedural negatives); GT 50 shadow is background.
- Metric (`tools/opt/mask_metrics.py`), from max(temporal ROI start,
  warm-up + 1) to the temporal ROI end, all [ПРИПУЩЕННЯ]:
  coverage >= 50 % of the visible pixels, frames under 20 px ignored;
  detection = 3 consecutive covered frames within 1.5 s from the first
  scored visible frame (an ignored frame breaks the run); false components
  touch no object grown by 2 px, after removing don't-care pixels, SMALL
  < 30 px <= LARGE, per minute; false-pixel ratio outside grown objects.
- Rule (`tools/opt/stage_rule.py`): required, weighted desired (approaching
  bird 2, passing 1), LARGE, coverage, SMALL, speed; ties within 1 object
  or 1 % (rates: 1 component over the minutes or 1 %); then speed under
  the algorithm's budget (below).

### Speed budgets (all stages and the final choice)

p95 per frame at 15 FPS, `stage_rule.BUDGETS`:
- SuBSENSE: the WHOLE pipeline (model + morphology + blobs + tracker +
  alerts) <= 50 ms, hard limit; no separate target;
- GSOC: target 30 ms (a slower candidate wins only when strictly better in
  required or desired detection), never above 40 ms.
Earlier stages measure part of the pipeline (stage 1: model + blur; stage 2:
+ morphology); the limit applies to that part as a necessary condition and
the report gives the remaining budget. The stage-1 searches ran with the
earlier 25 / 40 ms rule; re-ranked with these budgets from the same trials,
GSOC and SuBSENSE night keep their #1, SuBSENSE day would take a 44.1 ms
candidate (desired 8/10, LARGE 4206/min) as #1 (not adopted; beam fixed by
decision).
- Search (`tools/opt/stage_search.py`): defaults + 60 seeded random
  samples of the Phase 0 outer space (model keys + blur, no blur for
  SuBSENSE since the decision after stage 2; fixed: 320 px,
  gsoc_samples, subsense_bg_samples, gsoc_motion_compensation, warm-up),
  cost probe of the best 8 by quality (isolated, default threading, 300
  frames per real-background clip), one-step refinement around the top 3
  until stable (at most 3 rounds), all neighbours of the final top 3, top 3
  and defaults on VALIDATION. Trials run as (trial, clip) tasks in one
  process pool; `--speedup` measures a 4-trial batch with 1 and N
  processes.

### Stage-1 beam and mask recording

`tools/opt/stage1_beam.py`, per algorithm x preset (MOG2 excluded):
- members: current defaults, the best search candidate (stage-1 #1), the
  logical candidate (`LOGICAL`); a member is dropped only when its
  required detections trail the best member beyond the tolerance on BOTH
  TUNE and VALIDATION; members with equal effective parameters merge (the
  SuBSENSE processor applies no blur, so `preprocessing_blur_size` never
  changes SuBSENSE masks; it is no longer in the SuBSENSE space and the UI
  greys it out for SuBSENSE);
- `--phase record`: one model run per member, split and clip; the raw model
  masks (Phase 0 `replay.recording` + `search.save_masks`) go to
  `datasets/stage_runs/beam1/<alg>_<preset>/<member>/<split>/`, the stage-1
  metric comes from the same run (checked against the search's own numbers);
- `--phase cost`: model + blur p95, median of 3 isolated probes;
- edge flags: values one search step from leaving their range;
- `--finalize` on `stage_search` writes a result from the trials already
  computed (used for SuBSENSE night, stopped in refinement round 3).

## Stage 2: morphology (replay only)

`tools/opt/stage2_morph.py`: grid `morph_open_size` {0,1,3,5,7} x
`morph_close_size` {0,3,5,7,9,11,13} (extended from {0,1,3,5} x {0,3,5,7,9}
after the first run chose grid-edge values; only the new points were
replayed; shared keys, every processor reads them) for
each kept beam member, TUNE and VALIDATION, from the recorded masks: one
replay processor per grid point in lockstep on stand-in frames, label maps
prepared once per frame. Open 1 is a 1x1 kernel (= open 0), evaluated once.
Metric: the stage-1 mask metric after morphology; morphology cost: the
processor's `morph` timing, isolated, per member. Stage 2 refuses to select
when a member's model p95 is missing (run the beam cost phase first).
Selection: stage rule with the speed budget (speed = model + blur p95 +
morphology p95); ties prefer the best worst one-step grid neighbour, then
speed. Carried to stage 3: the best 2, plus the best grid point of every
other beam member whose required detections are within the tolerance on
TUNE or VALIDATION. The report flags chosen values at the largest grid value.

SuBSENSE filters its own mask before the app's morphology (bgslibrary
`BackgroundSubtractorSuBSENSE.cpp`): MORPH_CLOSE 3x3, hole flood fill, then a
median filter, 9x9 up to 320x240 processing pixels (11x11 at 640x360, 13x13
at 640x480). The morphology tooltips say so.

Stage 3 must check that the larger closing does not merge neighbouring
objects (one blob per object).

```
python -m tools.opt.stage1_beam --algorithm gsoc --preset day --phase record
python -m tools.opt.stage1_beam --algorithm gsoc --preset day --phase cost
python -m tools.opt.stage2_morph --algorithm gsoc --preset day
python -m tools.opt.stage_report --stage beam      # or --stage 2
```

## Stage 3: blob merge and filters (replay only)

`tools/opt/stage3_blobs.py`, per algorithm x preset, on the stage-2
combinations carried to stage 3 (beam member + morphology), replayed from
the recorded stage-1 masks (morphology runs for real; the mask is captured
at blob extraction). For every carried combination with closing >= 11 the
same member and opening with closing 0 is replayed as a reference (never
selected) to show what the large closing adds to merges.

Grid A: `min_area` {5, 10, 20, 40, 80} processing pixels x `fill_ratio`
{0.0, 0.2, 0.3, 0.4} at `blob_merge_distance` 16, `max_area` off. Grid B:
`blob_merge_distance` {8, 12, 16, 18, 20} on the best 2 points of grid A. All
distances are scored in the same pass (cheap); selection follows A then B.
For a 1920x1080 camera processed at 320x180 one processing pixel is 36
source pixels (5 -> 180, 10 -> 360, 20 -> 720, 40 -> 1440, 80 -> 2880).

Decisions after stage 3 (final):
- `min_area` = 80 processing pixels for every preset (`SELECTED_MIN_AREA`);
  smaller objects are deliberately ignored. Grid A selects only `fill_ratio`
  at min_area 80; the other values are still scored for the record.
- Merging: `blob_merge_distance` <= 18 and the merge rate (TUNE) at most 5
  percentage points above the same point at distance 16; among the allowed
  values the stage rule ranks as before (fewer false blobs). Distance 18 (the
  limit) was added to grid B, scored at min_area 80 only (the cached clip
  results are topped up with the missing points); distance 20 is no longer
  selectable; the stability neighbours are fill and the allowed distances
  (8, 12, 16, 18).
- Day keeps the stage-3 choice when it satisfies the merge rule
  (`KEPT_CHOICES`, commit 4240e6c): SuBSENSE day is kept (all d16 a80);
  GSOC day had d20 and is re-selected.
- The selection was re-run on the cached replays with the frame-level size
  rule above, so the stage-3 detections no longer equal the stage-2 ones
  (CHECK != STAGE 2 in the report: stage 2 used the instance-level rule).

Metric (`tools/opt/blob_metrics.py`), on the app's blobs (grouping of
`library.Blob.extract_blobs`, filters of `library.utils.filter_blobs`; a test
checks equality): detection and coverage as in stage 1 on the pixels of kept
blobs; a blob holds an object when it has >= 10 % of its visible pixels
[ПРИПУЩЕННЯ]; SPLIT = an object held by > 1 kept blob (rate over covered
object-frames); MERGE = a kept blob holding > 1 object (rate over blob-frames
holding an object); false blobs per minute (LARGE/SMALL as in stage 1, by
their pixels outside don't-care); blob cost = extract_blobs + filter_blobs
p95, isolated, 300 frames after warm-up per TUNE composite clip. Checks in
every run: distance 0 without filters reproduces the stage-2 detections and
coverage; distance 0 with min_area 5 gives the merges made by the mask alone.

Selection: stage rule with the budget (speed = stage-2 p95 + blob p95);
ties prefer the best worst one-step neighbour (fill, distance),
then the lower merge rate (tie: 1 percentage point [ПРИПУЩЕННЯ]), then
speed. Carried to stage 4: the best 2 plus the best point of every other
beam member within the required tolerance on TUNE or VALIDATION.

Before stage 4 (done):
- Tracker cost on noisy frames: SimpleTracker pre-gates track x box pairs
  with one vectorized centre-distance check (the exact gate and score run on
  the survivors), skips the motion statistics while a track has fewer
  observations than the confirmer needs, and StickyIdentityTracker keeps only
  the current frame's alert details (the list grew by one entry per track per
  frame). `tests/test_tracker_noise_equivalence.py` (removed in S13 T: the trackers changed) compared tracks, alerts and
  ids with a frozen copy of the old classes (`tests/legacy_tracking.py`).
  Replay of every carried combination (TUNE + VALIDATION, 193 clip runs):
  identical confirmed boxes, active ids, new tracks and alert details; tracker
  p95 3-5x lower (night 10.8-15.4 -> 2.8-5.6 ms, day 5.8-12.0 -> 1.1-2.1 ms).
- Short required events: the motion confirmer needs >= 3 observations
  (0.20 s at 15 FPS) inside a 14-frame (0.93 s) window. Required events
  visible (at the minimum size) for < 14 frames: day TUNE 3/36, VALIDATION
  6/16; night TUNE 58/132, VALIDATION 12/66 (< 3 frames: night TUNE 3). The
  event definition is unchanged; the decision is the user's.

Pre-optimization parameters: `presets/pre_optimization.json` (`python -m
tools.presets`), the PARAM_SPECS defaults of the last commit before stage 1,
one key per parameter plus a "meta" block (the format of the future day and
night presets). It stores the old `min_area` (source pixels); loading it
converts it to `min_area_px` (see below).

`min_area_px` (decision after stage 3): the app's minimum blob area is in
processing pixels under the new key `min_area_px` (default 80); the old key
`min_area` (source pixels) is converted once on load (area ratio, or 1/36 =
1920x1080 -> 320x180 when the source is unknown) with a warning, and the
source-to-processing scaling is gone. The optimization tools always used
processing pixels; stored results with the old key are read as `min_area_px`
(`stages.current_keys`).

```
python -m tools.opt.stage3_blobs --algorithm gsoc --preset day
python -m tools.opt.stage_report --stage 3
```

## Stages 4 and 5: tracker, confirmation, alerts; joint refinement (unattended)

One resumable command runs both stages with fixed rules (no questions):

```
python -m tools.opt.run_stage45 --workers 4
```

- Event evaluation (`tools/opt/event_eval.py`): alerts of the whole pipeline
  attributed to GT boxes (stage-1 clips: boxes from the exact object masks;
  HOLDOUT: Phase-0 gt.json). Size rule per frame (a required object counts
  from the first frame at `REQUIRED_MIN_SIZE`; TTA starts there). Required
  objects at size on fewer than 3 evaluated frames are don't care; 3..13
  frames stay required and are reported in the "short" column. Misses:
  strict and GROUP (selection uses GROUP).
- Rule (`tools/opt/event_rule.py`): measured whole-pipeline p95 above the
  hard limit (SuBSENSE 50 ms, GSOC 40 ms) is discarded; then GROUP misses
  (1 event or 1 %) -> weighted birds (1 point) -> FA/h -> duplicates per
  event -> TTA p90 -> best worst neighbour -> GSOC <= 30 ms -> speed.
  Chosen on TUNE; dropped only if worse on required beyond tolerance on both
  TUNE and VALIDATION.
- Stage 4 (replay of the recorded stage-1 masks): p95 of every stage-3
  combination, (a) tracker_type, (b) confirmation axes (grid or
  coordinate-wise, 2 rounds, by the time estimate), (c) alert axes, carry 2.
- Stage 5: per carried config one coordinate round over morphology,
  blob_merge_distance and fill_ratio (replay), then the most influential
  model keys (stage-1 neighbour spread; full runs). Final on TUNE+VALIDATION,
  safety guard against `presets/pre_optimization.json` on VALIDATION
  (fallback: best stage-3 combination with pre-optimization tracking/alert
  values), HOLDOUT once (finals and pre-optimization, "HOLDOUT REGRESSION"
  flagged, never changed).
- Time: stage 4 <= 3 h, stage 5 <= 3 h, total <= 7 h; each phase is
  estimated from measured seconds per frame and reduced when over budget
  (logged).
- Outputs: `datasets/stage_runs/stage45.log`, cache
  `datasets/stage_runs/stage45/results.jsonl`,
  `tools/opt/results/stage45_summary.json`, `tools/opt/results/stage45_report.txt`,
  `presets/candidate_<alg>_<preset>.json` (params.py defaults unchanged; removed
  in stage 6 once the final presets existed).
- Known limits: the beam drop rule is checked for the VALIDATE_TOP (4) best
  ranked configs; the stability tie-break uses worst neighbours only in grid
  search (coordinate-wise steps and stage 5 rank without it); edge extension
  applies to the stage-4 axes; the DONTCARE pixels present on >= 90 % of the
  labelled frames of a stage-1 clip are the outside of its ROI (an alert
  centred there is ignored, as for the Phase-0 ROI). The candidate presets
  store `min_area_px` (the current key) and the app values of the modules
  switched off for the evaluation (meta `evaluated_with`).
- Fixed after the first overnight run: `pre_optimization.json` holds one
  parameter set for every algorithm, and the result cache key had no
  algorithm, so the SuBSENSE baseline (evaluated first) was reused for GSOC.
  The reference member is now `pre_optimization_<alg>`.
- Review diagnostics: `python -m tools.opt.diag_stage45 baseline|misses|speed|report`
  (outputs in `datasets/stage_runs/diag/`): per-algorithm baseline with the
  guard re-applied, first pipeline stage where each GROUP miss is lost
  (model / size / merged / not confirmed / late / suppressed / other),
  clean per-stage timing, FA counts with exact Poisson intervals and the
  TTA split into detection delay and confirmation.

## Stage 6: evaluation fixes, identity reuse, final presets

```
python -m tools.opt.stage6_final baseline|tune|final|override|speed|causes|write [--only alg:preset] [--workers N]
```

Model masks are recorded once (`datasets/stage_runs/stage6/masks/`) and
replayed; only post-processing, tracker and alerts run again.

- Evaluation (`tools/opt/event_eval.py`):
  - An object whose box lies outside the ROI (centre) or inside don't-care
    zones (>= `ZONE_SHARE` 0.5 of the box) on every frame of its window is
    tier `dontcare_zone`, not required. A zone counts only when it is at
    least `ZONE_MIN_RATIO` (4x) the object box: CDnet marks every object
    boundary as "unknown", and that ring is not a don't-care region (with
    any zone the rule removed 96 of 129 night TUNE objects).
  - An alert box credits every required object it covers (IoU >= 0.1 or the
    object centre inside the box) within the attribution slack.
- Tracker (`frame_processor.StickyIdentityTracker`): an alerted identity is
  reused only when it was lost for fewer than `tracker_identity_reuse_frames`
  processed frames and the new box is similar (area ratio <= 2, centre
  distance <= 1 box height). Otherwise the track gets a new identity, is
  confirmed again and alerts. A fragmented track that is re-associated keeps
  its motion statistics (the last window of observed frames).
- Tuning: one coordinate round per combination (N {0, 3, 8, 15}, stat window,
  t_stat_min, min displacement, max_age), ranked GROUP -> birds -> TTA p90 ->
  FA/h -> duplicates -> speed, incumbent kept on ties.
- Final: gsoc_day tuned vs current final on TUNE+VALIDATION; gsoc_night
  stage-5 final vs fallback (stage-3 combination, pre-optimization tracking,
  `min_area_px` 80), HOLDOUT veto; SuBSENSE: stage-5 final vs
  `pre_optimization_subsense`, HOLDOUT veto.

Final presets (`presets/<alg>_<preset>.json`, meta: commit, date, config,
metrics, clean p95, decision log). GROUP misses / required per split
(TUNE, VALIDATION, HOLDOUT), clean whole-pipeline p95 (3 clips x 1000 frames):

| preset | config | TUNE | VAL | HOLDOUT | p95 ms |
|---|---|---|---|---|---|
| subsense_day | stage-5 final, tuned, window 16 | 11/35 | 1/16 | 2/42 | 30.4 |
| subsense_night | pre_optimization (HOLDOUT veto: final 32 vs 28) | 55/117 | 35/64 | 28/104 | 34.9 |
| gsoc_day | stage-5 final, tuned tracking, window 16 | 8/35 | 1/16 | 3/42 | 14.7 |
| gsoc_night | fallback d12, tuned tracking, window 16 | 38/117 | 21/64 | 39/104 | 14.0 |

Motion invariants override the ranking: the tuning picked
`tracker_stat_window` (4, 8) for subsense_day, gsoc_day and gsoc_night, but
with 8 frames a walker (0.027-0.033 body/frame) is not confirmed within 20
frames in 6 of 18 cases of `tests/test_motion_confirmation.py`, and no
`tracker_min_displacement_bodies` passes both that test and the +-3 px sway
test (0.15 confirms sway, >= 0.2 misses walkers). The presets use (4, 16) and
0.25. With window 8 the GROUP misses were subsense_day 4/1/1, gsoc_day
6/1/2, gsoc_night 36/13/32. `override` applies this (`MOTION_FLOOR`) and re-scores; p95 is measured
after it.

`params.py` defaults follow `subsense_day`, except the MOG2 keys, the blur
(SuBSENSE does not use it) and `blob_merge_distance` (product decision: 16).
The shared keys (morphology, fill_ratio, tracker) change for MOG2 and GSOC
too. The UI applies a preset with "Скинути до оптимальних".

Known limits:
- All clips are synthetic composites or short CDnet scenes (about 13 min per
  split); FA differences between configs are not significant at these
  counts.
- Night remains weak: 28-36 GROUP misses of 104 on HOLDOUT. Main causes:
  merged blobs and suppressed alerts (ignored zones, identity alerted
  before) for GSOC; fragmented tracks, late confirmation and suppressed
  alerts for SuBSENSE.
- N (`tracker_identity_reuse_frames`) changed GROUP misses by at most one
  event on TUNE in every combination; 15 is the tie-kept incumbent.
- gsoc_night uses `tracker_t_stat_min` 1.0 (FA/h on HOLDOUT 307).
- gsoc_night: final vs fallback was ranked with window 8; with window 16
  only the fallback was evaluated.
- `ZONE_SHARE` and `ZONE_MIN_RATIO` are assumptions; they were checked only
  on the counts above.
