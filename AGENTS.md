# CVVideoChangeDetection (Frameguard)

Windows PySide6 app with two jobs:
- real-time RTSP change detection (Python, OpenCV, pybgs);
- teleoperation of a MAVLink robot (ArduPilot Rover first) with a RadioMaster TX12 over a weak link (WireGuard/Tailscale).

Detection goal: alert as fast as possible when a NEW MOVING object appears on a dynamic background, with minimal false
alarms. Once alerted, an object that stops and dissolves into the background is irrelevant. Live RTSP is primary; webcam
and video files are secondary. A missed real event is worse than a duplicate alert.

Talk to the user (questions, reports) in Ukrainian. Code, comments and commit messages stay in English. Every UI text is
Ukrainian.

## Карта проєкту

- `app.py`: main window and the detection pipeline: capture -> corrupt-frame filter -> downscale (320/640) -> ROI ignore
  zones -> stabilization/exposure -> blur -> subtractor (MOG2 / GSOC / SuBSENSE / legacy) -> morphology -> blob merge +
  filters -> tracker (simple / OC-SORT) -> motion confirmation -> alert (banner, sound, screenshots).
- `params.py`: `PARAM_SPECS`, every tunable setting with its UI range, tooltip and save/load.
- `pyav_capture.py`, `gst_capture.py`, `gst_support.py`: video capture backends (PyAV is the main one, plus GStreamer;
  `tools/gst_decoder_bench.py` measures how long each GStreamer decoder holds a frame).
- `corruption.py`, `exposure_guard.py`, `stabilizer.py`, `roi.py`: corrupt-frame filter, brightness-jump guard, ECC
  stabilization, ignore zones.
- `video_reconnect.py`: make-before-break RTSP reconnect (link probe, staggered opens, the first clean frame wins).
- `video_pairs.py`: the video values of each backend × transport pair (6 sets in one table), the user's own values
  per pair, the migration of the old common values.
- `motion_confirmer.py`, `ocsort.py`, `analysis_stride.py`: statistical motion confirmation, OC-SORT tracker, adaptive
  analysis stride.
- `object_memory.py`, `brightness.py`: a confirmed object keeps its id and box over gaps (both trackers); camera exposure
  steps are evened out before the model, `exposure_guard.py` stays behind it.
- `light_switched.py`: a lamp switched on or off changes the picture unevenly: the background is learned anew, objects are kept.
- `shadow_filter.py`: blobs that are only sun or shadow are dropped before the tracker (own picture of the empty scene).
- `mask_cleaner.py`: before the blobs are built, trails, soft shade, smooth shadows and the old place of somebody who left
  leave the mask, against that same picture. `camera_turned.py`: a turned camera makes the detector learn the scene anew.
- `second_look.py`: the last question before an alert, over the picture (S21): does anything change there at all; a track that
  hopped or was left behind has its rule in `object_memory.py`.
- `sample_recorder.py`: «Записати приклад», the frames the detector got, into `logs/samples/` (git-ignored).
- `alarm.py`, `event_snapshots.py`: alarm sound backends, per-track event screenshots.
- `rtsp_secrets.py`, `video_stats.py`, `video_advice.py`: camera password handling, stream statistics, link advice.
- `mkl_compat.py`: import it before numpy in every entry point.
- `frame_processor.py`, `library/`: legacy algorithm ('cvvideochange'), scheduled for removal; do not extend.
- `robot/`: Qt-free robot core: MAVLink link, autodetect, profiles, teleop (runs as a separate process because pybgs
  holds the GIL), readiness, run lock, journal, privacy masking, camera list. Which robot is ours (S17): `chosen_robot.py` the rule,
  no sockets; `search.py` all ways at once for the link, the form and the console; `transports.py` the sockets, TCP listen too;
  `heard.py` who else is heard; `robot_list.py` the thread behind «Показати роботів»; `known_board.py` the board of a profile;
  `reasons.py` why nobody was found; `firewall.py` reads the Windows firewall, never changes it.
