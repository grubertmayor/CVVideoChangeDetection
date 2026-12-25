# S15: clean boxes, honest video check, sample recorder (branch feature/s15)

Task: `docs/s15-clean-boxes-video-check-prompt.md`. Base: `feature/s14` (96dc134).

`test_25_hz_with_cpu_load_processes` alone, three times before any change: 32.9, 39.6, 40.0 commands/s (the merge is
blocked only below 30).

## V. Video check

- V1: Ctrl+C / «Зупинити» ends the measurement, the summary and the JSON (`stopped`, `watched_s`) still come. The JSON is
  written every second (temporary file, then replace), `finished` only at the end: a killed run leaves its numbers. «Не
  працює» only with the tool's own `open_failed`.
- V2: with PyAV the stream numbers come from the session of the check (`stream_info`, `packets`), nothing else is opened.
  FFmpeg / GStreamer: the analysis is tried twice, its failure is one line and no part of the verdict. The check runs
  `display_only`: no detector model.
- V3: no smeared frames, no «не вимірюється (не тестова камера)»; they stay for our bench camera, which draws a clock.
  The quick check prints no count of corrupted frames either (the JSON keeps it, the table ignores it).
- Bench camera `typical480` through `rtsp_impair_proxy --loss 0.10`, 20 s: PyAV 11 % (281 of 2572 packets), GStreamer
  9 % (283 of 3027), TCP shows «TCP», FFmpeg «—» (its bitrate comes from the separate analysis). The proxy dropped 8.6-9.5 %.
- PyAV hid equal messages in a row: 6 x «missed 3 packets» were counted as 3 (LogRouter) and 0 (after another test);
  now 18. Cost: 6.1-6.7 ms of one core per 200 messages (0.7 %).
- V4: `ui/video_plate.py`, one plate per camera (extra cameras too), «Показувати дані відео» in the camera's menu, saved as
  `show_data` in the profile (absent = by the role). Numbers change at most once a second, the plate is as wide as three
  digits of ms, two of per cent, four of kbit/s. On UDP the state «втрата пакетів» is not written: the figure says it and
  the picture goes on. On TCP it is written, the picture waits for a key frame. White letters keep a contrast above 4.5 on
  white. Simulated 10 % loss in `link_impairment`: 10.1 % on the plate.
  Screenshots (local): `screenshots/s15/v4_plate_on_white.png`, `v4_plate_on_black.png`, `v4_plate_reconnect.png`.

## D. Clean boxes

`mask_cleaner.py`, before the blobs are built, SuBSENSE, GSOC and MOG2. Settings `clean_*` in «Захист від тіні», limits marked
`[ПРИПУЩЕННЯ]`. Clips: 33, cut from `screenshots/session19` (never committed): `python -m tools.session_bench`.

Frames with a false box / alerts on nothing (S14 → S15; every hand and person found in both):

| clips | SuBSENSE · Simple | SuBSENSE · OC-SORT | GSOC · Simple | GSOC · OC-SORT |
|---|---|---|---|---|
| hand + shadow | 31.8 % / 9 → 0 % / 0 | → 0 % / 0 | 38.9 % / 9 → 0 % / 0 | → 0 % / 0 |
| only a shadow | 14.4 % / 3 → 0 % / 0 | → 0 % / 0 | 15.9 % / 3 → 0 % / 0 | → 0 % / 0 |
| person walks | 0 / 0 → 0 / 0 | → 0 / 0 | 0 / 0 → 0 / 0 | → 0 / 0 |
| soft shade, box / person p90 | 1.51 → 1.06 | → 1.06 | 50.8 % / 4, 3.09 → 0 % / 0, 1.42 | → 0 % / 0, 1.42 |
| stands 15 s, goes on; ids | 3.0 % / 1, 3.3 → 0.1 % / 0, 3.0 | → 0.1 % / 0, 2.0 | 0 / 0, 2.3 → 0 / 0, 2.7 | → 0 / 0, 2.7 |
| in the picture at the start | 59.6 % / 2 → 3.8 % / 0 | → 0.2 % / 0 | 62.0 % / 2 → 3.1 % / 1 | → 3.1 % / 1 |

S14 with OC-SORT was within a few tenths of S14 with Simple.

