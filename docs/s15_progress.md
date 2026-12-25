# S15: clean boxes, honest video check, sample recorder (branch feature/s15)

Task: `docs/s15-clean-boxes-video-check-prompt.md`. Base: `feature/s14` (96dc134).

`test_25_hz_with_cpu_load_processes` alone, three times before any change: 32.9, 39.6, 40.0 commands/s (the merge is
blocked only below 30).

## V. Video check

- V1: Ctrl+C / «Зупинити» ends the measurement, the summary and the JSON (`stopped`, `watched_s`) still come. The JSON is
  written every second (temporary file, then replace), `finished` only at the end: a killed run leaves its numbers. «Не
  працює» only with the tool's own `open_failed`.
- V2: with PyAV the stream numbers come from the session of the check (`stream_info`, `packets`), nothing else is opened.
  FFmpeg / GStreamer: the analysis is tried twice, its failure is one line and no part of the verdict. The check runs
  `display_only`: no detector model.
- V3: no smeared frames, no «не вимірюється (не тестова камера)»; they stay for our bench camera, which draws a clock.
  The quick check prints no count of corrupted frames either (the JSON keeps it, the table ignores it).
- Bench camera `typical480` through `rtsp_impair_proxy --loss 0.10`, 20 s: PyAV 11 % (281 of 2572 packets), GStreamer
  9 % (283 of 3027), TCP shows «TCP», FFmpeg «—» (its bitrate comes from the separate analysis). The proxy dropped 8.6-9.5 %.
- PyAV hid equal messages in a row: 6 x «missed 3 packets» were counted as 3 (LogRouter) and 0 (after another test);
  now 18. Cost: 6.1-6.7 ms of one core per 200 messages (0.7 %).
- V4: `ui/video_plate.py`, one plate per camera (extra cameras too), «Показувати дані відео» in the camera's menu, saved as
  `show_data` in the profile (absent = by the role). Numbers change at most once a second, the plate is as wide as three
  digits of ms, two of per cent, four of kbit/s. On UDP the state «втрата пакетів» is not written: the figure says it and
  the picture goes on. On TCP it is written, the picture waits for a key frame. White letters keep a contrast above 4.5 on
  white. Simulated 10 % loss in `link_impairment`: 10.1 % on the plate.
  Screenshots (local): `screenshots/s15/v4_plate_on_white.png`, `v4_plate_on_black.png`, `v4_plate_reconnect.png`.
