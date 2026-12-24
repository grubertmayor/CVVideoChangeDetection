# S13 progress: trackers that do not break, camera windows, detector and video page

Task: `docs/s13-tracker-ui-prompt.md`. Base: `master` at ad80531. Every number was measured on this PC unless marked otherwise.
After a restart: read `AGENTS.md`, the task and this file, check `git log` and `git status`, go on from «Next».

| Stage | Branch | State |
|---|---|---|
| A | feature/s13-a-fixes | all items done, review next |
| T | feature/s13-t-trackers | not started |
| U | feature/s13-u-interface | not started |

Next: code review of A, merge, then T.

## Stage A

| Item | State | Commit | What it was |
|---|---|---|---|
| A1 sound | done | 6806172 | QtMultimedia was imported and the file loaded on the window's thread at the first alert (193 ms for a failed import, winsound stop 15-28 ms). Loaded once at start, each backend on its own thread |
| A2 video beside its tile | done | 0288c58 | re-entry moved the video out of its tile; the tile checks the real parent now |
| A3 «Камера для детекції» | done | 0288c58 | the list was filled once; a choice waited for the next connect. Follows every change, moves the detector at once |
| A4 deleted camera comes back | reproduced, done | 0288c58 | the session kept its old list; deleting the main camera made the list invalid and nothing was saved |
| A5 «Почати» does nothing | reproduced, done | 0288c58 | the robot HUD died with an extra camera's canvas; every later entry raised before the page switched |
| A6 video area jumps | done | 0288c58 | one long journal line: 648 -> 0 px of video. Bars have a fixed height, long lines are cut with a tooltip |
| A7 hardware decoder | done | see below | reproduced: camera streams without reorder information |

A7 numbers (`pixi run gst_decoder_bench`, table in `docs/gstreamer_setup.md`): d3d11 73 -> 5-8 ms, software 13-27 ms, Quick Sync
1145 ms (18 frames, cannot be fixed: warning). `rtsp_latency_guard_ms` on GStreamer · TCP, `starlink-replay`, 120 s, one run each:

| Limit | delay p50 / p95 ms | frozen / longest s | reopens (needless) |
|---|---|---|---|
| 200 | 398 / 1603 | 79.8 / 14.2 | 14 (10) |
| 600 | 615 / 2137 | 78.0 / 13.4 | 13 (9) |

One reopen of difference is within the noise of one run, so 200 stays the minimum and no saved value is changed.

Tests of A: test_s13_alarm 10, test_s13_camera_windows 14, test_s13_gst_decoder 11; with the changed modules' own tests 36 + 241 + 53 run,
all green after registering the bench tool.

## Рішення, які я прийняв сам

- A1: every sound backend plays on its own thread; tests use a silent backend (`FRAMEGUARD_SILENT_ALARM=1`).
- A3: ignore zones are kept per camera while the program runs: another camera starts without the first one's zones.
- A4: unsaved edits of the camera list are saved by «Підключити відео»; deleting the main camera makes the first remaining one
  main; when the stored profile is newer than the open list, the stored one wins and is shown.
- A6: the readiness panel lies over the right 300 px of the video instead of shrinking it; the robot functions scroll sideways.
- A7: «авто» is the software decoder (before: hardware when present). It is the only one that held no frame on both kinds of
  stream; at 320-640 px its CPU cost is small.
