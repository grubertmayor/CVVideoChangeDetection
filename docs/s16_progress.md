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