- `ui/`: window tabs Керування / Робот / Детектор / Налаштування / Журнал, `camera_layout.py` (camera tiles and layouts),
  `waiting_changes.py` («Застосувати зміни» in the Детектор tab), `detection_state.py` (the one-click detection button),
  `connection_dialog.py` (the profile form with its check), `robot_list.py` («Показати роботів», «Робот мовчить»),
  `wheel.py` (the mouse wheel only scrolls the page), `video_plate.py` (delay, loss and bitrate on the picture), `driving_mode.py`, `video_check.py` («Перевірка відео» by the profile's cameras), the tool runner, `coverage.py` (every console
  tool is reachable from the window; a test keeps it at 100 %).
- `tools/`: console programs (detector evaluation, `track_bench.py` + `track_scenes.py` the tracker test bench, `track_real.py` + `missed.py` the same on real clips with an
  honest count of missed objects, `obvious_bench.py` + `obvious_scenes.py` hands and light changes, `session_bench.py` + `session_scenes.py`
  clips cut from the user's own pictures (local only, skipped where they are missing), `room_bench.py` + `room_scenes.py` the light
  switched, arms at the edge and small people far away, also from his pictures, robot setup, video checks). `tools/sim/` holds simulators and benches
  (fake robot, `robot_net.py` many robots at once with a count of what the wrong ones received, `robot_soak.py` long random runs of it, `sitl_net.py` three real ArduPilots with one number, lossy relay, bench cameras, SITL scripts, `fit_link.py` link numbers from ride records, `link_model.py`
  the Starlink link model, `tcp_model.py` TCP with congestion control over it, `link_bench.py` video + control);
  `tools/sim/traces/` holds reduced link traces of real rides (time, RTT, loss, episode; no addresses). `tools/relay/` holds the relay and SRT gateway. `tools/opt/`
  holds parameter optimisation. `tools/comparator/` trains and measures a small network that compares «now» with the empty scene (S20): samples,
  folds by video, learning in an own environment, numbers in alerts, the exam. It is NOT built into the program: on the exam videos it
  changed no alert; numbers and every trial in `docs/s20_trials.md`. `false_alerts.py` (S21) is the catalogue of the false alerts on the
  real videos: events, causes by eye (`false_alert_marks.json`, text only), before and after by object name, strips of pictures.
  `tools/acontrario/` (S22) is a trial, NOT built into the program: bare SuBSENSE whose alerts are held back by the usual look of each
  place (a mixture of Gaussians learned live, a contrario) and by CUSUM over the rank of the score; `python -m tools.acontrario` lists its
  commands, gates, every round and the numbers are in `docs/s22_progress.md`; records and long videos stay on this PC (`.bench/s22`, `datasets/long`).
  Its `real.py` (S23) compares it with our program on real videos only, from the first picture of an empty scene on: `docs/s23_progress.md`.
- `tests/`: unittest suite; tests subclass `tests.WatchdogTestCase` (90 s watchdog).
- `docs/`: user guides (`ui_guide.md`, `robot_*.md`, `weak_link_setup.md`), plans, task prompts, progress
  (`ui_progress.md`), deferred tasks (`backlog.md`).
- `presets/`, `datasets/MANIFEST.json`, `assets/`: detector presets, dataset manifest, alarm sound.
- `bgslibrary`: submodule with pybgs and the pixi environment everything runs in (user-owned). Local edits to its
  `pixi.toml` are kept as `docs/bgslibrary-pixi.patch`.
  Примітка: bgslibrary — сабмодуль без .gitmodules; у клоні з GitHub його немає, тому хмарні рев'юери аналізують код
  статично і тести не запускають.
- `rtsp_test.py`, `changedet.*`: old launch scripts, kept for habit.

Run the app: `pixi run run` (or `bgslibrary\.pixi\envs\default\python.exe app.py`; `--rtsp URL --transport tcp|udp`,
`-w 0` for a webcam, `-i FILE`).
Run the tests: `pixi run test`, i.e. `bgslibrary\.pixi\envs\default\python.exe -m unittest discover tests` with
`QT_QPA_PLATFORM=offscreen`. The full suite takes about 30 min on a 4-core PC.

## Environment

- Run everything (app, tests, evals) with `bgslibrary\.pixi\envs\default\python.exe` (Python 3.12, pybgs, OpenCV 4.13).
- Import `mkl_compat` before numpy in every entry point; otherwise pixi MKL crashes with 0xc06d007f. `tests/__init__.py`
  does it for tests.
