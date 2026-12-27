# S16: old branch closed, interface, light, small people, edge, stabilisation (branch feature/s16)

Task: `docs/s16-light-edge-ui-prompt.md`. Base: `master` 22c4e45. Order: R → B → L → S → E → N.

## R. The unfinished branch feature/s15-rest

- Merged into feature/s16. The rule «who comes out from behind something is proven by an edge» has its own switch
  `tracker_edge_proof_enabled`, off = the proof of S15.
- `test_the_whole_hand_goes_to_the_track_of_its_larger_part`: with the rule the hand is confirmed on frame 4 (0.19 s, reason
  `motion`) instead of frame 5 (0.25 s, `large`), on the same track. The test now runs to frame 5, demands the confirmation there
  on that track and accepts both reasons.
- 8 rows (26 CDnet clips, 178 day and 203 night events), S15 → S15 with this rule alone; missed / no own alert / false:

| | S15 | with the rule |
|---|---|---|
| SuBSENSE · simple, day | 9 / 46 / 17 | 8 / 44 / 17 |
| SuBSENSE · simple, night | 2 / 92 / 7 | 1 / 90 / 6 |
| SuBSENSE · OC-SORT, day | 9 / 41 / 17 | 8 / 39 / 17 |
| SuBSENSE · OC-SORT, night | 1 / 103 / 4 | 1 / 103 / 4 |
| GSOC · simple, day | 9 / 57 / 37 | 8 / 54 / 37 |
| GSOC · simple, night | 58 / 140 / 2 | 58 / 140 / 2 |
| GSOC · OC-SORT, day | 9 / 58 / 39 | 8 / 56 / 40 |
| GSOC · OC-SORT, night | 57 / 135 / 0 | 57 / 134 / 0 |
| sum | 154 / 672 / 123 | 149 / 660 / 123 |

## B. Interface

- **B1** Detection is switched by one click: `ui/detection_state.py` keeps the wanted state until a frame of the worker confirms
  it, at most 2 s.
