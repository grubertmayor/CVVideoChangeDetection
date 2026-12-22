# S11 (continued) — Fix round after the first real-robot session: Codex

This prompt replaces `docs/robot-s11-fix-round-prompt.md` for all remaining work. Do not execute the old one.
Read this whole file, then §2, then do only what the user names (P0 and B1–B5 are
done; next is **B6**, then C). Work autonomously. The owner's decisions are already made in
§4; ask only when something is truly blocked, and list in the report every default you had to choose yourself.

## 1. Current state (P0 and B1–B5 done, checked in the repository at `c6bb3e8`)

Branch `feature/robot-control`. S10 ended at `f9eea9d`. Another agent then finished group A and C1:

| Item | Commit |
|---|---|
| A1 DISARM intent survives link loss | `fb305d3` |
| A2 one journal summary per LOST episode | `6d5a904` |
| C1 PyAV black screen | `1ef0914` |
| A3 readiness after reconnect | `b469ff6` |
| A4 partial parameter read | `cf3ab08` |
| A5 run lock by robot identity | `21c77b8` |
| P0.1 progress table | `78f66fb` |
| P0.2 run lock uses the board uid | `4ff9476` |
| B1 / B2 / B3 / B4 / B5 | `20d6107` / `f87b7b8` / `092b83e` / `176eda9` / `c6bb3e8` |

- **Do not redo A1–A5, C1, P0 and B1–B5.** Change their code only for B6 or a regression, and then with a test.
- **Baseline (at `c6bb3e8`, already measured, do not repeat):** 2123 tests, 2115 s. Its 14 real failures were test stands,
  fixed afterwards and green alone (19/19). Known and not yours: `test_head_defaults_cover_every_spec_of_the_committed_params`,
  `test_no_tracked_file_carries_a_stream_token`, `test_simulator_run_folders_are_ignored` (Git in a child process misses
  `GIT_CONFIG_VALUE_0`), and tests that depend on timing and pass alone: `test_25_hz_with_a_python_thread_busy`,
  `test_add_list_show_rename_remove`, `test_ride_record_starts_and_stops_from_the_window` (fails about 1 in 3 on a slow PC,
  before group B too). The exit code 0xC0000409 after the summary is known: do not investigate it.
- The heading «S11 fix round» already exists in `docs/ui_progress.md`: append rows to its table.

**Order: B6 → C → D → E.**

## 2. Onboarding

1. Read `CLAUDE.md` completely; it is binding for you too (there may also be an `AGENTS.md` that points to it). Where
   this prompt differs, **this prompt wins**. The differences: the full suite runs at group boundaries, not after every
   item; test-first applies to behaviour changes only (§3). If a rule names a skill you do not have (`tdd`,
   `code-review`), do the same work by hand.
2. Read `docs/ui_guide.md`, `docs/ui_progress.md`, `docs/robot_contract.md`, `docs/weak_link_setup.md`,
   `docs/robot_aux.md`, then `git log --oneline -15` and `git status --short`. If HEAD is newer than `c6bb3e8`, read
   those commits first.
3. Do not run a baseline: use the one in §1. The test budget is in §3.

**Project.** Frameguard is a Windows PySide6 app: RTSP change detection (pybgs) plus teleoperation of MAVLink robots
(tested on hardware: ArduPilot Rover) with a RadioMaster TX12 over a weak link.
- `app.py`, `ui/`: the window. `ui/coverage.py` maps every console option to a UI place; a test keeps it at 100 %.
- `robot/`: core without Qt. Teleop runs in a separate process because pybgs holds the GIL.
- `tools/`: console programs. `tests/`: unittest, `WatchdogTestCase`.

### Working in Codex on Windows

