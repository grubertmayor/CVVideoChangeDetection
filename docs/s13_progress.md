# S13 progress: trackers that do not break, camera windows, detector and video page

Task: `docs/s13-tracker-ui-prompt.md`. Base: `master` at ad80531. Every number was measured on this PC unless marked otherwise.
After a restart: read `AGENTS.md`, the task and this file, check `git log` and `git status`, go on from «Next».

| Stage | Branch | State |
|---|---|---|
| A | feature/s13-a-fixes | done, reviewed, merged into master |
| T | feature/s13-t-trackers | in work |
| U | feature/s13-u-interface | not started |

Stages A, T and U are merged into master.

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

## Stage T (branch feature/s13-t-trackers)

Commits: a4f2baa, c275801, review fixes 77a8605, 5188138. Stage A was merged as 99740ff.

| Item | State | What |
|---|---|---|
| T1 real time | done | frame times everywhere; lost frames and link pauses do not age a track or make it «faster» |
| T2 proof of motion | done | windows 0.4 / 0.65 / 1 / 2 s, growth windows 1 / 2 s; all limits are settings. Deviation: the 2 s window is not stricter than the 1 s one (stricter lost slow people on real clips) |
| T3 memory of swaying places | measured, removed | false alarms unchanged, a person towards the camera 4.8 -> 12.8 s |
| T4 OC-SORT | done | real time steps, second round by the last sight, re-update from the last real sight |
| T5 object memory | done | same id after a pole, pause, reconnect, exposure step; a follower on the same path is a new object |
| T6 brightness | done | one gain per frame; what it cannot repair goes to the exposure guard |
| T7 why the box was away | done | metric «бокс зникав», one journal line per 5 s with the reason |
| T8 bench and thresholds | partly | bench done, thresholds chosen; three limits not met, see below |

`tools.track_bench --seeds 0,1` (generated scenes, 32 with objects + 12 where nothing moves; before -> after):

| Frames | Model / tracker | missed | extra alerts | false, nothing moves | false, moving scenes | box share mean / worst |
|---|---|---|---|---|---|---|
| all | SuBSENSE Simple | 4 -> 0 | 8 -> 3 | 2 -> 0 | 4 -> 0 | .946/.24 -> 1.00/1.00 |
| all | SuBSENSE OC-SORT | 4 -> 0 | 10 -> 4 | 1 -> 0 | 0 -> 0 | .949/.34 -> 1.00/1.00 |
| all | GSOC Simple | 6 -> 0 | 5 -> 0 | 114 -> 19 | 51 -> 7 | .903/.16 -> 1.00/1.00 |
| all | GSOC OC-SORT | 6 -> 0 | 6 -> 4 | 52 -> 16 | 24 -> 4 | .889/.15 -> .989/.78 |
| 3 of 8 lost | SuBSENSE Simple / OC-SORT | 4 -> 0 / 5 -> 0 | 12 -> 2 / 17 -> 3 | 6 -> 5 / 4 -> 5 | 0 / 0 | worst .98 / .94 |
| 3 of 8 lost | GSOC Simple / OC-SORT | 6 -> 0 / 6 -> 0 | 17 -> 1 / 10 -> 0 | 71 -> 19 / 27 -> 10 | 41 -> 5 / 16 -> 3 | worst 1.00 / .12 |
| 1 s pauses | SuBSENSE Simple / OC-SORT | 5 -> 0 / 5 -> 0 | 7 -> 2 / 6 -> 3 | 5 -> 5 / 7 -> 5 | 5 -> 0 / 2 -> 0 | worst .21 / .21 |
| 1 s pauses | GSOC Simple / OC-SORT | 5 -> 0 / 5 -> 1 | 8 -> 2 / 7 -> 2 | 101 -> 20 / 53 -> 26 | 33 -> 11 / 19 -> 4 | worst .56 / .47 |
| half rate | SuBSENSE Simple / OC-SORT | 4 -> 0 / 4 -> 0 | 5 -> 3 / 3 -> 4 | 4 -> 2 / 4 -> 2 | 0 / 0 | worst .90 / .90 |
| half rate | GSOC Simple / OC-SORT | 6 -> 0 / 6 -> 0 | 4 -> 1 / 3 -> 2 | 53 -> 22 / 20 -> 18 | 17 -> 5 / 12 -> 4 | worst .85 / .69 |

Real CDnet clips (381 events a person must see; «missed» = no alert of its own, «no box» = never shown at all):

| Model / tracker | day: missed (no box) | day: false | night: missed (no box) | night: false |
|---|---|---|---|---|
| SuBSENSE Simple | 36 (12) -> 56 (20) | 82 -> 48 | 89 (32) -> 94 (25) | 34 -> 9 |
| SuBSENSE OC-SORT | 54 (17) -> 68 (40) | 34 -> 36 | 124 (76) -> 136 (96) | 23 -> 3 |
| GSOC Simple | 49 (14) -> 66 (19) | 124 -> 57 | 107 (66) -> 151 (64) | 64 -> 9 |
| GSOC OC-SORT | 63 (26) -> 72 (42) | 65 -> 36 | 155 (109) -> 180 (159) | 37 -> 2 |