- A hang in a test is a bug.
- Detector evaluation: `python -m tools.make_eval_clips`, then
  `python -m tools.eval_events eval_clips eval_clips\labels.json --algorithms mog2,gsoc,subsense`. The clips are synthetic:
  adopt a threshold as default only with evidence beyond them. MOG2 is deterministic; GSOC varies between runs.
- Tests and manual runs never write into the user's real settings. Point `FRAMEGUARD_SETTINGS_FILE`,
  `FRAMEGUARD_ROBOT_SETTINGS_DIR`, `FRAMEGUARD_RUNS_DIR` and `FRAMEGUARD_APP_DATA_DIR` at a temporary folder.
- Never connect to the real robot, relay or cameras during development. Use `tools/fake_robot.py`, `tools/sim/` or SITL.

## Робота з Git (обов'язково для всіх агентів)

Код перевіряє рев'юер, який бачить ЛИШЕ гілку `master` і щоразу аналізує нові коміти після тегу `review/last`. Тому:

0. Основна гілка — `master`.
1. Кожне завдання — в окремій гілці від свіжого `master`: `git switch master && git pull && git switch -c feature/<коротка-назва>`.
2. Коміти невеликі. Повідомлення: що змінено і навіщо. Не «fix», не «update».
3. Коли завдання готове: `git switch master && git pull && git merge --no-ff feature/<назва> -m "<завдання>: <що зроблено одним-двома реченнями>" && git push`.
4. Готова робота має потрапити в `master` і бути запушеною того ж дня. Незлиту роботу рев'юер не бачить.
5. Незавершену роботу можна лишити у своїй гілці і запушити її (`git push -u origin feature/<назва>`), але в `master` вона йде лише готовою.
6. Заборонено: `git push --force` у `master`; переписувати історію `master` (rebase/amend уже запушених комітів); змінювати або видаляти папку `reviews/` і тег `review/last` — їх веде рев'юер.
7. Секрети (паролі, ключі, токени, справжні IP і порти) ніколи не комітяться. Вони лежать у `.env`.
8. Якщо завдання додало, перейменувало або видалило модуль чи папку, онови «Карту проєкту» в цьому файлі в тому ж злитті.
9. Якщо завдання змінило правило проєкту (поведінку, яку не можна ламати), онови відповідний розділ цього файлу в тому ж злитті.
10. Теги ставить лише рев'юер (`review/last`) або користувач на прохання. Тег `before-s11` не чіпати.
11. Відкат завдання — лише через `git revert -m 1 <хеш-злиття>`, без reset і force-push.

Також:
- Не використовуй `--no-verify` і не змінюй git config.
- Додавай файли лише за явним шляхом (ніколи `git add -A`, `.` чи `commit -a`). Перед комітом перевір `git diff --staged --stat`.
- Повідомлення комітів пиши у форматі Conventional Commits: `type(scope): summary` (≤ 72 символи), у тілі опиши що й навіщо, назви тестів і результат. Кодування UTF-8 без BOM (у PowerShell пиши через `git commit -F file`).
- Записуй хеш коміту в `docs/ui_progress.md` з `git log -1 --format=%h` після останнього коміту пункту.
- Файли користувача ніколи не додавай у коміт і не змінюй: `readme.md`, `bgslibrary`, `frameguard_params2.json`, `_claude/`, `auto.crt`, `auto.key`. Інші невідстежувані файли теж не чіпай.
- Локальні результати (`screenshots/`, `logs/`, `*.avi`, `*.mkv`, `*.mp4`, `bucefal_try*.csv`) стоять у `.gitignore`; не додавай їх.

## Workflow per task

1. One task at a time, in the given order. A task is worked through to the end of its list: no part of it is left behind in an
   unfinished branch while the user tests `master`. A partial gain stays in the code and is reported as «частково» with its
   numbers; what is better in one thing and worse in another stays behind a switch, off by default. Then one merge into
   `master`, the merged branch is deleted (`git branch -d`), and only then the user tests (2026-12-26).
