# S12 progress: nothing blocks driving, Starlink link model, fast reconnect

Task: `docs/robot-s12-starlink-prompt.md`. Branch `feature/s12-starlink`. Every number below was measured on this PC
unless marked otherwise.

## B1. Video reader must not die silently

Reproduced: an exception of `grab`/`retrieve` other than `cv2.error` ended `LatestFrameReader`'s thread; with packets
still coming (PyAV), the worker reopened only after `NO_CLEAN_FRAME_FACTOR` x stall (2.4 s at a 0.5 s stall in the test;
10 s at the 2 s default).
Now: any exception is a failed frame, logged rate-limited with addresses masked; 3 in a row, or a reader thread that
ended without a stop, reopen at once (test: < 1.0 s, main and extra camera). One bad frame: no reopen.

## B2. Drive at once after a reconnect to the same address

Reproduced: RC override after LOST -> CONNECTED always went through `reconfirm()` (trim, ARM refused) until the board
uid was read again.
Now: same transport + address + sysid + compid + autopilot + vehicle type as the last live connection -> no
`reconfirm`, user functions not suspended. The uid is still asked (AUTOPILOT_VERSION 4 x 0.5 s, was 2 x 1 s). Another uid
on that address -> `on_other_robot`: neutral at once, new ARM required after its configuration. A new UDP source is
probed every 0.4 s (was 1.0 s).

## B3. Questions and warnings never stop driving

«Driving» = our ARM / software ARM accepted and no DISARM / STOP asked since, or the robot reports armed and no
DISARM / STOP was asked (also during a link loss). A question kept while driving is asked 2 s after the DISARM unless the
operator armed again in that time (B4: SF DISARM -> ARM after a self-disarm needs no question).

Every place that sends neutral, refuses ARM or stops sending:

| # | Where | Reason | Before | After |
|---|-------|--------|--------|-------|
| 1 | tools/teleop `_ask` -> `Teleop.hold` | another control program on this PC (run lock) | neutral, ARM dropped | while driving: kept for DISARM, journal line + note; before the first drive: as before |
| 2 | same | another GCS sends control (window only) | neutral, ARM dropped | same as 1 |
| 3 | same | changed RC mapping (MappingGuard) | neutral, ARM dropped | same as 1; the mapping in use stays until DISARM |
| 4 | same | link-loss audit critical, needs «так» | neutral, ARM dropped | same as 1 (one-time question before the first drive stays) |
| 5 | same | forced ARM needs «так» | neutral, ARM dropped | same as 1 (one-time, before the first drive) |
| 6 | same | program's guess of the wheel channels needs «так» | neutral, ARM dropped | same as 1 (one-time, before the first drive) |
| 7 | same, P key (fix) | operator's own key | neutral, ARM dropped | while driving: asked without hold; else as before |
| 8 | `Teleop.set_plan` | another method / mapping (re-read) | ARM dropped, neutral | same uid while driving: plan in use stays until DISARM; another uid: as before |
| 9 | `Teleop.set_plan` | plan with `arm_refused` (identity doubt, guess, mapping change) | ARM dropped, trim | same as 8 |
| 10 | `Teleop._tick` keep plan | wait / blocked plan (failed or partial re-read) | neutral by the last working plan | same uid while driving: sticks by the plan in use; after DISARM: neutral as before (S9.0, never silent) |
| 11 | `Teleop.reconfirm` | new connection (RC override) | trim, ARM refused until uid read | same address + robot: nothing (B2); else as before |
| 12 | `Teleop.other_robot` (new) | another board uid on the same address | (none: the same plan went on) | neutral, new ARM after its configuration |
| 13 | `Teleop._on_target` | unverified UDP replacement source | neutral, new ARM, wait config | stays (another uid / unknown board) |
| 14 | `Teleop._tick` DISARM / STOP | operator | neutral, DISARM repeated | stays |
| 15 | `Teleop._tick` `_tcp_hold` | TCP: silence from the robot | one neutral, then no stick commands | stays (link loss; R2 revisits) |
| 16 | `Teleop._tick` joystick lost | radio unplugged | neutral, then silence if disarmed | stays |
| 17 | `Teleop._tick` reverse pending | operator flipped the reverse switch | neutral until sticks centred | stays: the operator's own switch; avoids a jump in direction |
| 18 | `_arm_block_reason` | question open / plan wait or blocked / arm_refused / reconfirm / ack_needed | ARM refused | stays; while driving no new question opens (1-7), so this never stops a drive |
| 19 | `_arm_block_reason` | no live link / joystick off / sticks off centre at a manual ARM | ARM refused | stays |
| 20 | `_execute` ARM | request older than 1 s, MANUAL not set or set > 2 s after the request, DISARM meanwhile | ARM refused | stays: ARM is a one-shot action on a live link, never late |
| 21 | `Teleop._watch_battery` | low / critical battery | journal + status only | unchanged (B5 proves it) |
| 22 | `Teleop._watch_quality` | bad link quality | journal only | unchanged |
| 23 | tools/teleop S key | stand check | software STOP, plan blocked | stays: the stand check |
| 24 | `_tick` no MANUAL_CONTROL in the profile | unknown scheme before the first drive | no sending | stays |
| 25 | window (ui) | STOP button / Space / Pause | STOP request | stays (operator) |