- Talk to the user in **Ukrainian**. Code, comments and commits are English. **Every UI text is Ukrainian.**
- Edit files with your patch/edit tool, not with PowerShell strings. In a double-quoted PowerShell string a backtick is
  an escape character: `` `np. `` became a line break + `p.` and broke the C1 row in `docs/ui_progress.md`.
- Files and commit messages are UTF-8 **without BOM**. Windows PowerShell 5 `Out-File`/`Set-Content -Encoding utf8`
  adds one. Write the message to a temporary file outside the repository with your edit tool and use `git commit -F`.
- Start the full suite so that a command timeout cannot kill it: in the background, output to a log file outside the
  repository, then read the log.
- If the sandbox blocks `git commit`, `git push`, a local socket or a child process, request approval. Do not work
  around it and do not report such a failure as a code failure.
- Work alone in this folder: one item at a time, no parallel agents editing the same tree.

### Hard rules

**No live hardware.** The PC can reach real robots, relays and cameras, and one wrong probe cut off a robot for 7–19
minutes. Never connect to them. Never run autodetect, `mav_probe`, `robot_profile add`, `robot_setup` or teleop with
the user's saved profiles or addresses. Use `tools/fake_robot.py`, the B4 relay, local RTSP stands (`tools/sim`) or
SITL. Hardware checks go into the list for the user (§6).

**The user's settings are untouched.** For tests and manual runs set temporary folders:
`FRAMEGUARD_SETTINGS_FILE`, `FRAMEGUARD_ROBOT_SETTINGS_DIR`, `FRAMEGUARD_APP_DATA_DIR`; for manual runs also
`FRAMEGUARD_RUNS_DIR` (do not set that one for the test suite: `test_journal` checks the default folder).

**Safety behaviour (do not change).**
- Link loss (LOST = 3 s of total silence): the robot stops and is **not** disarmed. When the link returns it obeys the
  sticks at once.
- While the robot may be armed, teleop never goes silent; it sends neutral.
- DISARM is repeated until confirmed. ARM is sent only on a live link and is never repeated or sent later.
- Robot parameters are written only after the user types «так».
- Run lock: another program driving the same robot gives a warning confirmed with «так», not a block. (A busy UDP port
  is different: see DEC2 in §4.)
- If a test of one of these rules goes red and you cannot fix it inside the item, stop and ask.

**Privacy and git.**
- Secrets never go on a child-process command line (`env:FRAMEGUARD_TOOL_SECRET_n` exists). Never commit secrets or
  real addresses.
- Stage by explicit path only. Leave alone every untracked file you did not create, and the user-owned files listed in
  `CLAUDE.md`.

**Product decisions (do not revert).** RTSP TCP/UDP is chosen by the user, never switched automatically. Robot control
exists only in IP-camera mode. The detector uses the stream that is shown and never opens its own. One ride = one MKV
of what the operator sees. No darkening of the picture on packet loss.

## 3. How to work

- One commit per item (Conventional Commits, ≤ 72 characters in the subject), targeted tests, push.
- Behaviour change: write the test first and see it fail on the old code. Docs, measurements and visual items: record
  numbers or a screenshot instead.
- **Test budget (binding, wins over `CLAUDE.md`).**
  - After an item: only its own test files and those that cover the changed modules, aiming at ≤ 5 minutes.
  - The full suite: **once per group**, after the last item and your own review. None for docs-only changes.
  - Before that run check the CPU load. If other programs keep it above about 50 %, ask the user to close them and wait;
    do not start.
  - Tests that fail in it: rerun **only those**, alone. Pass alone → list them as unstable under load and finish. Still
    failing → check the same tests at the group's starting commit. Failed there too → old problem, report it. New → fix
    it, rerun these tests and the item's tests.
  - A second full run only if the first was cut off by the watchdog, or if fixing a regression changed shared code
    (`robot/link.py`, `app.py`, `robot/settings.py`). **Never a third**: stop and report what is known.
  - A completely green full run is not required. Old unstable tests belong to E8, not to your group.
- The hash of an item goes into the progress table in the **next** commit, from `git log -1 --format=%h`. Do not amend a
  commit whose hash is recorded or pushed.
- New or changed settings follow the parameter policy ([NEW], [ПРИПУЩЕННЯ], Ukrainian tooltip with range and default).
  Old settings must load. Regenerate the table in `docs/ui_guide.md` with `python -m ui.coverage`.
- Screenshots: `docs/ui_screens/S11_*.png` (offscreen render is fine; no real addresses in them).
- Reuse the code named in each item. Line numbers are from `21c77b8` and may shift. If the code contradicts this
  prompt, trust the code, take the smallest change that reaches the stated goal, and report it.
- Short on context or time: stop at a group boundary, commit, write the report.

## 4. Decisions (made; do not re-open)

- **DEC1. Relay.** See the sending rule in B1. Two ground stations at once through a last-sender relay are not supported.
- **DEC2. Busy local UDP port.** The program or tool says who holds the port and stops. No other port is taken silently.
- **DEC3. Profile file.** Format version 2; version 1 is read and converted.
- **DEC4. Ports.** Remote hosts and their ports are always masked. The public default `14550` is shown when it stands
  alone (a local port). Any other local port is masked, like addresses, until «око».
- **DEC5. RTSP open timeout.** One setting, default 10 s; a saved value of exactly 5.0 (the old default) becomes 10 once.
- **DEC6. «Без робота»** is a normal profile without a connection, in the same store and with the same camera editor.
- **DEC7. R key.** `R` stays with ROI; «Готовність» moves to `G`.

## 5. Tasks

### Group B — connection model like QGroundControl (the main item)

Goal: the user types a robot IP, a server IP or nothing, and the program connects without a client/listen choice and
without taking the stream away while it is already arriving.

Background: the robot is behind a WireGuard server with a MAVLink relay. The relay sends telemetry **to the last
address:port that sent it a packet**. Our autodetect sent a HEARTBEAT from an ephemeral port; the relay switched to
that port, and after the probe nothing reached 14550, neither for us nor for QGroundControl. Telemetry may come from
another address (the robot's tunnel address) than the one typed.

**B1. One UDP link type, `udp`.** Fields: local port (default 14550) and one **optional** remote host + port. No list
of remotes. Build it inside `_Udp` (`robot/link.py:380`), which already binds a local port, receives from any source,
replies to the last sender and reports a busy port (`busy_text` → `port_holder`). Not a second transport class.

Sending rule, always from the bound local port:
1. *Source* = the address the selected vehicle's packets come from. A packet from another sysid, a GCS or garbage never
   changes it. For a change of source see B6.1.
2. Control, commands, parameters: to exactly **one** address: the source, or the configured remote while no source is
   known. Never to both (it would deliver ARM/DISARM and MANUAL_CONTROL twice).
3. While vehicle packets arrive, nothing goes to the configured remote unless it is the source.
4. If no vehicle packet arrived for `lost_after_s` (at start or after LOST) and a remote is configured, our **GCS
   HEARTBEAT** goes to the remote as well, at its normal rate, until packets arrive. This may take a relay back from
   another client. That is intended: the operator who is driving must regain control.
5. During LOST the neutral/control packets keep going to the last known source.

On Windows set `SO_EXCLUSIVEADDRUSE` before `bind`, so that a program started later cannot share the port through
`SO_REUSEADDR`; test it. TCP and serial stay as they are. Update the hints in `HINTS`, `_update_hint`, `_source_text`.

Tests: rules 1–5 each; the number of ARM/DISARM received by fake_robot is not doubled; a busy port gives the holder's
name and no other port is bound.

**B2. Profiles, CLI, migration.**
- `LinkSettings.transport` gains `udp`. The old values `udp_client` / `udp_listen` stay valid **inside**
  `LinkSettings` with today's behaviour, because about 40 test files and the simulators use them. Profiles, the CLI
  parser, autodetect and the UI never produce them any more; the only exception is the built-in loopback profile `sim`
  (`ui/settings_pages.py:51`), which keeps its ephemeral port.
- Mapping (in `parse_connection` / `resolve`, no second parser): `udp_listen HOST PORT`, `udpin:`, `udp:[HOST:]PORT` →
  local PORT, no remote; `udp_client HOST PORT`, `udpout:HOST:PORT` → local 14550, remote HOST:PORT. A specific local
  bind address, if given, is kept. New explicit forms: `udp LOCAL_PORT` and `udp LOCAL_PORT HOST PORT`. `HOST:PORT`
  means the same as `HOST PORT` (autodetect).
- `RobotProfile` keeps `transport`, `host`, `port` (= remote; empty for none) and gains `local_port`. Update `find()`
  (it must compare the local port too), `export`/import, the run-lock connection key, `privacy.register`.
- `FORMAT_VERSION = 2`; read 1 and 2, convert in memory without asking anything and without checking whether the port
  is free. Before the first version-2 write copy the file to `robot_profiles.json.v1-backup` (never overwrite an
  existing backup). Today another version gives an empty store: a version-1 file must not hit that path.
- `robot_profile add NAME` without an address = `udp 14550`.

Tests: a version-1 file with every transport, cameras, control, macros → nothing lost, backup made, second load
stable; every CLI form above; `rename` and `export` of a `udp` profile.

**B3. Autodetect.** Input: address + port, port only, nothing, or serial (serial detection stays as it is).
- First only **listen** on the local port and on `listen_ports` (the setting stays) for `lost_after_s`. A vehicle
  heard → `udp` on that port; do not send anything to the typed address.
- Only if nothing arrives: HEARTBEAT to the typed address **from the profile's local port**, never from an ephemeral
  one. TCP to the typed address may be tried in parallel from the start.
- Port only = listen on that local port. Nothing = 14550.
- UDP and TCP both answer → UDP. Remove `PRIORITY` for network methods, `_why_chosen` and the client/listen wording
  (also in the `settle_s` tooltip).
- Local port busy: report the holder, still try TCP.
- The profile is saved with the typed address as remote even if the packets come from elsewhere. The existing
  «дані приходять не з введеної адреси…» note stays an information line in the result table.
- The total time must still fit a slow link: measure it and change `timeout_s` only with numbers.

**B4. Relay bench.** Extend `tools/sim/lossy_relay.py` (it already forwards to the last sender): add an initial client
target and a counter of target switches. Tests, using 127.0.0.1 and 127.0.0.2 where two addresses are needed:
- the stream already arrives on our port → detection and connection cause **0** target switches;
- the relay points to another client's port and nothing reaches us → our HEARTBEAT brings the stream to our local
  port; after our program exits the relay still points to that port, not to an ephemeral one;
- another client takes the relay while we drive → LOST, then recovery by rule 4, no duplicated commands;
- telemetry comes from another address than the typed one → connected, commands go to the source.
Update `tools/sim/detect_check.py:116` (it expects `udp_listen`).

**B5. Connection form.** «Тип»: «UDP» / «TCP» / «COM-порт». UDP: «Порт на цьому ПК», «Адреса робота або сервера
(необов'язково)», «Порт адреси». TCP: «Адреса», «Порт». COM: «Порт», «Швидкість». Only the chosen type's fields are
visible. Save through the same code path as the `robot_profile` tool. Update `docs/ui_guide.md` and
`docs/weak_link_setup.md` with three cases: the robot sends to the PC; the robot waits to be contacted; a relay server.
In the relay case recommend a fixed client address in the relay's own configuration: that is the real cure, and this
group only makes the program robust without it.

**B6. Two defects found in the review of B1–B5 (safety; do this first, one commit each).**

*B6.1 Control can move to another robot.* Reproduced with two `fake_robot`s, both sysid 1, both pushing to one local
port. Robot A is armed and driving; A is silent for 1.6 s; `_Udp.accept_vehicle` takes B as the new source after 1 s.
Result: A gets 0 control packets per second after it returns, B gets 25 with the operator's throttle; SF → DISARM goes
to B, the program shows "disarmed", **A stays armed**. LOST is never reached, so `reconfirm()` does not run either.
The 1 s rule in B1 was wrong. New rule, replacing the last sentence of sending rule 1:
- A new address with the target's sysid/compid is only a *candidate*. Control, commands, DISARM and parameters keep
  going to the current source, also during LOST. The candidate's packets do not update the vehicle state, HEARTBEAT age,
  armed flag, loss or acknowledgements of the current robot.
- When the current source has been silent for more than 1 s, ask the candidate for AUTOPILOT_VERSION (rate-limited, only
  to the candidate) and compare the board uid with the uid of the robot being driven. Same uid → switch. Another uid →
  never switch in this session; one journal warning: «На цьому порту є інший робот з таким самим sysid».
- No uid on either side → never switch while the robot may be armed. Otherwise switch only after LOST, treated as a new
  robot: neutral, configuration read again, a new ARM required.
- If the current source speaks again before the switch, nothing changes.
- The first source of a session is taken as today. The answer must come from the candidate's own address.
- Keep the link thread free of blocking waits. Keep the A1 rule: DISARM repeats until **this** robot confirms.
Tests, at `TeleopTool` level: the scenario above with a gap of 1.6 s and with LOST (B gets 0 control and 0 DISARM, A gets
control again, SF → DISARM disarms A); the same robot returning from another address with the same uid → control resumes,
report the added delay; no uid; the B4 relay tests stay green.

*B6.2 MAVLink messages split between UDP datagrams are lost.* `_parse` in `robot/link.py` creates a new parser for every
datagram, and so does `_Frames.feed(datagram=True)` in `robot/autodetect.py`. Serial-to-UDP bridges and routers cut the
stream at arbitrary bytes. Measured, 246 messages sent: in 64-byte pieces 243 heard before group B, **140** now; in
256-byte pieces 239 before, 215 now. Use one parser per source address (bounded number, dropped when a source is silent
for a long time), so that senders still cannot mix. Tests: whole datagrams, 64- and 256-byte pieces (no more than the
first incomplete message lost), two senders interleaved, a malformed datagram does not break the next ones.

B6 changes `robot/link.py`: after both commits run the targeted robot tests, then **one** full suite. Stop and report.

### Group C — video

**C2. Slow first connect.** The camera's first open took 7.2 s and failed with the 5 s timeout. Apply DEC5 to
`rtsp_open_timeout_s` (`params.py:230`, fallback in `app.py:665`, test in `tests/test_rtsp.py`). `video_link_check`
hard-codes 5.0 (`pyav_options`, `run_pyav`): use the same setting. Show «підключаюсь… спроба N» through the status texts
that already exist.

**C3. Right-click on a camera: TCP ↔ UDP** for that camera, saved in the profile, next to HD/SD
(`ui/camera_layout.py`, `menu_for`). Hidden for SRT cameras. Reconnect only that camera.

**C4. `video_link_check` on a real camera.** Without the bench clock it printed «розмазаних 0» and «затримка н/д» while
the console showed many H.264 errors. `decode_error` is counted in `run_pyav`, but the default analysis uses
`decode=False` and `run_app` returns no decoder counts. Count decoder errors during the app run for backends where they
can be captured. Print a separate line «помилок декодування N»; where something cannot be measured, print «не вимірюється
(не тестова камера)». UDP with decoder errors or a freeze > 1 s → the advice «на цьому каналі краще TCP». Advice only:
never switch.

**C5. Recording: measure first.** `ui/recording.py` already writes real timestamps (ms, from the clock), so a 7 fps file
should play at the right speed. (a) Record 60 s under the U10 load (3 cameras, SuBSENSE 320, HUD, recording:
`docs/ui_progress.md`, «U10 send period») and compare the duration in the file with the wall clock; tolerance 2 %. Fix
only if it is off. (b) Find what limits 15 fps (timer starvation, render, encoder) and try cheap fixes on the GUI side.
`QWidget.render` cannot run outside the GUI thread, and a separate recorder process is **out of scope**. If 15 fps is
not reached, report the numbers and options.

**C6. Detector under full load: measure first.** `LatestFrameReader` and the adaptive stride (`analysis_max_stride`)
already skip frames; do not build another mechanism. Measure p95 of SuBSENSE 320, SuBSENSE 640 and GSOC under the U10
load. The budget in `CLAUDE.md` (SuBSENSE 50 ms) is exceeded today (68.7 ms). Show where the time goes, confirm that no
queue grows, fix a clear defect if you find one. Do not change detection parameters or accuracy; if the budget is still
exceeded, report options.

**C7. HD ↔ SD must not stretch the picture.** Letterboxing exists (`_image_geometry`). Reproduce first with 1280×720 →
704×576 and → 640×360. Suspects: a stale `_source_size`, or an SD stream with non-square pixels (the sample aspect
ratio is ignored). Fix the cause; if nothing reproduces, keep the test and say so.

**C8. GStreamer colour range.** `gst_capture.py:564` uses `VideoColorRange._0_255`, which does not exist in the
installed PyGObject; the exception also throws away the BT.709 matrix. Compare by integer value (0–255 is 1 in GStreamer;
check it in this version), read range and matrix independently, log once per stream. Test full and limited range.

**C9. Alarm sound** (`alarm.py`). QtMultimedia's DLL is missing, winsound is used. Choose the backend once, log the
choice once, no error on each alarm. No new packages. Whether it is audible is checked by the user (§6).

### Group D — privacy

**D1. Mask where text leaves the program.** Cause of the leak: `robot/tool_host.py` passes `say`/`ask` through
`privacy.redact` (credentials only) and `ui/tool_runner.py` shows these events without `privacy.mask`; only non-JSON
lines are masked. Mask every `say`, `ask` and plain line in the runner, honouring «око», and register the hosts and
ports typed in the form before the start (this catches single-label host names). Check the other exits: journal, CSV,
log files, `MaskedHandler`, status texts. `rtsp_check` is in Налаштування → Перевірка відео, not in Сервіс.
Tests: one per exit with documentation addresses (203.0.113.x), plus one end-to-end run of `rtsp_check` against a closed
local port. Do not run `robot_deps` (pip install) or `sim_rover` (.bat).

**D2. One rule.** Refine `robot/privacy.mask`; do not write a second masker. The `CREDENTIALS` expression is what turns
`[ WARN:0@8.0]` into `[ ***@8.0]`. Register `listen_ports` and local ports so 14551 is covered. Keep today's mask format.

| Input | Expected |
|---|---|
| `[ WARN:0@8.0]`, `16:20:14` | unchanged |
| `0.0.0.0:14550`, `127.0.0.1:14560`, `localhost` | unchanged |
| `порт 14550` | unchanged |
| `порт 14551`, a local port 15000 | port masked |
| `203.0.113.7:14550`, `rtsp://203.0.113.7:554/x` | host and port masked |
| `rtsp://user:pass@203.0.113.7/x` | credentials and host masked, also with «око» for the credentials |