2. Write the test first; it must fail on the old code. This applies to behaviour changes; for docs or measurement
   items, record the numbers or artefacts instead.
3. Fix until green. Keep assertions at full strength.
4. Run the targeted tests after each item and the full suite at the end of each group of items; no NEW failures vs the
   baseline.
5. Review your own diff before merging; address what you find.
6. Merge into `master` as described in «Робота з Git».

Rules:
- Report measured numbers only. When a change alters unrequested behaviour, say so with before/after numbers.
- Handle errors explicitly and log them rate-limited (never bare `except Exception: pass`).
- Keep dependencies light. Change the Qt UI incrementally, never wholesale.
- Settings keys stay backward compatible: old saved settings must load.

## Detector priorities

- Algorithm priority: SuBSENSE, then GSOC, then MOG2. Report SuBSENSE and GSOC results first; choose and justify
  defaults for them first.
- Speed budgets (p95 per frame at 15 FPS): SuBSENSE, the WHOLE pipeline (model + morphology + blobs + tracker + alerts)
  ≤ 50 ms, hard limit; GSOC target 30 ms, never above 40 ms.
- Webcam and video files must keep working (no regressions), but do not optimize or tune for them.
- The legacy algorithm (FrameProcessor, 'cvvideochange') is scheduled for removal: do not extend it.

## Parameter policy

Every setting affecting accuracy, false alarms, latency or speed is registered in `params.py` `PARAM_SPECS` with:
- a UI control in the section matching `PIPELINE_ORDER`;
- a tooltip: what it does, the effect of increasing/decreasing, generated range and default, units;
- a NEW marker for new keys, `[ПРИПУЩЕННЯ]` for guessed values;
- save/load together with the other settings.

A task that adds a setting is done only when all of this holds. Keep old settings unless the task says to remove them.

## Product decisions (do not revert)

Detector:
- RTSP transport TCP/UDP is chosen strictly by the user in the GUI; no automatic fallback; on failure, only a hint to try
  the other one.
- Video over TCP shows only clean frames; over UDP the picture keeps moving and may show damage (2026-12-23). PyAV
  marks the damaged frames it knows of: they are shown but never analysed. Hiding frames «ruined as a whole» was
  tried (S12 U1) and removed: it hid good frames on the bench.
- A video reconnect keeps the old session and opens a new one next to it; the first clean frame wins (S12 R1).
- Video values that depend on the backend and transport live per pair in `video_pairs.py`; each camera uses its own
  transport's set; a user's value belongs to its pair only (S12 P1).
- RTSP opens use the same timeout in the app and video_link_check (10 s by default). Migrate the old 5 s default once.
- Alerts come from the tracker: the banner shows confirmed track ids while the tracker keeps them (`max_age` in frames);
  `alert_cooldown_s` default 0.1.
- Sound plays until the user presses the button; a new object restarts it.
- Motion confirmation is the statistical test in `motion_confirmer.py`: windows of 0.4-2 s with real frame times, never
  frame counts (S13 T1, T2). A box whose height changed by half within a window is also proven by its upper or lower edge
  when it goes sideways: somebody comes out from behind something in parts (S15 D5). The old statistic keys and `tracker_identity_reuse_frames` load and do nothing.
- A confirmed object is remembered by `object_memory.py`: a lost box comes back with the same id without a new alert
  (`tracker_box_memory_s`, 3 s). In doubt whether it is the same object, it is a new one with its own alert (S13 T5). Parts of
  somebody who stands keep getting new ids: the rule against it swallowed people who came later and was removed (S15 D3).
- «Simple» stays the default tracker; OC-SORT was brought level with it in S14 O, the user decides.
- A large new object (`large_object_min_pct`, 4 % of the frame, three frames in a row) alerts at once, without the proof
  of motion; not during the warm-up, a second after it, or on a brightness jump (S14 H). A large one that appears
  where a lost object was remembered and stands still is a new object with its own alert.
- Blobs that are only sun or shadow are dropped before the tracker (`shadow_filter_enabled`, on); in doubt the blob
  stays, so swaying shade of leaves still alerts at times; an object that has alerted is never judged, a person with
  their shadow is one object (S14 S).