**Not met:** 1) on real clips more objects than before get no alert of their own, though false alarms fell 2-7 times. Part of it is
that ids no longer change (each new id used to alert), part is real: SuBSENSE Simple by day shows no box for 20 events instead of
12. Looser: `tracker_shift_w...`, `tracker_t_w...`. 2) a car towards the camera at 50 km/h with SuBSENSE: 2.3 s, limit 2.0
(before 3.2). 3) box share under 90 % for that car after a 1 s pause and for a person behind a bush with GSOC + OC-SORT.

Speed, whole pipeline, one process: SuBSENSE p95 34.9 ms (Simple), 30.5 ms (OC-SORT), limit 50.

Two reviews of T: 18 findings; fixed those that change behaviour or numbers (77a8605).

## Stage U (branch feature/s13-u-interface)

Commits: 0fed82d (with the fixes of two reviews, 24 findings), a28e02e, cbfa2e2, 45e7d9e, 447d155. Stage T was merged as bea1be3.

| Item | State | What |
|---|---|---|
| U1 only the picture | done | label, alert and ROI help lie over the picture; bottom panel two rows |
| U2 shape of the video | done | tiles and own windows; HD <-> SD of another shape keeps centre and area |
| U3 layouts | done | main + strip, grid, own windows, custom; C or the button saves |
| U4 «Режим їзди» | done | button, Q, catalogue action; one line; Esc leaves |
| U5 menu on every camera | done | five entries, the main camera too |
| U6 «Налаштування -> Відео» | done | backend, transport, parameters of the pair; one reconnect per camera |
| U7 start window | done | only the source; algorithm and size act at once |
| U8 Детектор tab | done | short lists, own presets, stages switched off take 0 ms |
| U9 docs and full suite | done | docs done; full suite: see below |

Screenshots (git-ignored, `screenshots/s13/`): `u1_one_camera_with_alert`, `u3_main_side_{1,2,3,4,6}cam_{size}`,
`u3_grid_{1,2,3,4,6}cam_{size}` with sizes 1100x720, 1500x920, 2560x1440, `u3_windows_{2,3,4,6}cam` (the own windows are
pasted at the right), `u3_custom_3cam`, `u4_driving_mode`,
`u4_driving_mode_alert` (all `.png`). They are offscreen pictures with coloured frames instead of video.

Not checked: a real display (full screen on several monitors, dragging windows), a real camera, the radio button.

### Full suite

Run 1, on 0fed82d, three processes in parallel, 1212 s: 2414 tests, 34 failures and 4 errors (subtests counted) in 33 tests,
1 skipped.

| Tests | Cause | Now |
|---|---|---|
| 9 | stage T: 8 old expectations and one defect: an OpenCV error in the brightness compensation was not handled | fixed |
| 5 | stage U: 2 old expectations and two defects: the robot HUD died with a camera tile; the blur row stayed on screen for SuBSENSE in a new window and its field was disabled while MOG2 ran | fixed |
| 15 | pass alone: ports, timing and load of three parallel processes | see run 2 |
| 2 | `test_journal`, `test_run_files`: they expect no `FRAMEGUARD_RUNS_DIR`, the run had it set | pass without it |
| 2 | `test_udp_s11`, `test_udp_detect_s11`: the run had `PYTHONUTF8=1`, the output of `tasklist` could not be read | pass without it |

Run 2, on 45e7d9e, one process, 2957 s: 2416 tests, 2 failures, 1 skipped. The failures are `test_journal` and
`test_run_files` of the table (`FRAMEGUARD_RUNS_DIR` was set); without it both pass. After run 2 only 447d155 changed code: the
camera window modules were run again, 83 tests, OK. In both runs the process ended with code 127 after the summary; not studied.

`test_link_dead.test_tcp_shows_lost_while_reconnecting` is unstable (1 of 5 runs alone, 3 connects instead of 2); `robot/` and the
test have not changed in S13.

The 9 tests of stage T were red on master from bea1be3 until the merge of stage U: they were not in the targeted runs of T.
The message of cbfa2e2 is wrong where it says that every changed module passed: two blur tests failed until 45e7d9e.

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
- T5: an object ends when nothing is found for 3 s of analysed time or 12 s of real time, when the blob taken for it stands still
  for 2.5 s without a proof, or when its way leads out of the picture.
- T: objects survive a reconnect, an HD/SD switch and an exposure reset; stopping the detector forgets them.
- T8: a threshold set tuned on generated scenes only missed more on real clips (82 instead of 36), so both were used.
- T8: «Simple» stays the default tracker.
- T: early bench runs without a temporary settings folder rewrote the user's generated `SuBSENSE.xml` in the app data folder. The
  app writes that file anew before every start of the model; no setting was lost.
- U1: the label sits in the top right corner (the robot HUD is at the bottom left); it also holds the detector's status line and
  the number of events, which had their own row before.
- U3: saving in «окремі вікна» keeps that layout with the places of the windows instead of turning it into «власна».
- U4: driving mode is the same window with everything else hidden; «окремі вікна» are shown as main + strip there; opening another
  page (a line of «Готовність») leaves it; C works only where the cameras are seen.
- U6: a camera whose stored transport differs keeps it until «Застосувати».
- U8: presets of the chosen algorithm and the hidden blur for SuBSENSE apply to the webcam / file window too.