Masking an already masked text changes nothing.

**D3. Arguments field in Сервіс.** While masked it is read-only; «око» shows the real text and allows editing. The child
process always gets the real text, never the masked one. Reuse the existing «око» pattern (`ui/robot_pages.py`,
`PrivacyPage`).

### Group E — interface (the user's review of the real window)

Order: E1, E2, E3, E5, E7, E8, E6, E4. E6 and E4 are the largest; it is fine to stop before E6 or before E4 with a green
suite and a report.

**E1. Profiles.** «Додати профіль» → «Створити профіль». Add «Редагувати профіль»: one form with name, connection (B5),
sysid, note and cameras. Renaming happens there, keeps the wheel mapping and updates `ui/last_profile`. Remove the
button «Перейменувати» (the console command stays; update coverage).

**E2. Top bar.** No profile dropdown. A read-only label with the robot of the session («без робота» if none); a click
opens Робот → Профіль, the only place where a profile is chosen.

**E3. Checkboxes** are black on a dark background. The stylesheet (`app.py`, near line 6463) has no
`QCheckBox::indicator` rule. Unchecked, checked and disabled must differ clearly, in tables and lists too. Screenshot.

**E5. Defaults.** Wherever the window shows «типово», show the concrete value + «(за замовчуванням)»: «25 Гц (за
замовчуванням)». This includes argparse help (`ArgForm` shows it) and `docs/ui_guide.md`. Generate it in one place where
possible. Leave «типово» where it means "usually", not a default.

