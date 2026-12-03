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
