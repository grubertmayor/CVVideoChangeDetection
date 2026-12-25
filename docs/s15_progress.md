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