- Hands: 56 / 56 in all four pairs at 16 and 30 fps, median 0.25-0.31 s. A hand exactly as gray as the wall: SuBSENSE 26 / 56,
  GSOC 56 / 56, as in S14.
- D5, CDnet, 178 events by day and 203 by night, boxes above half the picture ignored; missed / no own alert / false:

| | S13 | S14 | S15 |
|---|---|---|---|
| SuBSENSE · Simple, day | 15 / 56 / 48 | 11 / 53 / 35 | 9 / 46 / 17 |
| SuBSENSE · Simple, night | 3 / 94 / 9 | 2 / 99 / 7 | 2 / 93 / 7 |
| SuBSENSE · OC-SORT, day | 34 / 68 / 36 | 11 / 45 / 32 | 9 / 41 / 17 |
| SuBSENSE · OC-SORT, night | 62 / 136 / 3 | 1 / 105 / 7 | 1 / 102 / 4 |
| GSOC · Simple, day | 11 / 66 / 57 | 8 / 58 / 50 | 9 / 57 / 37 |
| GSOC · Simple, night | 70 / 151 / 9 | 74 / 149 / 6 | 58 / 138 / 4 |
| GSOC · OC-SORT, day | 33 / 72 / 36 | 8 / 59 / 53 | 9 / 58 / 39 |
| GSOC · OC-SORT, night | 148 / 180 / 2 | 63 / 150 / 7 | 57 / 134 / 1 |
| sum | 376 / 823 / 200 | 178 / 718 / 197 | 154 / 669 / 126 |

  S15 is put together clip by clip from two whole runs: the last rule (a brighter part stays in a dark scene) depends only on
  the brightness of the clip. Checked by a run of two clips. S13 ran on the masks recorded for S14.
- GSOC by day misses one more (acceptance not met in these two rows): a car of 0.5 s in `fountain01`. In S14 it was covered by
  the box of a false alarm of the fountain that jumped onto it.
- Whole pipeline alone on this PC, p95: SuBSENSE 39-43 ms (was 32-36). GSOC by day 23-29 ms (was 17-20), at night with
  two thirds of the picture in the mask 35-37 ms (was 21-22): above the target of 30, below the hard limit of 40.
- Not as in the prompt: a place cut as shade is not learned as the scene (learning it gave alerts when the shadow left: GSOC,
  hand, 9 % of the frames); step 4 acts only on what stands still for 0.15 s and judges a piece of something larger as a
  whole (else 5 of 56 gray hands were lost); shade is cut only where it fades out without an edge (a white shirt); a brighter part stays in a dark
  scene (headlights).
- D3: the alerts of the first moments and the flicker are gone with D1, nothing was added. Ids of somebody who stands long:
  left out. The object dissolves into the background and comes back as a new one; remembering it longer than 3 s could hide a
  real new object in the same place.
- D4: `camera_turned.py`. On the user's pictures the turned camera loses 74-80 % of the cells, a hand or a person at most
  21 %. Turns below about a tenth of the picture are not recognised. Runs together with `clean_mask_enabled`.

## R. «Записати приклад»

`sample_recorder.py`; button in Детектор, program function `record.sample`. JPEG on an own thread (at most 16 frames wait, more
are left out, the detector never does), 60 MB, 20 s before and 10 s after. `sample.json`: times, boxes, settings by a list of
allowed keys. Only for IP cameras. `python -m tools.track_bench --sample <folder>`: the detector learns the scene in the first
seconds of the sample, so its first alerts can differ.

Review (`code-review`): a turned camera had to stand still the whole second; a second sample pressed at once was cut short; an
ended extra camera kept its old numbers. All three fixed with tests.

## Full suite

21 batches, one process each: 2602 tests, 57 min. The run found failures in 14 modules: one real crash (a soft change of light
over the whole picture in `mask_cleaner`), one thread left open (`sample_recorder` when only the live loop ends), test doubles
without the new signals and pictures, and two tests that read the default run folder while `FRAMEGUARD_RUNS_DIR` was set for
the run. After the fixes these modules passed, one process each; the whole suite was not run a second time.
`test_25_hz_with_cpu_load_processes` passed. Two batches crashed on exit after «OK», as in S14.
