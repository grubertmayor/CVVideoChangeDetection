# S11 — Fix round after the first real-robot session (Frameguard)

You are joining an existing project mid-way. Read this whole prompt first, then the onboarding files listed in §1,
then start with §4. Work autonomously: ask the user only when a decision is truly blocked; otherwise follow the
defaults written here and state in the report which ones you used.

---

## 0. Who is who

- The user is the project owner. Talk to the user (questions, progress, report) in **Ukrainian**. Code, comments,
  commit messages and this prompt stay in English. **Every UI text is Ukrainian.**
- Previous stages (S0–S10) were implemented by another coding agent; its reports are in git history and in
  `docs/ui_progress.md`. You continue on the same branch with the same rules.

## 1. Onboarding (do this before any change)

1. Read `CLAUDE.md` completely. It is binding: environment, test command, git rules, parameter policy, product
   decisions, report format. If a rule there mentions a skill you do not have (`tdd`, `code-review`), do the same
   work by hand: write the failing test first; review your own diff before each commit.
2. Read `docs/ui_guide.md` (the interface and the console→UI table), `docs/ui_progress.md`, `docs/robot_contract.md`,
   `docs/weak_link_setup.md`, `docs/robot_aux.md`.
3. `git log --oneline -30` on `feature/robot-control`. Latest known commit: `f9eea9d` (S10 U10).
4. Run the full suite once to get the baseline (≈30 min, 4-core PC). Known: 3 tests need git and fail only outside
   the repository (`test_presets DefaultsAtCommit`, `test_rtsp_check NoSecretsInRepo`, `test_sim_scripts ignored`);
   2 are flaky (`test_link_impairment_s7`, `test_link_dead`). Write the baseline into the report.

### Project in one paragraph

Frameguard (repo `CVVideoChangeDetection`) is a Windows PySide6 app: real-time RTSP change detection (pybgs
SuBSENSE/GSOC/MOG2) **plus** teleoperation of any MAVLink robot (ArduPilot Rover first) with a RadioMaster TX12 over a
weak link (WireGuard/Tailscale tunnels). Layout: `app.py` + `ui/` (window, tabs Керування / Робот / Детектор /
Налаштування / Журнал), `robot/` (Qt-free core: `link.py`, `autodetect.py`, `robot_profiles.py`, `teleop.py`,
`teleop_process.py` — teleop runs as a **separate process** because pybgs holds the GIL; `readiness.py`,
`run_lock.py`, `privacy.py`, `streams.py`, `vehicle_config.py`), `tools/` (console programs, each is also reachable
from the window; `ui/coverage.py` keeps the console→UI table at 100 % and a test enforces it), `pyav_capture.py`
(main video capture), `tests/` (unittest, `WatchdogTestCase`).

### Rules that must never be broken (summary; CLAUDE.md has the rest)

Safety:
- Link loss = robot **stops but is not disarmed**; when the link returns it obeys the sticks at once. LOST = 3 s of
  total silence.
- While the robot may be armed, teleop **never goes silent**: it sends neutral instead (S9.0).
- Robot parameters are written **only after the user types «так»**, never automatically.
- One program per robot on one PC (`robot/run_lock.py`): a warning with «так», never a hard block.

Privacy (user's words: IPs and ports must not appear in journals or on screen; the program still binds to them):
- Addresses/ports are masked in journals, logs, CSV, tool output and UI; an «око» button reveals them on screen only.
- Camera passwords are encrypted with DPAPI. Secrets never go on a child-process command line (use
  `env:FRAMEGUARD_TOOL_SECRET_n`, already implemented).
- Never commit secrets. User-owned files are never staged or modified: `readme.md`, `bgslibrary`,
  `frameguard_params2.json` (+ the others listed in CLAUDE.md). Untracked user files in the tree (`bucefal_try*.csv`,
  `docs/*.pdf`) — leave them alone. Do not write into the user's real settings while testing (S10 did it once:
  `ui/last_profile` was overwritten). Use a temporary settings dir in tests and manual runs.

Product decisions already taken (do not revert):
- Robot control only in IP-camera mode; robot setup is the «Робот» tab; control params saved per profile.
- RTSP transport TCP/UDP is chosen by the user, **no automatic fallback** (CLAUDE.md); a hint is fine.
- Detector works on the stream that is shown; never opens its own stream.
- Video recording: optional, 1 ride = 1 MKV/H.264 file, app-rendered (what the operator sees).
- No darkening of the picture on packet loss; small corner text only.
- Developer tools stay console-only; sim/test tools are in Налаштування → Сервіс.