- **B2** «Почати запис відео» ↔ «■ Зупинити запис · 02:15». The chip of the top bar never showed a video recording (only the
  ride's CSV): it does now, with the time, also in the driving mode.
- **B3** Which eyes were broken, and why:
  - the output of every tool (`ToolRunner`: the seven robot steps, the check dialog): the tools mask their own lines, so nothing
    was left to reveal. `robot.tool_host` now runs them with `--show-addresses` and sends both kinds (`text`, `real`). The keys
    `--show-addresses` of `onvif_read` and `path_mtu_check` are new. The JSON of `video_link_check` was open with that key: it is
    always masked now, and only its texts, so a number that equals a port stays a number;
  - the first line showed `env:FRAMEGUARD_TOOL_SECRET_1`: an open eye shows the address without its password;
  - the camera list closed its eye each time it was loaded or saved, and with it every other eye went back to «Конфіденційність».
    Only another profile does that now;
  - the profile's eye, the edit dialog's and the arguments of «Сервіс» showed the address before, but «Сервіс» showed a typed
    password too: it is `***` now, editing the rest of the address keeps it, the program still starts with the real one.
- **B4** One event filter on the application (`ui/wheel.py`) passes the wheel over a list, a number, a slider or a row of tabs
  on to the page.
- **B5** «Застосувати зміни» / «Скасувати зміни» in the Детектор tab of the IP window (`ui/waiting_changes.py`). Camera, algorithm,
  processing size, preset, parameters, «Скинути…» and a loaded file wait; one click applies them, with one new model at most.
  Decisions taken alone:
  - the webcam and file window keeps acting at once: it has no such bar and is secondary;
  - «⟵ Старт» asks as well: the tab goes out of sight there too;
  - the alarm's volume and «звук вимкнено» are parameters of the tab, so they wait; the sound test does not;
  - when the profile of the waiting changes was deleted, the question has no «Скасувати»: there is nothing to go back to;
  - presets chosen by a key of the radio or a macro act at once, like every change made elsewhere.
  - Found on the way and repaired: «Скинути параметри» changed the processing size in force while the list went on showing the old one (its
    tooltip promises to leave the size alone).
- **B6** «втрата пакетів · TCP». The state came from a decoder error, a frame PyAV marks as damaged or a hole in the time stamps. Over
  TCP nothing is lost on the way to us, so it says «пошкоджений кадр від камери» for the first two and «затримка потоку» for a hole
  alone (the camera could not send and left frames out). Which of the two it was on 2026-12-26 the recording cannot tell. UDP and
  SRT keep their words.
  `test_tcp_reconnects_with_backoff`: under load a third connection may come before the first two are seen closed. The test accepts
  2 or 3 and checks what matters: a pause of the commands below 0.5 s and no connection left over. The link code is unchanged.

## L. The light switched on or off

`light_switched.py`, `light_switch_guard_enabled` (on; day presets on, night presets off), `light_switch_warmup_s` 0.9 s.
`python -m tools.room_bench --kinds light`: 20 clips made from the user's own pictures, two switches each, a person in 8 of them.

| Simple | false alerts | person found | after, median | background learned anew |
|---|---|---|---|---|
| SuBSENSE, off | 46 | 6 / 8 | 1.12 s | 8 |
| SuBSENSE, on | 0 | 8 / 8 | 1.12 s (0.5–1.5) | 40 = every switch once |
| GSOC, off | 15 | 5 / 8 | 1.25 s | 8 |
| GSOC, on | 0 | 8 / 8 | 1.12 s (0.44–1.62) | 40 |

The 8 restarts without the rule are ExposureGuard's: it answers a light that changes the whole picture alike (the dark room).

26 CDnet clips with the switch on everywhere, SuBSENSE: 35 min by day 0 restarts; 15.7 min by night 7 restarts, all from headlights
(fluidHighway 3, winterStreet 3, bridgeEntry 1). In the first two the limit of 3 in 60 s paused the rule, else there would be more.
That is why the night presets switch it off. `ExposureGuard` itself: 0 restarts by day and by night, headlights do not trigger it.

## S. Small people far away

`small_object_px` «Ловити дрібні об'єкти (від, px)», 25 by default and by day, 0 in the night presets, 0 = S15.
`python -m tools.room_bench --kinds small`: 18 clips, three walkers of the day clips scaled to 12 and 16 px on the recording of his
street, from the edge, from behind the bush, from behind the van. Found, of 9 with 12 px / of 9 with 16 px (Simple = OC-SORT):

| | off | on | after |
|---|---|---|---|
| SuBSENSE | 0 / 0 | 3 / 6 | 1.8 s |
| GSOC | 0 / 6 | 6 / 6 | 1.2 s |

- All that are missed have nothing in the mask: the third walker is 3-4 px wide and is gone after the 5 px opening of the mask,
  with SuBSENSE the second one of 12 px as well. The proof of motion misses nobody who is in the mask.
- 21 minutes of his street without the plate and the clock: 4 → 4 (SuBSENSE), 13 → 13 (GSOC) alerts, both trackers.
- First attempt, the rule as in the task: missed 149 → 144, but false 123 → 180, nearly all GSOC by day (waterfall, fountain,
  boats, wet snow, leaves). 40 px instead of 25: 140 / 154, and nobody of 12 px found with SuBSENSE any more.
- Second attempt: the picture has to be calm, that is one small blob at a time; more of them and none is let in for 2 s. Day rows:
  false 111 → 110, missed 32 → 31. By night GSOC · OC-SORT missed 5 more, so the night presets switch the rule off (SuBSENSE has a
  minimum of 10 px there, the rule would do nothing).
- Limit: two people far away at the same time, each alone, are found as in S15 only.
- The limit of straightness is the present one (0.88-0.92), it is higher than the 0.8 of the task.

## E. The edge of the picture

`edge_entry_enabled` «Ловити об'єкти, що заходять з краю», on. 24 clips of arms from his room (`room_bench --kinds edge`):

| | off | on |
|---|---|---|
| SuBSENSE | 18 / 24 | 22 / 24 |
| GSOC | 17 / 24 | 24 / 24 |

The final code: SuBSENSE 22 / 24 with Simple, 24 / 24 with OC-SORT, GSOC 24 / 24 with both, median 0.31-0.38 s, no other alert.

- Off already 18: the six arms that are in within 0.35 s and all that slide are proven by the usual motion here. The two that stay
  missed (SuBSENSE) begin 3-4 px from the edge in the mask, the rule asks for 2.5.
- First attempt = the prototype: false 123 → 126 on the 26 clips, two of them a narrow reflection in shadow_busStation that was
  14 px deep in one frame and 37 in the next. Second attempt: what goes in faster than 300 px/s (at 320 px) was suddenly there; an arm
  that is in within 0.2 s goes 224. False 123 → 123, missed 148 → 146, no arm lost.
- Limit: a hand that is in within 0.13 s or faster and stands is found as in S15 only.

## Review of the branch (code-review skill), all six repaired in 409ea77

- A password with a «/» in it (`user:pa/ss@host`) was shown in parts by the first line of a tool with the eye open; masked text
  (journal, files) held a part of it before S16 as well. `robot.privacy.redact` hides everything up to the last «@» now.
- The arguments of «Сервіс» lost a password when one of two addresses was deleted or a host was typed anew. A `***` belongs to its
  user and host now; when it cannot be told whose it is, nothing starts and the page says so.
- A video value chosen in Налаштування → Відео was overwritten by a parameter file that waited in the Детектор tab.
- Settings saved from a night preset before S16 did not know the two new rules that are off at night, and got them on: they stay off
  (`params.migrate_night_settings`, also for a loaded file). Not recognised: night values that were changed by hand in the very keys that
  tell night from day; choosing the night preset again sets them.
- S: a small person who has alerted keeps the blob while other small blobs come and go.
- E: «entered» does not prove a way. A hand that comes in where another object was lost within 3 s and stands gets its own alert after
  2.5 s (as with «large»), before it was taken for the old object.

Second review, of the last commits, four findings, repaired in 4658e46:

- While something large hid the scene the stabiliser gave the model the frame without the shift it had held: a jump of 5 px. The proven
  shift stays now.
- An ignore zone had a say in whether a shift is right: water in a zone could move the picture. It is left out.
- A password with a «/» typed in «Сервіс» was not recognised and stood on the command line of the tool. It goes by the environment now.
- Settings with the old daytime defaults of SuBSENSE were taken for the night preset and would have lost the two new rules.

## N. The camera was nudged: `wind_stabilization` works better, but stays off by default

- The benches never used the stabiliser, even with the setting on: `tools.track_bench._process` does now, as the app does.
- First attempt, only switched on: 8 rows missed 146 → 159, false 124 → 117. It moved the picture of cameras that stand: headlights
  pulled the estimate with them (bridgeEntry on 99 % of the frames, up to 24 px; GSOC at night there missed 7 → 15 and 6 → 9).
- Second attempt, `stabilizer.py`: a shift counts only when it brings the picture nearer to the reference than the opposite shift and
  than none; else the last shift that was right stays, or none. 21 of 26 clips are not moved at all now; blizzard and snowFall really shake.

| on the same code | off | on |
|---|---|---|
| 8 rows, missed / no own / false | 146 / 649 / 124 | 144 / 647 / 126 |
| the five clips it moves, five beginnings each, missed / false | 28 / 2 | 24 / 12 |
| street, nudge 4–5 px, 4 shifts × 2 algorithms, false | 54 | 0 |
| 13 px, 2 × 2 | 29 | 0 |
| 26 px, 2 × 2 | 11 | 5 |
| 40 px, above its limit, 2 × 2 | 7 | 5 |
| trees in the wind, 21 minutes of the street: SuBSENSE / GSOC | 4 / 13 | 4 / 13 |

- The false alert more is one place in snowFall (GSOC, both trackers): the trail behind a car. It came in every one of ten runs, so it is
  no chance, and the task says: when the sum of false alerts grows, the default stays off. So it does, in the presets as well.
  **For a camera that can be pushed or shakes the switch is worth turning on.**
- Cost on this PC: 4 ms (p95 5.8) for a camera that stands, 5 ms (p95 8) while it shakes; before 4 (5.8) and 4.3 (6.4). The task's goal of
  3 ms is not reached, it was not reached before either.
- After a shift of 26 px and more the false alerts lie in the strip beyond the old edge of the picture that nobody sees.
- The five clips, the nudges and the trees were measured again after the second review (24 / 11 before, the others the same). The 8 rows
  with it on were not: 20 of 3500 frames at most differ from before, by 3 px at most.

## Everything together

8 rows (26 CDnet clips, 178 events by day, 203 by night), missed / no own alert / false, defaults and presets of the final code:

| | S15 | S16 | S16, stabilisation on |
|---|---|---|---|
| SuBSENSE · Simple, day | 9 / 46 / 17 | 7 / 44 / 16 | 7 / 44 / 16 |
| SuBSENSE · Simple, night | 2 / 92 / 7 | 1 / 90 / 6 | 1 / 90 / 6 |
| SuBSENSE · OC-SORT, day | 9 / 41 / 17 | 6 / 38 / 18 | 6 / 38 / 18 |
| SuBSENSE · OC-SORT, night | 1 / 103 / 4 | 1 / 103 / 4 | 1 / 103 / 4 |
| GSOC · Simple, day | 9 / 57 / 37 | 8 / 48 / 38 | 7 / 47 / 39 |
| GSOC · Simple, night | 58 / 140 / 2 | 58 / 139 / 2 | 58 / 139 / 2 |
| GSOC · OC-SORT, day | 9 / 58 / 39 | 8 / 54 / 40 | 7 / 53 / 41 |
| GSOC · OC-SORT, night | 57 / 135 / 0 | 57 / 133 / 0 | 57 / 133 / 0 |
| sum | 154 / 672 / 123 | 146 / 649 / 124 | 144 / 647 / 126 |

- R, the edge-proof rule with everything else on: off 149 / 662 / 124, on 146 / 652 / 124. It stays on.
- `obvious_bench`, 56 hands: 56 / 56 in all four pairs, median 0.31 s, as S15 on the same masks. 24 synthetic light changes, alerts S15 → S16:
  SuBSENSE 56 → 57 and 66 → 68, GSOC 17 → 18 and 24 → 28, nearly all in the clips with the shade of leaves.
- `session_bench`, 33 clips of S15 on the same masks: no hand and no person lost, frames with a false box within 0.5 % of S15 everywhere.
- Speed of the whole detector with the real model, 15 fps, one process on the idle PC, p95 in ms, two runs each:

| clip | SuBSENSE S15 | S16 | GSOC S15 | S16 |
|---|---|---|---|---|
| baseline_highway | 38.9, 40.5 | 38.7, 40.1 | 24.8, 24.7 | 24.2, 24.2 |
| dynamicBackground_fall | 35.4, 35.7 | 35.5, 35.4 | 28.6, 28.7 | 30.8, 31.9 |
| shadow_backdoor | 40.6, 40.3 | 40.0, 40.1 | 30.7, 29.5 | 29.7, 30.0 |
| nightVideos_fluidHighway | 47.9, 48.5 | 46.5, 47.3 | 35.5, 35.1 | 33.0, 34.1 |

  SuBSENSE is below its limit of 50. GSOC by day misses the target of 30 by up to 2 ms in the waterfall, the hard limit of 40 holds. The
  new rules together cost less than the difference between two runs; the stabiliser adds 2–4 ms where it is on.

## The full run

One run of 254 modules, a process each: 2718 tests in 69 min on 0e59f1c. Seven modules were not clean:

| module | what it was | what was done |
|---|---|---|
| test_subsense_cleanup, 1 test | an OpenCV error in the light rule left `process_frame` (fault of S16) | caught, logged, the frame goes on |
| test_min_area_units, 1 test, both trackers | at 160 px the small-people limit let in specks of 6 px (fault of S16) | the limit is not scaled down below 320 px |
| test_s13_gst_decoder, 1 test | red now and then, on the code of S15 too: the bench counted its own colour conversion | measured at the end of the decoder, 10 of 10 |
| test_link_sources, 1 test | red in 8 of 34 runs here and 2 of 20 with the code of S15: with its fixed seed the first three packets to the robot are lost, the first heartbeat comes after 3, 4 or 6 s and the test waited 5 | it waits up to 15 s, the loss it demands is the same; 40 of 40 |
| test_u3_review_fixes, test_ui_journal, test_ui_settings_pages | every test OK, then the process died while it closed | repaired after the merge, see below |

- After the repairs 91 modules ran again: the red ones and all that use a changed file. Every test was green, but test_s16_eyes,
  test_ui_journal and test_ui_settings_pages still ended with an error code, and S16 was merged (839970f) with that. It should not have been.
- **The crash at the end** (branch fix/s16-exit-crash): windows that a test left alive lived until Python closed, and PySide destroyed them in
  the order of a hash table: 0xc0000005 or 0xc0000409 after «OK», with the code of S15 as well. `tests/__init__.py` now ends Qt in order:
  it waits for the GStreamer probe, frees the windows, then the application. `tests/test_s16_qt_end.py` was red before.
  The program itself is not concerned: started and closed after 0.1, 0.6 and 4 s it ended with code 0 in 18 of 18 runs.

| clean ends | before | after |
|---|---|---|
| test_u3_review_fixes | 0 / 5 | 12 / 12 |
| test_ui_settings_pages | 1 / 5 | 12 / 12 |
| test_s16_eyes | 0 / 5 | 12 / 12 |
| test_ui_journal | 5 / 8 | 12 / 12 |
| test_ui_robot_pages (now and then) | 5 / 5 | 12 / 12 |

- With it all 105 modules that open windows ran once: 1249 tests, every process ended with code 0. The full run was not repeated.
