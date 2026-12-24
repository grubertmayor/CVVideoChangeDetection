# S13 progress: trackers that do not break, camera windows, detector and video page

Task: `docs/s13-tracker-ui-prompt.md`. Base: `master` at ad80531. Every number was measured on this PC unless marked otherwise.
After a restart: read `AGENTS.md`, the task and this file, check `git log` and `git status`, go on from «Next».

| Stage | Branch | State |
|---|---|---|
| A | feature/s13-a-fixes | done, reviewed, merged into master |
| T | feature/s13-t-trackers | in work |
| U | feature/s13-u-interface | not started |

Next: T (settings registered, thresholds being tuned on `tools.track_bench`).

## Stage A

| Item | State | Commit | What it was |
|---|---|---|---|
| A1 sound | done | 6806172 | QtMultimedia was imported and the file loaded on the window's thread at the first alert (193 ms for a failed import, winsound stop 15-28 ms). Loaded once at start, each backend on its own thread |
| A2 video beside its tile | done | 0288c58 | re-entry moved the video out of its tile; the tile checks the real parent now |
| A3 «Камера для детекції» | done | 0288c58 | the list was filled once; a choice waited for the next connect. Follows every change, moves the detector at once |
| A4 deleted camera comes back | reproduced, done | 0288c58 | the session kept its old list; deleting the main camera made the list invalid and nothing was saved |
| A5 «Почати» does nothing | reproduced, done | 0288c58 | the robot HUD died with an extra camera's canvas; every later entry raised before the page switched |
| A6 video area jumps | done | 0288c58 | one long journal line: 648 -> 0 px of video. Bars have a fixed height, long lines are cut with a tooltip |
| A7 hardware decoder | done | 6c86537 | reproduced: camera streams without reorder information |

A7 numbers (`pixi run gst_decoder_bench`, table in `docs/gstreamer_setup.md`): d3d11 73 -> 5-8 ms, software 13-27 ms, Quick Sync
1145 ms (18 frames, cannot be fixed: warning). `rtsp_latency_guard_ms` on GStreamer · TCP, `starlink-replay`, 120 s, one run each:

| Limit | delay p50 / p95 ms | frozen / longest s | reopens (needless) |
|---|---|---|---|
| 200 | 398 / 1603 | 79.8 / 14.2 | 14 (10) |
| 600 | 615 / 2137 | 78.0 / 13.4 | 13 (9) |

Code review of A (edbe392): 10 findings, all fixed. The window waited up to 5 s for a tile's capture when the detector moved; one
camera could get two sessions; a choice right after «Відключити відео» connected again; a move of the detector silenced an alarm
nobody had confirmed; the alarm was silent while Qt reloaded after a device change; an early winsound failure forgot the loading
Qt backend; the wheel over the robot functions could switch one; held frames were miscounted on bursty links; closing over a
running capture could crash; a refused save of the camera list looked saved.

One reopen of difference is within the noise of one run, so 200 stays the minimum and no saved value is changed.

Tests of A: test_s13_alarm 13, test_s13_camera_windows 21, test_s13_gst_decoder 12; after the review fixes 226 tests of the changed
modules: OK (3 skipped, 429 s). `start()` of the alarm took 17-18 ms twice while a benchmark used every core and 0.3-1.3 ms on an
idle PC; the 10 ms limit stays, the test takes the best of five tries.

## Рішення, які я прийняв сам

- A1: every sound backend plays on its own thread; tests use a silent backend (`FRAMEGUARD_SILENT_ALARM=1`).
- A3: ignore zones are kept per camera while the program runs: another camera starts without the first one's zones.
- A3 (review): the detector goes to a camera only after that tile's own session has ended (one session per camera); the alarm keeps
  sounding through the move.
- A4: unsaved edits of the camera list are saved by «Підключити відео»; deleting the main camera makes the first remaining one
  main; when the stored profile is newer than the open list, the stored one wins and is shown.
- A6: the readiness panel lies over the right 300 px of the video instead of shrinking it; the robot functions scroll sideways.
- A7: «авто» is the software decoder (before: hardware when present). It is the only one that held no frame on both kinds of
  stream; at 320-640 px its CPU cost is small.