- The light switched on or off is no alert (`light_switch_guard_enabled`, S16 L): on by default and by day, off in the night presets,
  where headlights would start it. Its restarts and those of the exposure guard share one limit, 3 in 60 s.
- Small people far away (`small_object_px`, 25 px at 320, S16 S): a blob below `min_area_px` is let in only when it is the only
  small one and nothing larger is near; two and more are leaves or water, an object that has alerted keeps its blob. Its track needs
  a stricter proof. Off in the night presets.
- A new object that came in through the edge and stands is confirmed by its inner side (`edge_entry_enabled`, on, S16 E). The limits
  stay: looser ones alert on branches.
- `wind_stabilization` stays off by default and in the presets: one false alert more on the clips (S16 N). It accepts a shift only when
  the shifted picture lies better on the reference, so headlights do not move the picture of a standing camera.
- The mask is cleaned against the empty scene before the blobs are built (`clean_mask_enabled`, on; S15 D1). In doubt a part
  stays an object: looser limits lost hands before a plain wall. In a dark scene a brighter part stays, it may be
  headlights. What was cut as shade is not learned as the scene.
- Most of the picture on another place for 1 s, in all four quarters, and standing still: «Камеру зрушено, вчу фон заново».
  An object close to the lens never does that (S15 D4).
- A missed object is counted without boxes larger than half the picture (S15 D5).
- The picture is asked once more before an alert (`second_look_enabled`, «Перепитувати перед тривогою», S21): on by day, off in the
  night presets, where it gained nothing. Where nothing changed within 0.4 s, or only a shade fell, a size or a change of the size is
  no proof and a motion needs twice the way; where hardly any detail of the empty scene is left, somebody came and stands: no question.
  A large object, or one that came in through the edge, is compared with the picture before
  it came, and keeps its proof while it stands. A track that hopped off its own way is not believed for 0.4 s. Never a veto: it is
  asked again. Off is exactly the program before. The question about a restless place (`second_look_restless`) stays 0: better on
  water, later for people.
- Shade or reflection of a person, vehicle or bird is no false alert; every other alert without an object is (S21).
- «Записати приклад» keeps at most 60 MB in memory and writes to the disk only after the button; the pictures stay on this
  PC, `sample.json` holds no address and no password (S15 R).
- OC-SORT ties a blob by overlap (or by the share of the smaller box) first and by the distance of the centres last, and
  then only to a box of a similar size (S14 O).
- `blob_merge_distance` default 16; `min_area_px` is in PROCESSING pixels (no source scaling; default 80). Old saved
  `min_area` (source pixels) is converted once on load.
- The detector works on the stream that is shown; it never opens its own stream. «Камера для детекції» moves it without a
  reconnect, also while the video runs; ignore zones belong to the camera they were drawn on (S13 A3).
- In the Детектор tab of the IP window camera, algorithm, processing size, preset and every parameter wait for «Застосувати
  зміни» and then act together, with one new model at most; only applied values are saved. Closing the program, another profile and
  «⟵ Старт» ask. Everything changed elsewhere (right-click, radio button, macro) and the webcam and file window act at once
  (S16 B5).
- Detection is switched by one click: the button follows the click, a frame of the detector confirms it (S16 B1). The button of the
  video recording shows «■ Зупинити запис» with the time while it records (S16 B2).
- Cameras belong to profiles, including the connectionless «без робота» profile. «Застосувати» in Налаштування -> Відео
  keeps each camera's identity, URLs, role and credentials and sets backend, transport and values for every camera (one
  reconnect each); `srt://` cameras keep SRT. A right-click changes one camera; the last action wins (S13 U6).
- A camera window is only the picture, in the shape of its video; labels and alerts lie over it (S13 U1, U2). In the
  «власна» layout the user sets width and height freely and the picture fills the window; the order of overlapping
  windows changes only by «На передній план» / «На задній план», never by touching (S14 C1, C2).
- «Перевірка відео» takes cameras, backend and transport from the open profile and Налаштування -> Відео; an address is
  typed only with «Інша адреса» (S14 C3).
- «Режим їзди» is the same window with everything else hidden: entering and leaving never touches video, detection or
  control, and STOP works in it (S13 U4).