**E7. Clipped text.** Top-bar chips and readiness lines overlap or are cut. Wrap, or elide with a tooltip. Automatic
check at 1280 px with long texts: chip rectangles do not intersect.

**E8. Leftovers.**
- DEC7: move «Готовність» to `G` (`ui/robot_control.py:44`). First check that `G` is free and that a user binding on it is
  not overridden silently. Update coverage and tooltips.
- Joystick action latency: up to 100 ms today, target ≤ 50 ms p95. Measure from the change in `FileJoystickSource` to
  the action in the window process, ≥ 100 presses, before and after.
- Flaky `test_link_impairment_s7`, `test_link_dead`: find the cause; done = 10 green runs in a row each, assertions not
  weakened.
- `ui/action_bindings.py:245`: disconnect `captured` only if it was connected.

**E6. Cameras live only in the robot profile.** Remove Налаштування → Камери. Editing (name, HD/SD URL, role, transport,
password) is in Робот → Профіль → камери, for «без робота» too (DEC6). Move the cameras stored today outside profiles
into the «без робота» profile once, without loss, passwords still DPAPI-encrypted. Налаштування → Відео keeps only
stream/processing options and gets «Застосувати»: it applies them to all cameras and both streams of the current
profile, lists what was applied, and never touches per-camera fields (URL, role, transport, password). Reconnect only
cameras whose stream options changed. Update coverage (`--transport`, `--sub-url`, `robot_profile`).

