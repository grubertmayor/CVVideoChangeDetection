# S10: Frameguard UI — the whole project (detector, video, robot) in one interface

Branch `feature/robot-control`. Follow CLAUDE.md strictly: TDD, one commit per item, report format, **change the Qt UI
incrementally, never wholesale** (the app must start and work after every commit), every setting with a Ukrainian
tooltip, NEW, [ПРИПУЩЕННЯ], min/max. Webcam / video-file mode keeps working as today after every step.

Goal (user's words): «щоб все було логічно, по порядку, інтуїтивно зрозуміло і щоб через інтерфейс відтворювався
повністю весь (100 %) функціонал проєкту». Console tools stay and keep working; the UI calls the **same Qt-free code**
(robot/*, tools' library functions), never a copy. The journal says where an action came from: «Консоль», «Екран»,
«Пульт», «Клавіатура».

The agreed plan is below (Appendix A). Where the plan and the current code disagree, the plan wins; where the plan is
silent, choose, explain in the report, and keep it easy to change.

## Order

U0 → U10, one commit per item (split big items into several commits, each working). After each U-item: full suite,
plus screenshots of the changed screens saved by `QWidget.grab()` offscreen to `docs/ui_screens/U<n>_<name>.png`
(commit them; small PNGs) — the user reviews the UI from these.

## U0 — Inventory and structure (no visible change)

- Map today's UI (`tools/dump_ui_tree.py`): every widget/action of app.py and which setting/feature it drives. Save
  `docs/ui_inventory.md`. Note anything the plan forgets → report.
- Split new UI code into a `ui/` package (e.g. `ui/main_window.py`, `ui/top_bar.py`, `ui/control_tab.py`,
  `ui/robot_tab/…`, `ui/detector_tab.py`, `ui/settings_tab.py`, `ui/journal_tab.py`, `ui/actions.py`,
  `ui/recording.py`, `ui/strings.py`). Move existing code only when a step needs it, with tests green each time.
- `ui/coverage.py`: a registry «console command / key → UI place» (Appendix B). A test (U10) parses every tool's
  argparse (incl. `--help-advanced` keys) and fails if a key has no UI place and is not in the documented
  «console only» list. Start the registry now, fill it as features land.

## U1 — Ukrainian everywhere

All visible strings Ukrainian (buttons like «Enable detection», «Stop source», «Browse», status chips READY/LIVE…,
card titles). One strings module; tooltips stay where they are. Tests that compare English texts are updated.

## U2 — Start window and main-window skeleton (IP mode)

- Start window: «Веб-камера» / «Відеофайл» (unchanged flows) / «IP-камери і робот» + profile choice (or «без робота,
  лише камери») + «Останній: …».
- IP mode opens the main window: **top bar** (Appendix A §2) + tabs **Керування | Робот | Детектор | Налаштування |
  Журнал**. Existing panels move to their tabs (detector parameters → Детектор; capture/RTSP → Налаштування → Відео);
  nothing is lost. Webcam/file mode keeps today's window.
- Global STOP: Space and the top-bar button. It must work when the main window has focus on any tab; additionally
  register a Windows global hotkey (RegisterHotKey) for STOP when the window is not focused, if feasible — explain.

## U3 — Cameras: many streams, HD/SD, layouts, detector on the shown stream

- Cameras come from the robot profile (`cameras` field reserved in S6.10): name, HD URL, SD URL, main/extra, transport
  (UDP / TCP / SRT). «Без робота» mode keeps a camera list of its own (saved).
- One capture per **shown** camera; never two streams of one camera at once. Per camera the shown stream (HD/SD)
  is saved in the profile, default SD.
- HD ↔ SD switch: reconnect to the other URL, keep the last good frame on screen (no darkening) with a small corner
  note «перемикаю на SD», detector keeps its model (it works on the shown stream scaled to the processing size; ROI
  zones in relative coordinates — verify and test).
- Detector works on the stream that is already shown for its camera; never opens its own. If the frame is smaller
  than the processing size: no upscaling (today's behaviour), one warning «кадр менший за розмір обробки: параметри в
  пікселях діють інакше — перемкніть обробку на менший розмір».
- Remove the `weak_link_mode` switch from the UI and split what it did into separate options: shown stream per
  camera; «пауза додаткових камер» (option + action); video traffic kbit/s as an optional HUD item; the S7 detector cap
  (≤ 640 px on a sub stream) stays as a rule. Migrate saved settings (`weak_link_mode: true` → SD for all cameras +
  extra paused).
- Packet loss / gaps (S7 PyAV hold): **no darkening**; state text small in a corner with the HUD, never mid-screen.
- Layouts: presets (main big + side strip; 2×2; separate windows) and **custom** — drag to place, drag edges to
  resize, «Зберегти як розкладку цього робота» (in the profile), «Скинути». Right-click on a camera: «Зробити
  основною», «HD / SD», «Перевірити потік…», «Перепідключити». Double-click stays for ROI.
- SRT: when a camera's transport is SRT, the app starts/stops `tools/relay/srt_gateway` itself and reads its local
  RTSP; errors in the journal.
- Performance: measure with `ui_paint_bench` / `latency_bench`; 3 cameras (1 HD + 2 SD) must not raise detector
  latency p95 by more than 10 % vs one camera; report numbers.

## U4 — Robot in the Керування tab

- Teleop runs in its own thread (existing `TeleopLoop`, 25 Hz, unaffected by painting); joystick as today.
- Top bar: robot link state (LOST only after 3 s total silence, short flaps yellow with a counter), RTT, joystick,
  ARM + mode, battery, recording dot, detection, alarm. Click on an indicator → its place in the Робот tab.
- HUD over the main camera (Appendix A §3): video state + delay + optional kbit/s, link + RTT, ARM, РЕВЕРС, smoothing
  level, «(не перевірено)», stick bars, stick→motor delay, function states, why the robot does not move. Size and
  opacity adjustable, hideable.
- Bottom panel: «Підключити відео», «Підключити робота» (saved transport; after 10 s failure a button «Визначити
  підключення знову»; never switch transport during a session), «Запис поїздки» (CSV), «Запис відео» (U7),
  «Готовність» (key R), function buttons/sliders (S8 `AuxSender.rows()` / `set(...,'Екран')`), last 3 journal lines.
- **Readiness = a side panel** that opens by itself before the first ARM and does not block driving; each line
  clickable → where to fix it.
- Every console question (guessed mapping, link-loss risk, mapping change after reconnect, force ARM, P) becomes a
  dialog with «Так» / «Скасувати»; the robot gets neutral meanwhile (S9.0).
- One program per robot: if another GCS is seen sending control (S6.9.3) or the console teleop is running for this
  robot, warn and send nothing until the user confirms.

## U5 — Robot tab: seven steps

Left: step list with ✓ / ⚠ / ✗ (same data as readiness); right: the step's page (Appendix A §4). Use the Qt-free
modules: `robot_profiles`, `autodetect` (progress per probe, result table, «Обрати інший варіант»), mav_probe logic,
`tunnel` / `path_mtu_check`, joystick learn/calibrate, `link_loss_audit` (apply with «Так», accept risk),
`robot_setup` (manual, wizard, `mapping_from_params` with confidence/reasons, copy/import/export, stand check with
pictures of what the wheels should do and live «вхід → вихід»), `aux_outputs` + `discover` + check, control
parameters **saved per profile** (user decision; console keys still override for one run). Dangerous actions: dialog
with an explanation; stand tests also «Колеса підняті?». Addresses masked, eye button shows on screen only.

## U6 — Buttons and actions (catalog + macros)

- Page «Робот → Функції і кнопки», second part «Дії програми»: bind any catalog action (Appendix A §5) to a keyboard
  key/combination or a joystick button; kinds: press (toggle), hold, long press, double press.
- Conflicts: Space (STOP) and SF (ARM) are fixed; warn when a control is already used (main functions, another action,
  an S8 function). Actions never give throttle/steering/ARM or change robot params. Journal: «Клавіша F2 → детекція
  увімк».
- Macros: ordered actions with pauses, built from the list; a macro is an action itself.
- Not in IP-less modes (webcam/file) for now (user decision). Python scripts: later; reserve the catalog entry.
- Store bindings per PC (with the joystick mapping) and macros per profile; explain the choice.

## U7 — Video recording «як OBS»

- Option, off by default. One ride = one file: start by button/action (option: start on first ARM), stop by button
  or disconnect. Name with the same timestamp as the journal and CSV of that run.
- Records what the operator sees, rendered by the app (not a Windows screen grab): main camera with HUD (option
  without HUD), optionally the extra cameras as in the layout; fixed output size and fps (defaults 1280×720, 15 fps,
  [ПРИПУЩЕННЯ]); HD/SD switches change only the content, the file continues.
- H.264 via PyAV in MKV (survives a crash); encoder in its own thread; dropped frames counted, never blocking capture,
  detection or teleop. Measure CPU and size per hour; report.
- Settings in Налаштування → Вивід. Webcam/file «output video» stays as today.

## U8 — Детектор, Налаштування, Журнал tabs

- Детектор (Appendix A §6): camera for detection, algorithm, preset, processing size, enable/disable, pause, ROI tools,
  alarm (confirm, volume, mute, test), events gallery (snapshots, open session folder), readable metrics (stage table
  with p95 and budget bar, «мін. рух» explained), the 13 parameter sections with basic/advanced and section reset,
  reset to optimal / all, save / load file.
- Налаштування: Відео (backend PyAV/FFmpeg/GStreamer, transport strict, timeouts, S7 advanced keys, SRT latency),
  Перевірка відео (`video_link_check`, ONVIF read, MTU — run in a worker, results in a dialog), Вивід (U7, snapshots,
  session folder, file output for video files), Конфіденційність (show addresses on screen, RTSP password masking),
  Файли (open settings / logs folders, list of files), **Сервіс** (advanced; user decision: in the UI): start/stop
  `sim_rover`, `fake_robot`, `lossy_relay` / `udp_impair_proxy` / `rtsp_impair_proxy`, `bench_camera`, `sim_smoke`,
  `robot_deps` as subprocesses with their output in a log pane, and a one-click «профіль sim» helper.
- Журнал: one journal (robot, video, detector, operator) with level/source filters, search, «лише мої дії», flap
  episodes grouped; list of runs (journal + CSV + video with the same time): open, open CSV in Excel, export,
  **«Звіт поїздки»** (`ride_report` output in a dialog).

## U9 — Docs

Update the user guide sections and add `docs/ui_guide.md` (Ukrainian): each tab, the first-robot path through the
Робот tab, recording, actions/macros, where every console command lives (Appendix B as a table). Screenshots from
`docs/ui_screens/`.

## U10 — 100 % coverage check and final review

- The coverage test from U0 passes: every key of `teleop`, `robot_profile`, `mav_probe`, `joy_probe`, `robot_audit`,
  `robot_setup`, `robot_aux`, `ride_report`, `video_link_check`, `path_mtu_check`, `onvif_read`, `rtsp_check`,
  `srt_gateway`, app.py args and every `PARAM_SPECS` key has a UI place, except the documented console-only list
  (Appendix B, last row).
- E2E offscreen: fake_robot + bench camera: create a profile by «Знайти робота», accept mapping from params, connect
  video + robot, ARM via a simulated joystick, toggle an S8 function from the screen, record video 20 s, STOP, open
  the ride report. SITL variant if time allows.

## Report (CLAUDE.md format) plus

Screenshots per U-item; deviations from the plan and why; performance numbers (U3, U7); the coverage table; what is not
tested (real TX12, real cameras, Windows global hotkey).

---

## Appendix A — agreed UI plan (2026-12-19)

**§1 Decisions.** Start window chooses only the source; robot only in IP mode; robot setup is a tab; control
parameters saved per robot profile; detector on one chosen camera, bound to it; per camera HD and SD URLs, shown stream
saved per camera (default SD); detector on the shown stream, no extra stream, warning if frame < processing size;
stand checks recommended not required, a program-guessed mapping needs one «Прийняти»; action catalog + macros now,
Python scripts later; developer tools (optimization, dataset eval, latency benches) stay console-only; RTSP transport and
video backend strictly as chosen; all UI Ukrainian; no «weak link» switch; custom camera layout per robot; video
recording optional, one ride = one file, what the operator sees; no darkening on packet loss, state text small in a
corner; SRT gateway started by the app; test/simulation tools in Налаштування → Сервіс; readiness as a side panel;
one program per robot with a warning; FS_ACTION changes only manually.

**§1a Principles.** Order follows the work (set up → check → drive → review); same code as console; dangerous
actions only via an explaining dialog («Колеса підняті?» for wheel movement); advanced settings behind «Показати
розширені»; addresses masked everywhere (eye button, screen only); whatever the program decided itself (transport,
mapping, «data from another address») is shown with the reason and a way to choose otherwise.

**§2 Top bar** (all tabs): `[Робот: robot2 ▾] ● Відео: 2/3 · 240 мс ● Зв'язок: добрий, 130 мс ● Пульт: TX12 |
ARM ■ НЕ ОЗБРОЄНО | MANUAL · 🔋 53,7 В · ● ЗАПИС · Детекція: увімк · Тривога: немає [ СТОП ]`. Profile list ends with
«Керувати профілями…».

**§3 Керування tab.** Main camera + extra cameras (layout), HUD items as in U4, bottom panel as in U4, function
buttons, dialogs over the video, readiness side panel.

**§4 Робот tab, steps:** 1 Профіль (address or COM + port, «Знайти робота» with the probe table and reasons, manual
transport choice, eye button, «визначено автоматично …», «Визначити знову», cameras list with HD/SD/transport/
«Перевірити потік», rename / delete / export-import with or without addresses) · 2 Зв'язок (live state, heartbeat age,
loss, RTT, silence, telemetry, tunnel and direct/relay, MTU, «хто ще на лінії», hints) · 3 Пульт (device, live view,
learn, calibrate, mapping table, advanced) · 4 Безпека обриву (one sentence what happens and when, risk, receiver,
«було → стане» table, «Застосувати…», accept risk, aux functions on link loss) · 5 Схема коліс (current mapping with
verified/source, from params with up to 3 candidates, manual, wizard, copy / import, stand check, export, delete,
advanced) · 6 Функції і кнопки (S8 functions table, discover, «+ Нова функція» dialog, check / delete / copy / export
/ import; then «Дії програми» and macros, U6) · 7 Параметри керування (smoothing levels and slider max, slew, reverse
steering, advanced: rate, GCS heartbeat Hz, SERVO_OUTPUT_RAW Hz, DSCP EF, control method, ARM mode, force ARM, TCP
hold / stale reconnect, tunnel check, battery warnings, sysid, redetect hint).

**§5 Action catalog.** Відео: main camera HD/SD; camera N HD/SD; make camera N main; swap cameras; pause extra
cameras; reconnect video; show/hide HUD. Детектор: detection on/off/toggle; pause processing; preset day/night;
show/hide zones; confirm change (silence alarm); mute. Запис: ride record start/stop; video record start/stop;
screenshot. Робот: STOP; readiness; smoothing level; reverse; any S8 function (on/off/toggle/level).

**§6 Детектор, Налаштування, Журнал** as in U8.

## Appendix B — console → UI

| Console | UI place |
| --- | --- |
| app.py `--input`, `--webcam`, `--rtsp`, `--transport`, `--output`, `--fps`, `--no-loop` | start window; Налаштування → Вивід |
| `robot_profile` all actions, detection, `serial`, `--show-addresses`, `--redetect-hint-s` | Робот → Профіль; top bar profile list; eye button |
| `mav_probe` all keys | Робот → Зв'язок |
| `path_mtu_check` | Робот → Зв'язок; Налаштування → Перевірка відео |
| `joy_probe` all keys | Робот → Пульт; Робот → Функції і кнопки |
| `robot_audit`, `--check`, key P | Робот → Безпека обриву; readiness |
| `robot_setup` all keys, key S | Робот → Схема коліс |
| `robot_aux` all keys | Робот → Функції і кнопки |
| `teleop` connect, SF, Space, R, questions, `--record`, `--journal` | Керування; top bar; dialogs |
| `teleop` all other keys | Робот → Параметри керування |
| teleop status, exit summary | HUD; top bar; Журнал → run |
| `ride_report` | Журнал → «Звіт поїздки» |
| `video_link_check`, `onvif_read`, `rtsp_check` | Налаштування → Перевірка відео; camera right-click |
| `srt_gateway` | started by the app for SRT cameras; Налаштування → Відео |
| `sim_rover`, `sim_rover_wipe`, `fake_robot`, `sim_smoke`, `lossy_relay`, `udp_impair_proxy`, `rtsp_impair_proxy`, `bench_camera`, `robot_deps` | Налаштування → Сервіс |
| every `PARAM_SPECS` key, presets, ROI, alarm, events, metrics, save/load params | Детектор |
| **console only:** `tools/opt`, `presets` tool, `eval_*`, `make_eval_clips`, `latency_bench`, `video_bench`, `ui_paint_bench`, `gst_lock_diff`, `video_clock`, `test`, `build_bgs`, `install_bgs`, `dump_ui_tree`, `make_alarm_wav`, `setup_gstreamer.ps1`, `tools/relay/install_board.sh` | — |