- Algorithm and processing size belong to the Детектор tab and act on the open video without a reconnect (S13 U7). Parameters that do
  nothing for the chosen algorithm, tracker or video pair are not shown (S13 U6, U8).
- GStreamer «авто» is the software decoder; a slow decoder is named next to its choice and once in the journal, never
  switched silently (S13 A7).
- Disconnect video before editing or deleting its profile or importing profiles. A stale camera session must never
  overwrite newer camera settings.

Robot safety:
- Link loss (LOST = 3 s of total silence): the robot stops but is not disarmed; when the link returns it obeys the sticks
  at once.
- While the robot may be armed, teleop never goes silent: it sends neutral instead.
- DISARM is a state the program keeps sending until the robot confirms it; ARM is a one-shot action that needs a live link.
- The program never arms the robot or changes its mode by itself after a link loss. A robot that disarmed or left
  MANUAL gets one line with the autopilot's own reason and the switch to move (DISARM -> ARM); that one movement drives
  again. Settings that would disarm it on a loss are offered as a fix once per robot with «так», never a block.
- A question or a warning never stops a robot that is being driven: it waits for DISARM; a re-read configuration of
  the same robot keeps the plan in use until DISARM (another board uid applies at once).
- The robot is the device behind the typed address, a sysid never decides which robot it is (S17). It has to prove itself by an
  answer to our question; an answer from another address counts only then. Commands go to the typed address, nothing is sent
  to other robots. Several robots behind one address: no driving until the user picks one; with one sysid it is refused.
  One robot is chosen only when a second one is next to impossible (one in a million), so a first connection over a lossy link
  takes longer; a robot that is heard meanwhile is never called missing, given up or reconnected. After an outage another port
  of the address is ours only with the same board uid, or by its clock (it runs on, or it was switched on after the last packet of
  our robot).
- The profile has one address and one port, the type is Auto by default. No field for a sysid or a second port in the window; an old
  profile with two ports keeps them and shows the second one. `--sysid` is for the console only.
- Auto tries UDP, TCP client and TCP listen at once, UDP before TCP, and keeps the way it found; nothing is switched while
  driving. An address is asked for except with the two listen types: without it the list opens and the user picks.
- After a reconnect to the same address the robot drives at once and the board uid is checked in the background; another board
  means neutral, and ARM, the stand test (S) and writing parameters (P) are refused until «Так, це мій робот». The board belongs to a
  profile: another type, IP or port forgets it.
- A second robot noticed behind the address while driving takes nothing away: the chosen one stays under control, only ARM is refused.
- «Показати роботів» shows addresses in full without the eye, on the screen only (the user's decision, S17). It asks only robots
  in DISARM, only for the board uid, twice at most. It opens by itself only for a profile that never connected; never for one
  that worked before («Робот мовчить» with the reasons) and never while a robot is or may be armed.
- Robot parameters are written only after the user types «так», never automatically.
- One program per robot on one PC: a warning the user confirms with «так», never a hard block.
- Robot control works only in IP-camera mode; robot setup is the «Робот» tab.
- In the window G opens readiness, R edits ROI, Q switches «Режим їзди», C saves the camera layout. Existing user
  bindings take priority.
- While connected, each mapped camera_swap press cycles the visible cameras once, even before ARM.
  Keep the detector on its camera and all streams running. Only the window reports the result.

Privacy:
- IP addresses and ports are masked in journals, logs, CSV, tool output and the UI (but the list «Показати роботів», S17); an «око» button reveals them on
  screen only, in every place that has one: also the output of the tools, never the journal, logs or files (S16 B3). Keep localhost, 127.0.0.1, the default bind address and standalone local 14550 visible. Remote ports
  (including 14550), non-default local ports and credentials stay masked. The eye never reveals logged passwords.
- Camera passwords are encrypted with DPAPI. Secrets never go on a child-process command line (`env:FRAMEGUARD_TOOL_SECRET_n`).

## Report format (forwarded to a reviewer)

Plain-text tables, no embedded screenshots (list screenshot file names). Per task:
- commits (hash + message) and the merge into `master`;
- tests failing before / passing after;
- full suite result and time;
- measured numbers before/after;
- new or changed settings with their tooltips;
- anything not validated;
- `git status --short`.