## B4. No disarm on a link loss; the program never arms by itself

Not a code finding to reproduce: proven with tests on fake_robot (UDP, `tests/test_s12_link_loss_rearm.py`).
Changed: the audit level `rearm` (manual_control, FS_ACTION changes the mode or disarms, the robot stops within
1.5 s) replaces `critical` for that case; the fix (FS_ACTION 0) is offered once per robot with «так», a refusal drives
on with a journal note; a self-disarm while driving gives one line «Робот роззброївся[ (автопілот: «…»)]: перемкніть SF:
DISARM → ARM», the autopilot's reason only from its own STATUSTEXT.

| Case (fake_robot, UDP) | Result |
|------------------------|--------|
| FS_ACTION 0, MANUAL_CONTROL, outages 2 / 5 / 60 s | sticks at the robot 0.05 / 0.04 / 0.04 s after the link is back; 0 ARM, 0 mode commands; armed, MANUAL |
| FS_ACTION 0, RC override (scaled pass-through), outages 2 / 5 / 60 s | 0.04 / 0.02 / 0.06 s; 0 ARM, 0 mode commands |
| FS_ACTION 0, 20 pauses of 1.0-2.5 s | 0 ARM, 0 mode commands, 0 new connections; every recovery < 1.5 s |
| FS_ACTION 5 (Terminate) during a 4 s outage | the line, 0 commands until the switch moves; then 1 ARM, 0 mode |
| FS_ACTION 2 (HOLD) during a 4 s outage | 0 commands until the switch moves; then 1 MANUAL + 1 ARM |
| DISARM during a 4 s outage | done when the link returns, 0 ARM |

What the operator does after an outage, per robot setting:

| Robot setting | After the link returns |
|---------------|------------------------|
| FS_ACTION 0 (bucefal2) | nothing: drives with the sticks at once |
| FS_ACTION 2 HOLD / other mode | SF: DISARM → ARM (the program sets MANUAL and arms) |
| FS_ACTION 5 Terminate | SF: DISARM → ARM (one ARM) |
| RC override with software ARM (robot1) | nothing (the autopilot's armed state is not used) |

## B5. Battery: warning only

Our program: proven by `tests/test_s12_battery.py` (low 3.45 V/cell and critical 3.2 V/cell): ARM sent, sticks at
the robot, user functions see the ARM, no neutral, no DISARM. Unchanged code: battery was already journal + status only.
The autopilot: BATT_MONITOR / BATT2_MONITOR are read with the configuration; a monitored battery's BATTn_FS_LOW_ACT,
BATTn_FS_CRT_ACT (only when its LOW/CRT threshold is set), BATTn_ARM_VOLT, BATTn_ARM_MAH are read once (optional: never
a partial read, never asked again on a reconnect). The audit text says what the robot does («батарея: низький заряд →
HOLD, ARM заборонено нижче 11 В»); the P key / robot_audit / «Виправити…» offer «лише попередження» (the actions and
ARM limits to 0) with «так». The one-time re-ARM offer of B4 writes only the link-loss change.

## B6. TCP control reconnect without long pauses

Reproduced: `reconnect_max_s` 5 s; a robot back after 12 s off was reached 1.68 s and 3.72 s after it came up (two
runs of the test). Now 1.0 s [ПРИПУЩЕННЯ]: 0.70 / 0.74 / 0.76 s (three runs). Robot off for 12 s on Windows loopback:
4 attempts (a refused connect itself takes ~2 s here), 3 journal lines, CPU 0.02-0.06 s of 12 s. Extrapolated to an
hour: ≤ 3600 attempts (≈ 1200 on loopback, ≈ 900 with the 3 s connect timeout to an unreachable host), journal 3 +
1 per 30 s = 123 lines, the log 1st/10th/100th/every 1000th. Not a setting in `params.py` (robot link settings).

## B7. Small findings

- `video_advice.py` / `docs/weak_link_setup.md`: the key frame advice now says «раз на 1 с (16 кадрів при 16 кадр/с),
  не рідше ніж раз на 1.5 с»; the warning threshold stays 1.5 s.
- `pyav_capture.py`: the `NO_SIGNAL_S` comment stood at `LAG_FLOOR_DRIFT_PER_S`; moved.
- `robot/settings.py`: raw docstring (`\C` was an invalid escape, a SyntaxWarning).
- PyAV timeouts on Windows (loopback, measured with a silent RTSP server and a TCP relay that freezes mid-stream,
  script kept out of Git):

| Case | Setting | Ended after |
|------|---------|-------------|
| open, server accepts and never answers | open timeout 2000 / 5000 ms | 2.21 / 5.03 s (PyAvOpenError) |
| read, TCP stream freezes, socket stays open | silence timeout 2000 / 4000 ms | 4.15 / 8.07 s (state 'dead'); release 0.54 s |
| same, plus FFmpeg `timeout` option (µs) | 2000 / 4000 ms | 4.16 / 8.08 s: no change |

  Both end the hanging socket; the read ends after about twice the value (FFmpeg's RTSP demuxer waits once more). The
  `timeout` option does not change it, so it is not added. The worker does not depend on it: PyAV's silence rule reopens
  at `rtsp_stall_timeout_ms` of no packets. R1 separates «start a second session» from «give up the old one».

## N1. Records and what the link did

Found in the project folder only (read-only; nothing copied into Git but the reduced traces):

| Record | Ride | Length | Transport | What it holds | Used |
|--------|------|--------|-----------|---------------|------|
| bucefal_try1.csv + journal 12-01-40 | 2026-12-15 | 90 s | UDP (journal) | 30 columns; never got a HEARTBEAT | no link data |
| bucefal_try2.csv + journal 12-27-51 | 2026-12-15 «b» | 727 s | UDP [ПРИПУЩЕННЯ: no TCP reconnect lines] | 30 columns at 20 Hz | fit |
| bucefal_try3.csv + journal 12-41-07 | 2026-12-15 «c» | 871 s | same | same | check (not fitted) |
| logs/robot/2026-12-20_16-34-21_BUCEFAL.csv + journal 16-29-51 | 2026-12-20 «b» | 439 s (from t = 269 s) | same | same | fit |
| journals 2026-12-20_16-20-14, 16-42-12 | 2026-12-20 «a», «c» | 574 s, 1624 s | same | journal only (LOST, Radio Failsafe, loss lines) | check of long outages |
| tests/data/ride_2026-12-15_link.csv | 2026-12-15 | 4045 rows | | t, link, silence of try2/3 (S7 C1) | no: the full records are here |
| 2026-12-20_16-42-12_BUCEFAL.mkv | 2026-12-20 | 13 MB | | the shown video, no packet timing | no |
| s45_*.csv/jsonl (2026-12-08), 2026-12-12 journals | earlier | | | older columns (no RTT, silence, rx) | no |

Missing: a packet-level video record; anything from the robot's side (the uplink is seen only through «Radio Failsafe»);
loss from sequence numbers in the CSV (only the journal's «втрати N %» lines); RTT is one TIMESYNC sample per 2 s; the
record of 2026-12-20 covers 439 s of ~2900 s.

`pixi run fit_link RECORD.csv --journal JOURNAL.jsonl [--json] [--trace]` (tools/sim/fit_link.py). Per ride:

| Ride | RTT p50 / p95 / max, ms | RTT step p50 / p95, ms (per 2 s) | Silences ≥ 0.25 s: n, p50 / p95 / max, s | ≥ 3 s | Loss p50 / p95 (5-s mean) | Low / high phase: p50 length, loss | Bursts ≥ 50 % (1 s) |
|------|------|------|------|------|------|------|------|
| 12-15 b | 132 / 419 / 538 | 25 / 277 | 291: 0.39 / 0.70 / 1.66 | 0 | 8.9 % / 23 % | 5 s 3.8 %; 5.5 s 14.9 % | 18 |
| 12-15 c | 136 / 426 / 538 | 34 / 261 | 228: 0.38 / 0.67 / 1.11 | 0 | 12.3 % / 20 % | 6 s 4.1 %; 9 s 14.5 % | 6 |
| 12-20 b | 120 / 163 / 239 | 8 / 39 | 17: 0.39 / 10.7 / 14.1 | 5 | 10.6 % / 14 % | 2.5 s 8.4 %; 8 s 11.7 % | 0 |
| 12-20 a, b, c (journals, LOST) | | | 16 outages ≥ 3 s in ~2900 s: p50 9.3, max 15.4 s; one per ~3 min | 16 | | | |

- Two regimes: 2026-12-15 high loss, frequent 0.3-0.7 s silences (one per ~1.5 s), RTT spikes to 400-540 ms, nothing
  ≥ 3 s; 2026-12-20 steady RTT ~120 ms, lower loss, rare long outages 3.6-15.4 s, nothing between 1.7 and 3.6 s.
- Direction: 2026-12-20: 15 of 16 long outages both ways (the autopilot's «Radio Failsafe» / «Cleared» at the return),
  1 unknown. 2026-12-15: 23 silences ≥ 0.7 s while driving without a failsafe text (the uplink may have held, or the
  text was lost; the failsafe time of that day is not in the journal), 1 both ways.
- ~15 s: tested, not seen. Autocorrelation of RTT, loss and silence at 15 s stays inside the noise band on every
  ride (strongest lag 2 s: slow change); silence starts and RTT spikes do not cluster at the wall clock modulo 15 s
  (Rayleigh p 0.16-0.73). The 15-s spike of `field-starlink` is not in the records.
- Loss estimate: from the received rate against the rate the journal's loss implies; at the journal's moments
  estimate p50 9.7 / 7.1 / 7.8 % vs the journal's 7.5 / 6.0 / 6.0 % (≈ +2 pp).
- Limits: MAVLink messages (small, ~30/s), not video packets; RTT is a round trip (one-way = RTT/2 [ПРИПУЩЕННЯ]);
  silences are seen on the way to the PC only; loss is estimated [ПРИПУЩЕННЯ]; a silence ≥ 0.25 s is a cut
  [ПРИПУЩЕННЯ]; no packet-level video record.
- Reduced traces (t_s, dur_s, rtt_ms, loss, episode; no address): `tools/sim/traces/ride_2026-12-15b.csv`,
  `ride_2026-12-15c.csv`, `ride_2026-12-20b.csv`.

## N2. Link model

`tools/sim/link_model.py`, profiles in `tools/link_impairment.py` (every proxy: `--profile`, `--trace`,
`--trace-start`); `field-starlink` unchanged (a test pins it).
- `starlink-replay`: plays `ride_2026-12-20b` (deterministic, loops after 439 s).
- `starlink-fit`: seeded; 10-30 s blocks of both 2026-12-15 rides [ПРИПУЩЕННЯ: block length] and the long outages of
  2026-12-20 (20 an hour at uniform random times, lengths the 16 measured ones in a seeded order). 1 h, loops.
- `starlink-stress`: 120 s (`tools/sim/traces/stress_120s.csv`): calmest 10 s of 2026-12-20, 1 s outage, lossiest
  14 s of 2026-12-15, 3 s outage, the 15 s with the highest RTT (394 ms, with its own short silences), 6 s outage,
  15 s calm, 14 s outage, 20 s + 22 s typical (~10 % loss). The pieces are found by the code, not hand-picked.
- One-way delay = RTT / 2, the same loss both ways, a cut drops what is sent in it (a cut that also took packets in
  flight merged the 0.3-0.5 s silences at a 200-ms delay) [ПРИПУЩЕННЯ each]. Video and MAVLink: the same `--trace-start`
  and seed; an RTSP session's own seed does not change the trace (test).

Check (`pixi run link_model --check`: MAVLink at 30 messages/s and TIMESYNC every 2 s through the model in simulated
time, the same fit_link extraction):

| Model vs ride | RTT p50 | RTT p95 | Loss p50 | Silences/min | Silence p50 | Silence p95 | Long/h |
|---|---|---|---|---|---|---|---|
| replay vs 2026-12-20b | 1.02× | 1.03× | 1.01× | 1.00× | 1.31× ✗ | 1.00× | 1.00× |
| fit from «b» vs «c» (not used) | 0.94× | 0.92× | 1.10× | 1.66× ✗ | 1.00× | 1.30× ✗ | - |
| fit from «c» vs «b» (not used) | 1.06× | 1.04× | 1.35× ✗ | 0.60× ✗ | 1.04× | 0.99× | - |
| ride «b» vs ride «c» (no model) | 0.96× | 0.98× | 0.78× ✗ | 1.58× ✗ | 1.00× | 1.00× | - |
| fit, long outages vs 2026-12-20 (3 sessions) | | | | | | | 1.01×; length p50 1.06× |
| stress: outages 1 / 3 / 6 / 14 s | 1.04 / 2.96 / 5.82 / 13.99 s | | | | | | |

- Replay: 15 of 16 silences of the ride reappear at the same time (±0.15 s), length difference p50 0.03 s; the
  median of 16 moves because two silences 0.1 s apart merge into one.
- What does not match, and why: the rate of short silences and the loss level differ between the two rides of the
  same day by 1.58× and 0.78× (row 4): a model fitted on one ride cannot be closer to the other than the rides are
  to each other. The shipped fit uses both rides (silences 1.27×, loss 1.08×, RTT 0.94-0.97× of «c»).
- Weaker: only two usable rides for loss and RTT (one day), the long outages from one day (16 events); the RTT is
  sampled every 2 s, so faster delay changes are not in the model (jitter ±10 ms [ПРИПУЩЕННЯ]); the uplink
  loss is not measured.