## 2. What happened (evidence for this round)

Real hardware session 2026-12-20: robot «bucefal2» — ArduRover 4.6.2, skid steer (SERVO1 ThrottleRight,
SERVO2 ThrottleLeft, RC10 pass-through on output 9), controlled with MANUAL_CONTROL; reached over **WireGuard through a
server that runs a MAVLink relay**. The relay sends telemetry **to the last address:port that sent it a packet**. The
robot normally arrives on the PC's UDP 14550. QGroundControl works with it. Cameras: RTSP H.264 1280×720, 16 fps;
the camera answers the first RTSP request slowly (first open timed out after 5 s, retry succeeded, open 7.2 s, first
frame 8.2 s). PC: Windows, 4 cores, TX12 over USB. The user changed FS_ACTION 5→0 on the robot during the session
through our «P» prompt (worked: «записано й прочитано назад»).

Findings (journals `logs/robot/2026-12-20_16-*_BUCEFAL.jsonl` and CSV `…16-34-21_BUCEFAL.csv`, mav_probe and tool
outputs; addresses omitted here on purpose):

F1. **Autodetect broke the link.** `robot_profile add NAME <server-ip> 14550` probed udp_client from an **ephemeral
    port**; the relay answered («робот відповідає на наш HEARTBEAT»), so udp_client was chosen by priority. The relay
    then switched its stream to that ephemeral port; after the probe ended nothing reached 14550 — neither our
    correct `udp_listen 14550` profile nor QGC — for 7–19+ minutes. Seen three times (15:48, 16:09, 17:10). During the
    probe `udp_listen 14550` reported «MAVLink є (2 кадрів), але без HEARTBEAT» — the stream was there before we
    stole it. Also: a later `mav_probe` with the saved udp_client profile got nothing for 30 s (replies come from the
    robot's tunnel address, not the server address the client socket expects).
F2. **DISARM lost on link loss (safety).** 16:38:16 SF→DISARM; link went LOST; «DISARM: немає відповіді робота
    (TIMEOUT)»; link came back 16:38:28 and the robot stayed **ARMED** until the operator flipped SF again at 16:38:37.
F3. Outages while driving: 8 silences > 0.5 s in 7 min (0.65–14 s), both directions (autopilot «Radio Failsafe» at
    the same time). Our sender was steady: 25 Hz, p95 ≤ 50 ms all the time. Stick→servo 50–250 ms, RTT median
    120 ms. Cause is outside the app (tunnel/relay), but the journal cannot tell what happened.
F4. Readiness right after a reconnect: «втрати 34.4 %» (inflated by the outage) and «радіоприймач: невідомо
    (RC_CHANNELS не надходить)» although earlier in the same robot «є (16 каналів)»; stream requests log «вимкнено N».
F5. Partial parameter read («прочитано 13 з 16 SERVOx_FUNCTION») gives inconsistent failsafe text (≈1.0 s vs ≈0.5 s).
F6. PyAV backend: the window says the camera is connected, the picture stays **black**; ffmpeg and GStreamer
    backends show the same camera fine. Console: the same traceback **1285 times**, unthrottled:
    `app.py line 6403 _refresh_frame -> self.canvas.set_frame(...) -> app.py line 2705 set_frame:
    self._image = QImage(frame.data, ...) -> BufferError: memoryview: underlying buffer is not C-contiguous`.
    So frames DO arrive; the canvas cannot wrap PyAV's `to_ndarray(format='bgr24')` result (a strided view: padded
    line size) and every frame is dropped. Other console lines of the same session: `GStreamer colorimetry
    unreadable, assuming BT.601 limited: type object 'VideoColorRange' has no attribute '_0_255'`
    (`gst_capture.py:564`, repeated); `Alarm backend QSoundEffect failed: ... DLL load failed while importing
    QtMultimedia` (winsound fallback exists); `ui/action_bindings.py:245 RuntimeWarning: libpyside: Failed to
    disconnect ... captured(QString)`.
F7. `video_link_check` over UDP: 2 freezes (6.5 s longest), dozens of H.264 decoder errors, yet «розмазаних 0»
    (smear detection works only with the bench camera) and «затримка н/д». PyAV analysis: «Operation timed out».
F8. Privacy: `rtsp_check` run from Налаштування → Сервіс printed `URL: rtsp://<real ip>:554/...` unmasked; the args
    field there shows the address unmasked; the masker turned OpenCV's `[ WARN:0@8.0]` into `[ ***@8.0]`, masks
    `0.0.0.0`, masks the typed port but not 14551.
