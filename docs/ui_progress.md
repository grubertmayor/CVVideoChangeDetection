# S10 UI progress (U7–U10)

Plan: `docs/s10_ui_prompt.md`. Branch `feature/robot-control`. One commit per item; after each: tests, screenshots in
`docs/ui_screens/U<n>_*.png`, this file updated.

| Item | State | Commit | Notes |
| --- | --- | --- | --- |
| U0–U6 | done | de855c7 … 732ee2a | see the U4–U6 report |
| U7 video recording | done | 857ce18 | ui/recording.py, Налаштування → Вивід, «Запис відео», record.video action; tests/test_ui_recording.py (12) |
| U8 Детектор, Налаштування, Журнал | done (one commit: U8 is one item of the plan) | (U8 commit) | Журнал: tests/test_ui_journal.py (10); Налаштування: tests/test_ui_settings_pages.py (17); Детектор: tests/test_ui_detector_tab.py (7) |
| U9 docs | todo | | docs/ui_guide.md, user guide |
| U10 coverage + E2E + teleop period under load | todo | | 100 % coverage test, E2E offscreen, p50/p95/max send period |

## Decisions / deviations (for the report)

- U7 recording settings live in QSettings (like the HUD), not PARAM_SPECS: they do not touch the detector pipeline.
- U7 libx264 veryfast + tune zerolatency, crf 26, GOP 2 s; MKV clusters <= 1 s with flush_packets: a crash loses <= 1 s
  (before the cluster limit a 60-frame file had only its 541-byte header on disk).
- U7 stop: button, catalog action, robot disconnect, video stop (camera-only mode), window close. Start on first ARM
  once per robot connection (an operator stop is not undone by the next ARM).
- U7 fix of U6: catalog success lines were «Клавіша F7: Клавіша F7 → …», now «Клавіша F7 → …» (plan's form).
- U7 top-bar record chip still follows the ride CSV only (video state is on the «● Запис відео» button).
- U8a Журнал: «Події» (рівень, джерело, пошук, «лише мої дії», «групувати повтори» = repeats that differ only in
  numbers make one line ×N: flap / reconnect bursts) and «Поїздки» (journal + CSV + video grouped by robot and time: a
  CSV / video belongs to the latest journal of the same robot that started before it).
- U8b «Перевірка відео»: forms from the tools' argparse; «Запустити» opens a dialog with the run (plan: results in a
  dialog). Secrets (url / device / --password) go by env:NAME; onvif_read and rtsp_check now read env:NAME too.
- U8b «Сервіс»: tools started as they are (python -m … / the .bat for SITL), STOP = taskkill /T of the tree.
  «Профіль sim» (udp_client 127.0.0.1:14560, fake_robot) and «Профіль sitl» (tcp_client 127.0.0.1:5760).
- U8b «Конфіденційність»: show addresses on screen (eye buttons start open), [NEW], default off; password masking is
  always on (shown, not switchable).
- U8c Детектор: what already existed and stays (moved panels): algorithm, «Оптимальний пресет» + «Скинути до
  оптимальних», enable / disable detection, «Пауза обробки відео», ROI tools, confirm change, alarm volume / mute
  (PARAM_SPECS alarm_volume_pct / alarm_muted rows), «Тест звуку», section reset, reset all, save / load. New: «Камера для
  детекції» (saved in the profile, from the next video connect), stage table (now / p95 of the last 150 results,
  the whole pipeline's p95 against SuBSENSE 50 ms / GSOC 30 target, 40 limit; MOG2: no budget), «мін. рух»
  explained, events gallery (session snapshots, refresh 5 s while shown), «Показати розширені параметри» ([NEW],
  off: Advanced rows hidden in the IP window; an algorithm subsection with no Basic row — MOG2, OC-SORT — shows
  whole; the classic window shows all as before). «Тест звуку» (2 s) existed already.
- U8 app --fps: «Частота вихідного відео» ([NEW], 0 = as the source) in the classic window's output card;
  app --no-loop: the window processes a video once already (EOF ends the loop); --output: the output card path.
- Налаштування → Файли counts files when the page is first shown (window creation went from 8.9 s to 1.3–2.0 s
  with the program folder counted eagerly); the program folder is counted without subfolders, any folder stops at
  5000 files («понад N»).
- Code review of U7 + U8 (medium, 12 findings, all fixed, each with a test):
  U7: a second recording of a ride overwrote the first (now name-2.mkv …); an encoder failure stopped silently
  (now the button resets and the journal says why).
  U8: Конфіденційність was undone by every camera list reload; «Профіль sim» overwrote a profile's cameras and
  macros (now only the connection changes); path_mtu_check's targets and Сервіс arguments could put a camera
  password on a command line (now env:NAME, tools read it with from_env; several targets / quoted words split);
  a second tool run or ride report left the first process running into the window close (now ended first, and
  the ride report is closed on exit); the Події view rebuilt everything and jumped to the end on each entry (now
  O(1) append / last-line rewrite, the scroll stays when reading back); a CSV could go to an older ride (now only
  the latest journal before it; a second video goes to the ride's «+N»); «групувати повтори» merged cam1 / cam2
  (now only standalone numbers are ignored); the stage table mixed algorithms (now reset on a new algorithm or
  source); a detector camera change left the extras on the old split (now rebuilt; while the video runs the
  choice waits for the next «Підключити відео»). Also fixed: ToolRunner's delayed kill on a deleted process.
- Snapshots for commits: scratchpad/snap.sh NAME (full suite runs there while the next item is built).

## Measurements (for the report)

- U7, 60 s, 1280x720 15 fps, libx264, synthetic camera-like picture (moving gradient + object + sensor noise) on a
  VideoCanvas with a HUD label, offscreen: frames 679 (11.3 fps: the GUI timer under the 68 % feed load), dropped 0;
  CPU (one core = 100 %) feed only 68.1 %, with recording 102.2 % → recording cost 34.1 %; compose on the GUI thread
  p50 4.7 ms, p95 24.1 ms, max 40.1 ms; size 1.45 MB → 87 MB/hour (193 kbit/s). Real cameras compress worse: not measured.