**E4. Step-by-step forms.** Scope: the pages «Схема коліс», «Функції і кнопки», «Безпека обриву», «Зв'язок». Other pages:
list what you would change, do not change them.
- «Схема коліс»: 1) спосіб: «З параметрів робота» / «Вручну» / «Перевірка на підставці»; 2) схема: «Газ + кермо» /
  «Танк (лівий + правий)»; 3) підсумок and «Зберегти». Only the fields of the chosen branch are visible. From
  parameters: candidates with «Прийняти». Manual: a real form, no raw «Параметри інструмента» field.
- «Функції і кнопки», «Безпека обриву»: a field appears only after the choice it depends on.
- «Зв'язок»: «Знайти робота» shows the B3 result as a table: варіант, відповідь, робот, RTT, пояснення.
- Every action still goes through the same tool code; the «так» confirmations stay.

Out of scope for the whole round: a built-in MAVLink forwarder for QGroundControl, a separate recorder process, learning
the mapping from another program, changing FS_ACTION automatically, GStreamer/SRT work beyond C3 and C8.

## 6. Report (Ukrainian, plain text)

1. Per item: commit, tests red before / green after, what changed, what you decided yourself.
2. Numbers before/after: B3 detection time; B4 target switches; C2; C5 duration, fps, CPU; C6 p95; E8 latency and the
   10-run results.
3. New or changed settings with tooltips; list of screenshot files.
4. Full suite: result and time against the baseline in §1, the number of full runs started and why; `git status --short`.
5. Not done, not reproduced, not checked on hardware.
6. A step-by-step checklist for the user, robot on a stand first: connection to bucefal2 through the relay with
   QGroundControl closed; DISARM during a link loss; a clear message when QGroundControl holds 14550; the slow camera;
   TCP/UDP by right-click; whether the alarm is audible; playback speed of a recorded ride.