F9. Recording under full load wrote ~7 fps instead of 15 (453 frames / 62 s) — if the file declares 15 fps it plays
    2× fast. Detector p95 68.7 ms under full load (budget 50, SuBSENSE 320; 640 and GSOC not measured).
F10. UI feedback from the user (screens of the real window): see §4 group E.

Confirmed working on real hardware (do not break): TX12 SF/SD/SB/SA, ARM/DISARM by our command, reconnect «той самий
робот … керування продовжується», neutral keepalive, FS_ACTION change via «P».

## 3. How to work

- Order: groups A → B → C → D → E (§4). Inside a group, the given order. Exception: do **C1 right after A1** — it
  is small and blocks the user's testing with PyAV. One commit per item (Conventional Commits),
  push after each. Test first; it must fail on the old code.
- Targeted tests after each item; the **full suite at the end of each group** (no new failures vs baseline).
- Track progress in `docs/ui_progress.md` under a new heading «S11» (item, commit hash, status). Fill the real hash,
  not a placeholder.
- New/changed settings follow the parameter policy ([NEW], [ПРИПУЩЕННЯ], Ukrainian tooltip with range and default)
  and keep old saved settings loadable. Keep `ui/coverage.py` at 100 % and regenerate the table in
  `docs/ui_guide.md` (`python -m ui.coverage`).
- UI changes: screenshots into `docs/ui_screens/S11_*.png` (offscreen render is fine), listed in the report.
- If you run low on context or time, stop **at a group boundary**, commit, and write the report for what is done.

## 4. Tasks

### Group A — safety (first)

**A1. DISARM intent survives link loss.** While the operator's ARM switch (SF, or any bound DISARM action / «СТОП»)
says DISARM and the robot reports armed (or its state is unknown), keep sending DISARM (≤ 1/s, rate-limited journal)
until the robot confirms; send it immediately on reconnect. Journal: «DISARM повторюю: робот ще озброєний». Test with
fake_robot dropping both directions for 5 s around the DISARM (reproduce F2: today it stays armed). Same rule for
the window's «СТОП».
Semantics (user's decision): **no command queue — only the switch position at the moment matters**, and the rule is
asymmetric. DISARM is a state the program maintains; ARM is an action that happens only with a live link and is never
sent later or repeated automatically (keep today's «Арм відхилено: немає зв’язку (потрібне нове перемикання ARM)»).
Tests, one per row (link down 5 s, toggles during the outage, then link back):
- robot armed, SF → DISARM → after reconnect: DISARM sent until confirmed;
- 100 toggles ending on DISARM → one DISARM (repeated only until confirmed), never a burst;
- 100 toggles ending on ARM, robot armed → 0 commands;
- DISARM then ARM again during the outage, robot armed → 0 commands (the later ARM cancels the DISARM intent);
- robot disarmed, SF → ARM during the outage → 0 commands; robot stays disarmed until a new ARM toggle with link.
Count the ARM/DISARM commands fake_robot received in each test.

**A2. Outage diagnosis in the journal.** For every LOST episode log one summary line when it ends: duration; whether
we kept sending (tx count); whether the autopilot reported «Radio Failsafe» (= both directions down); whether the
source address/port of the robot's packets changed after recovery (= relay switched). Mask addresses. Add the
counts to `ride_report`.

**A3. Readiness after reconnect.** Loss % must exclude the outage window (or restart counting after reconnect);
never show 34 % from a gap we already reported as LOST. Radio receiver: keep the last known answer until proven
otherwise; check whether our stream configuration («вимкнено N») disables RC_CHANNELS or anything else readiness
reads — it must not.

**A4. Partial parameter read.** When not all needed params were read (13 of 16), re-read the missing ones; until
then readiness marks values as «прочитано частково» instead of printing a different number.

**A5. Run lock key = the robot, not the connection.** Today the key is `transport_host_port`; two profiles of one
robot (UDP and TCP) are not seen as the same robot. Use the board uid / sysid identity once known; keep the
connection key only until the first HEARTBEAT.

### Group B — connection model like QGroundControl (the main item)

The user chose this design. Goal: whatever the user types — robot IP, server IP, or nothing — the program connects
without guessing client/listen, and can never steal the stream from itself or from QGC.

**B1. One UDP link type.** Fields: local port on this PC (default 14550), optional remote address + port (designed
as a list; the UI may show one entry for now). Behaviour: bind the local port; accept MAVLink from any source;
send our GCS HEARTBEAT (and everything else) **from that same bound port** to the configured remote(s) and to the
address the robot's packets actually come from; filter by sysid as today. If the local port is busy, say which
program holds it (existing `port_holder`) — no silent fallback to another port. TCP client and serial stay as they
are.

**B2. Profiles and CLI.** Profile schema gets `udp` with `local_port`, `remotes`. Old profiles migrate on load:
`udp_listen PORT` → udp(local PORT, no remote); `udp_client HOST PORT` → udp(local 14550 if free at connect time,
else ask the user to choose; remote HOST:PORT). Old settings keys and old CLI forms (`udp_client`, `udp_listen`,
`udpin:`, `udpout:`, `tcp:`) are still accepted and mapped. Accept `HOST:PORT` (today «unknown connection»).
`robot_profile add NAME` (no address) = udp listen on 14550.

**B3. Autodetect rewrite.** Input: address+port, port only, or nothing. Probe only: UDP from the profile's local
port (14550 by default) and TCP to address:port. **Never send from an ephemeral port.** If the robot's packets come
from another address than the typed one, just note «через ретранслятор або тунель» and continue. Remove the
client/listen priority logic.

**B4. Relay test bench.** Add a fake relay (tools/sim or tests) that forwards fake_robot's stream to the last
sender. Tests: detection does not steal the stream from a second GCS bound on another socket; after our program
exits the relay still targets 14550; a second client grabbing the relay is recovered by our next HEARTBEAT; the
existing SITL / fake_robot / WireGuard-like cases still pass.

**B5. UI.** Profile form: Тип (UDP / TCP / COM-порт) → for UDP: «Порт на цьому ПК», «Адреса робота або сервера
(необов'язково)», «Порт адреси»; for TCP: адреса, порт; for COM: порт, швидкість. Only the fields of the chosen type
are visible. Update docs (`docs/ui_guide.md`, `docs/weak_link_setup.md`) with the three cases: robot pushes to the PC;
robot waits to be contacted; relay server.

### Group C — video

**C1. PyAV black screen (F6) — root cause known.** `VideoCanvas.set_frame` builds a QImage from `frame.data`; PyAV
frames can be non-C-contiguous (padded line size), `memoryview` raises `BufferError`, every frame is lost. Test first:
feed `set_frame` (and every other place that wraps a numpy frame in QImage / encoder / recorder / detector input —
grep for `QImage(` and `.data`) with a strided array, e.g. `np.zeros((362, 1288, 3), np.uint8)[:360, :1280]`, and
with a real PyAV-decoded frame of an odd size (e.g. 704×576, 642×362). Fix: `np.ascontiguousarray` when needed (no
copy when already contiguous) or pass the base buffer with the correct `bytesPerLine`; keep a reference to the buffer
while the QImage lives. Measure the extra copy time at 1280×720 and 1920×1080. Also: an exception in the frame path
must be logged rate-limited (CLAUDE.md), and the camera status must say «кадри надходять, але не показуються:
<помилка>» instead of staying «підключено» on a black canvas. Generally the status must never say «підключено» while
no frame is shown: «підключено, кадрів немає N с».

**C2. Slow first connect.** First-open timeout 10 s [ПРИПУЩЕННЯ] in the app, `rtsp_check` and the PyAV analysis of
`video_link_check`; status shows «підключаюсь… спроба 2».

**C3. Right-click on a camera: TCP ↔ UDP** for that camera (saved in the profile), next to the existing HD/SD item.

**C4. video_link_check on a real camera (F7).** Count H.264 decoder errors as damaged frames; where smear/latency
cannot be measured print «не вимірюється (не тестова камера)» instead of 0 / н/д; when UDP shows decoder errors or
freezes > 1 s, print the verdict «на цьому каналі використовуйте TCP».

**C5. Recording (F9).** The file must play at real speed: use real timestamps (VFR in MKV) or duplicate frames —
measure and choose. Compose frames off the GUI thread so 1280×720@15 is reached under the U10 full load; report
before/after fps and CPU.

**C6. Detector under full load (F9).** When the detector falls behind, skip frames instead of queueing (latency
first). Measure SuBSENSE 320, SuBSENSE 640 and GSOC under the U10 full load; report p95 against the CLAUDE.md budgets.

**C7. HD↔SD switch** must not stretch the picture (aspect ratio kept, letterbox).

**C8. GStreamer colorimetry.** `gst_capture.py:564` uses `GstVideo.VideoColorRange._0_255`, which does not exist in
the installed PyGObject; the range is never read and BT.601 limited is assumed (wrong colours for full-range
cameras). Compare by value or find the correct enum name for this PyGObject version; log once per stream, not per
frame. Test with full-range and limited-range caps.

**C9. Alarm sound.** QtMultimedia DLL is missing in the pixi env, so QSoundEffect fails and winsound is used.
Check that the alarm is actually audible via the fallback on Windows (report it); log the backend choice once at
start, not as an error on every alarm. Do not add heavy dependencies.

### Group D — privacy

**D1. Tool output.** Every line a tool prints in Налаштування → Сервіс, every journal and log, is masked (F8:
`rtsp_check` prints `URL:`). Add a test that runs each tool with a real-looking address and asserts the address is
absent from its output, journals and CSV.

**D2. One masking rule.** Mask IP addresses and host names except `0.0.0.0`, `127.0.0.1`, `localhost`; mask the port
of every masked host:port and of profile port fields consistently; never touch text that only looks like host:port
(OpenCV `[ WARN:0@8.0]`, times like `16:20:14`). Unit tests with these examples.

**D3. Сервіс args field** shows addresses masked, with the «око» to reveal.

### Group E — interface (user's review of the real window)

**E1. Profiles.** Rename «Додати профіль» → «Створити профіль». Add «Редагувати профіль»: one form with every field
(name, connection per B5, sysid, note, cameras); renaming happens there and keeps the robot mapping. Remove the
«Перейменувати» button (the console `robot_profile rename` stays; update coverage).

**E2. Top bar.** No profile dropdown. A read-only label shows the robot of the session («без робота» when none); a
click opens Робот → Профіль. A profile is chosen only in Робот → Профіль.

**E3. Checkboxes** are black on the dark background — invisible. Make the indicator visible everywhere (light
border, clear checked state, disabled state distinguishable). Screenshot.

**E4. Step-by-step forms, not everything at once.** Wheels page as a chain: 1) спосіб: з параметрів робота / вручну /
перевірка на стенді → only that method's fields appear; 2) схема: direct (газ + кермо) **або** танк (лівий + правий)
→ only the channels of that scheme; 3) підсумок and «Зберегти». From-params shows its candidates with «Прийняти»;
the stand check shows the pictures/steps; manual is a real form (no raw «Параметри інструмента» text field). Apply
the same progressive disclosure to every other page where fields depend on a choice (Функції, Обрив зв'язку,
Зв'язок/«Знайти робота» as a table, Налаштування pages). Console-runner style pages (buttons + raw args + text
output) remain only in Налаштування → Сервіс.

**E5. Defaults wording.** Wherever the UI says «типово» / «(типово)» (tooltips, combo items, placeholders), show the
concrete value followed by «(за замовчуванням)», e.g. «25 Гц (за замовчуванням)», «вимкнено (за замовчуванням)».

**E6. Cameras live in the robot profile only.** Remove the tab Налаштування → Камери. Camera list editing (name,
HD/SD URL, role, transport, password) is in Робот → Профіль → камери; for camera-only mode («без робота») the same
editor is reached from the start window / Робот tab. Налаштування → Відео keeps only stream/processing options (no
second set of stream URL fields) and gets a «Застосувати» button that applies the changes to **all cameras and both
streams** of the current profile (reconnect as needed) and lists what was applied. Coverage stays 100 %.

**E7. Clipped text.** Top bar chips («Пульт: Radiomaster TX12 J…», «ПРОГРАМНИЙ ARI…») and the readiness panel lines
overlap/cut. Elide with tooltip or wrap; no overlap at 1280-px window width.

**E8. Leftovers from S10.** R key conflict (ROI vs Готовність); unexplained exit code 127; joystick action latency
(up to 100 ms today, target ≤ 50 ms p95); stabilise the two flaky tests; `docs/ui_progress.md` U10 row has
«(U10 commit)» instead of `f9eea9d`; `ui/action_bindings.py:245` disconnects `captured` that is not connected
(RuntimeWarning) — disconnect only what was connected.

## 5. Not in scope

Learning the mapping from another program; changing FS_ACTION automatically; GStreamer/SRT changes beyond what C
needs; the legacy algorithm.

## 6. Report (Ukrainian, plain text, per CLAUDE.md)

Per item: commit hash + message; tests red before / green after; measured numbers before/after (A2 counts, B4
results, C1 time to first frame, C5 fps/CPU, C6 p95, E8 latency); new or changed settings with tooltips; screenshots
list; what was not validated on real hardware. At the end: full-suite result and time vs baseline,
`git status --short`, and a short list of what the user should check on the real robot (bucefal2 over the relay,
TX12, the slow camera).
