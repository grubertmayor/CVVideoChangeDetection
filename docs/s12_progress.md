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

## N3. Baseline (today's defaults)

`pixi run link_bench` (tools/sim/link_bench.py): bench camera -> rtsp_impair_proxy -> the app's CaptureWorker
(video_link_check, `--settings defaults`, detection off) and, at the same time, our MavLink client -> lossy_relay ->
fake_robot (MANUAL_CONTROL 25 Hz, the same transport), both with the same profile, seed 1 and `--trace-start`.
120 s a cell, 2 cells at a time (two queues on other ports), 2026-12-23 20:15-21:14 (about 2 h of cell time). Results:
`.bench/s12_baseline_pyav.json`, `s12_baseline_other.json`, `s12_baseline_noise.json` (local, not in Git).

Columns: delay of the shown frame p50/p95 ms; frozen time / longest freeze s; damaged frames shown; reopens (needless:
no outage in the 5 s before); video recovery p50 s by outage length (1 / 3 / 6 / 14 s: link back -> first new clean
frame); command age at the robot p50/p95 ms (the command in effect, so an outage adds its length); longest gap
between commands at the robot s; control recovery p50 s (link back -> first command at the robot); back to
CONNECTED in the program; false LOST; CPU of the video / control process %; video / control kbit/s down.
Recovery and false LOST only on trace links (their outage times are known). `-` = no outage of that length.

```
cell                                         | delay p50/p95 | frozen/longest s | damaged | reopens (needless) | video rec 1/3/6/14 s | cmd age p50/p95 | cmd gap s | ctl rec 1/3/6/14 s | CONNECTED rec    | false LOST | CPU v/c % | kbit/s v/c
---------------------------------------------+---------------+------------------+---------+--------------------+----------------------+-----------------+-----------+--------------------+------------------+------------+-----------+-----------
weak · starlink-replay · pyav-tcp            | 182/395       | 35.5/11.0        | 0       | 2 (0)              | 0.4/3.9/4.4/-        | 183/4013        | 9.3       | 0.1/0.7/2.8/-      | 1.3/0.8/3.0/-    | 1          | 18/6      | 280/5     
weak · starlink-replay · pyav-udp            | 175/229       | 105.3/13.1       | 0       | 4 (1)              | 3.5/3.2/3.1/-        | 93/2322         | 6.6       | 0.1/0.1/0.1/-      | 0.6/0.3/0.1/-    | 0          | 10/5      | 279/5     
weak · starlink-fit · pyav-tcp               | 201/444       | 58.3/11.6        | 0       | 2 (0)              | 0.7/-/5.3/-          | 310/4430        | 9.2       | 0.7/-/1.6/-        | 0.4/-/1.9/-      | 1          | 15/5      | 282/5     
weak · starlink-fit · pyav-udp               | 187/341       | 95.0/35.1        | 0       | 2 (0)              | 0.8/-/10.3/-         | 111/970         | 6.4       | 0.2/-/0.1/-        | 0.8/-/0.2/-      | 0          | 9/5       | 284/5     
weak · starlink-stress · pyav-tcp            | 174/415       | 55.2/17.6        | 0       | 4 (0)              | 3.7/5.4/3.2/3.7      | 299/13069       | 19.0      | 1.8/1.6/1.5/5.1    | 0.7/1.9/3.5/5.0  | 0          | 14/7      | 249/5     
weak · starlink-stress · pyav-udp            | 169/296       | 97.3/23.9        | 0       | 5 (2)              | 3.0/6.0/3.9/6.9      | 98/8098         | 14.0      | 0.3/0.1/0.1/0.1    | 3.3/0.1/0.1/0.1  | 0          | 10/7      | 242/5     
weak · lte-bad · pyav-tcp                    | 230/461       | 45.6/8.0         | 0       | 5 (-)              | -                    | 210/15480       | 18.3      | -                  | -                | -          | 16/14     | 284/5     
weak · lte-bad · pyav-udp                    | 216/306       | 42.8/6.0         | 0       | 1 (-)              | -                    | 145/665         | 3.1       | -                  | -                | -          | 16/14     | 294/5     
weak · relay-tcp-like · pyav-tcp             | 170/194       | 30.5/3.2         | 0       | 0 (-)              | -                    | 95/1327         | 1.5       | -                  | -                | -          | 19/5      | 298/5     
weak · relay-tcp-like · pyav-udp             | 173/1334      | 16.2/1.6         | 0       | 0 (-)              | -                    | 96/1326         | 1.5       | -                  | -                | -          | 22/6      | 295/5     
weak · none · pyav-tcp                       | 101/110       | 0.0/0.0          | 0       | 0 (-)              | -                    | 21/33           | 0.1       | -                  | -                | -          | 22/6      | -/5       
weak · none · pyav-udp                       | 100/109       | 0.0/0.0          | 0       | 0 (-)              | -                    | 20/40           | 0.0       | -                  | -                | -          | 22/4      | -/5       
typical480 · starlink-replay · pyav-tcp      | 256/497       | 45.1/12.4        | 0       | 2 (0)              | 2.0/4.0/5.6/-        | 196/4247        | 9.6       | 0.4/0.9/2.8/-      | 2.0/0.7/2.9/-    | 1          | 26/5      | 1242/5    
typical480 · starlink-replay · pyav-udp      | 137/178       | 99.4/49.8        | 0       | 8 (4)              | 4.2/2.8/10.7/-       | 93/2342         | 6.7       | 0.1/0.1/0.1/-      | 0.5/0.3/0.2/-    | 0          | 12/5      | 1193/5    
typical480 · starlink-fit · pyav-tcp         | 302/4442      | 72.5/20.6        | 0       | 2 (0)              | 1.7/-/2.6/-          | 449/32449       | 38.3      | 0.8/-/30.4/-       | 0.5/-/3.1/-      | 0          | 22/6      | 1228/5    
typical480 · starlink-fit · pyav-udp         | 158/296       | 104.4/71.1       | 0       | 6 (1)              | 17.7/-/44.8/-        | 105/895         | 6.4       | 0.1/-/0.1/-        | 0.9/-/0.4/-      | 0          | 13/5      | 1188/5    
typical480 · starlink-stress · pyav-tcp      | 151/492       | 65.7/21.1        | 0       | 4 (1)              | 0.8/5.4/4.0/7.1      | 298/13018       | 18.9      | 1.8/1.6/1.5/5.0    | 1.3/1.9/3.7/5.1  | 0          | 21/7      | 1130/5    
typical480 · starlink-stress · pyav-udp      | 133/257       | 102.8/33.3       | 0       | 6 (3)              | 11.6/5.6/4.5/21.4    | 101/8091        | 14.0      | 0.3/0.1/0.1/0.1    | 0.2/0.2/0.2/0.2  | 0          | 15/8      | 1067/5    
typical480 · lte-bad · pyav-tcp              | 555/5402      | 107.6/17.2       | 0       | 11 (-)             | -                    | 212/15452       | 18.2      | -                  | -                | -          | 13/14     | 1222/5    
typical480 · lte-bad · pyav-udp              | 179/242       | 104.6/19.4       | 0       | 3 (-)              | -                    | 148/658         | 3.0       | -                  | -                | -          | 15/13     | 1289/5    
typical480 · relay-tcp-like · pyav-tcp       | 131/147       | 36.8/4.2         | 0       | 0 (-)              | -                    | 93/1324         | 1.5       | -                  | -                | -          | 36/6      | 1330/5    
typical480 · relay-tcp-like · pyav-udp       | 135/1307      | 15.6/1.5         | 0       | 0 (-)              | -                    | 92/1332         | 1.5       | -                  | -                | -          | 47/6      | 1318/5    
typical480 · none · pyav-tcp                 | 61/69         | 0.0/0.0          | 0       | 0 (-)              | -                    | 20/40           | 0.0       | -                  | -                | -          | 48/6      | -/5       
typical480 · none · pyav-udp                 | 60/69         | 0.0/0.0          | 0       | 0 (-)              | -                    | 21/41           | 0.0       | -                  | -                | -          | 49/4      | -/5       
weak · starlink-replay · ffmpeg-tcp          | 181/411       | 30.7/9.2         | 0       | 2 (0)              | 0.5/3.8/2.4/-        | 199/4010        | 9.3       | 0.2/0.8/2.8/-      | 9.0/0.7/12.6/-   | 1          | 16/6      | 279/5     
weak · starlink-replay · ffmpeg-udp          | 175/258       | 16.8/6.9         | 804     | 2 (0)              | 1.1/2.6/5.5/-        | 96/2346         | 6.6       | 0.1/0.1/0.1/-      | 0.8/0.3/0.2/-    | 0          | 18/5      | 286/5     
weak · starlink-replay · gstreamer-tcp       | 185/438       | 30.4/7.8         | 0       | 2 (0)              | 0.6/1.9/1.3/-        | 194/4014        | 9.3       | 0.5/0.7/2.8/-      | -/5.5/3.0/-      | 1          | 21/6      | 276/5     
weak · starlink-replay · gstreamer-udp       | 178/270       | 13.7/7.7         | 722     | 2 (0)              | 1.9/3.4/1.3/-        | 92/2342         | 6.6       | 0.1/0.2/0.1/-      | 0.5/0.2/0.1/-    | 0          | 22/5      | 275/5     
weak · starlink-fit · ffmpeg-tcp             | 197/655       | 59.4/9.6         | 0       | 4 (0)              | 0.8/-/2.7/-          | 316/4596        | 9.2       | 0.7/-/2.9/-        | 0.3/-/3.0/-      | 0          | 15/5      | 269/5     
weak · starlink-fit · ffmpeg-udp             | 181/356       | 30.0/10.0        | 615     | 1 (0)              | 1.2/-/8.7/-          | 108/967         | 6.4       | 0.2/-/0.1/-        | 0.3/-/1.2/-      | 0          | 17/5      | 282/5     
weak · starlink-fit · gstreamer-tcp          | 215/900       | 57.5/14.1        | 0       | 1 (0)              | 0.7/-/4.9/-          | 298/4338        | 9.2       | 0.7/-/1.6/-        | 2.5/-/3.0/-      | 1          | 18/6      | 267/5     
weak · starlink-fit · gstreamer-udp          | 191/409       | 24.7/8.4         | 634     | 1 (0)              | 1.1/-/16.9/-         | 110/921         | 6.4       | 0.1/-/0.1/-        | 0.9/-/0.3/-      | 0          | 19/5      | 281/5     
weak · starlink-stress · ffmpeg-tcp          | 175/519       | 53.2/16.3        | 0       | 4 (0)              | 0.8/5.5/3.4/2.4      | 303/13014       | 18.9      | 1.8/1.5/1.5/5.0    | 1.3/1.9/3.6/5.1  | 0          | 14/7      | 243/5     
weak · starlink-stress · ffmpeg-udp          | 172/308       | 35.2/13.5        | 615     | 2 (0)              | 2.3/1.8/3.7/3.7      | 104/8094        | 14.0      | 0.2/0.1/0.1/0.1    | 4.0/1.5/0.3/0.3  | 0          | 16/8      | 252/5     
weak · starlink-stress · gstreamer-tcp       | 179/497       | 50.4/16.3        | 0       | 4 (0)              | 0.8/4.3/2.2/2.4      | 300/13010       | 18.9      | 1.8/1.7/1.5/5.0    | 1.3/1.8/3.7/5.1  | 0          | 16/8      | 236/5     
weak · starlink-stress · gstreamer-udp       | 177/298       | 37.5/16.6        | 513     | 3 (0)              | 4.6/5.7/2.6/4.6      | 100/8130        | 14.1      | 0.3/0.1/0.1/0.1    | 1.3/1.4/0.3/0.3  | 0          | 17/7      | 234/5     
typical480 · starlink-replay · ffmpeg-tcp    | 275/665       | 43.5/12.3        | 0       | 4 (1)              | 0.3/3.8/7.7/-        | 193/4012        | 9.4       | 0.4/0.7/2.8/-      | 1.2/0.8/2.9/-    | 1          | 27/6      | 1217/5    
typical480 · starlink-replay · ffmpeg-udp    | 134/190       | 18.8/12.0        | 2373    | 2 (0)              | 15.1/5.6/9.6/-       | 92/2342         | 6.6       | 0.1/0.1/0.1/-      | 0.8/0.3/0.2/-    | 0          | 38/6      | 1267/5    
typical480 · starlink-replay · gstreamer-tcp | 297/582       | 32.9/7.8         | 0       | 3 (0)              | 0.2/1.7/1.3/-        | 198/4008        | 9.3       | 0.7/0.7/2.8/-      | 1.3/0.6/3.0/-    | 1          | 30/6      | 1217/5    
typical480 · starlink-replay · gstreamer-udp | 153/212       | 15.6/8.8         | 1805    | 2 (0)              | 7.4/6.3/10.2/-       | 94/2364         | 6.7       | 0.1/0.1/0.1/-      | -/0.3/0.2/-      | 0          | 36/5      | 1205/5    
typical480 · starlink-fit · ffmpeg-tcp       | 315/1045      | 52.0/17.9        | 23      | 2 (0)              | 0.7/-/2.8/-          | 286/4336        | 9.4       | 0.6/-/1.7/-        | 1.1/-/12.7/-     | 0          | 28/5      | 1270/5    
typical480 · starlink-fit · ffmpeg-udp       | 153/296       | 25.4/15.2        | 1724    | 1 (1)              | 2.2/-/22.0/-         | 103/983         | 6.5       | 0.2/-/0.1/-        | 0.8/-/0.3/-      | 0          | 31/5      | 1173/5    
typical480 · starlink-fit · gstreamer-tcp    | 303/888       | 60.2/15.9        | 0       | 3 (1)              | 0.7/-/5.7/-          | 326/13007       | 18.8      | 0.7/-/7.4/-        | 0.6/-/2.5/-      | 2          | 29/6      | 1176/5    
typical480 · starlink-fit · gstreamer-udp    | 166/456       | 26.7/14.9        | 1460    | 1 (0)              | 2.9/-/22.5/-         | 105/955         | 6.4       | 0.2/-/0.1/-        | 0.9/-/0.4/-      | 0          | 35/5      | 1235/5    
typical480 · starlink-stress · ffmpeg-tcp    | 254/978       | 63.6/13.2        | 0       | 5 (2)              | 0.8/5.4/4.2/1.4      | 301/13010       | 18.9      | 1.8/1.7/1.5/5.0    | 0.9/1.9/3.7/5.1  | 0          | 24/8      | 1092/5    
typical480 · starlink-stress · ffmpeg-udp    | 133/263       | 32.8/13.7        | 1705    | 2 (0)              | 4.3/2.0/8.9/43.9     | 105/8095        | 14.0      | 0.2/0.1/0.1/0.1    | 1.2/1.7/0.6/0.6  | 0          | 31/8      | 1134/5    
typical480 · starlink-stress · gstreamer-tcp | 201/591       | 54.2/16.6        | 0       | 4 (1)              | 2.5/4.3/7.4/2.7      | 330/16009       | 18.9      | 10.6/1.6/4.1/5.0   | 1.3/1.8/3.6/24.2 | 0          | 26/8      | 961/5     
typical480 · starlink-stress · gstreamer-udp | 137/169       | 65.7/38.5        | 588     | 3 (1)              | 10.0/12.7/3.6/42.6   | 100/8089        | 14.0      | 0.2/0.1/0.1/0.1    | 3.8/1.5/0.4/0.4  | 0          | 23/8      | 974/5     
weak · starlink-stress · pyav-udp #1         | 174/215       | 94.7/20.9        | 0       | 3 (0)              | 1.3/6.2/3.0/7.0      | 101/8121        | 14.1      | 0.3/0.1/0.1/0.1    | 3.8/1.5/0.4/0.4  | 0          | 13/9      | 250/5     
```

Noise (weak · starlink-stress · pyav-udp, 4 runs incl. the matrix one): delay p50 169-175 ms, p95 197-309 ms;
frozen 92.6-97.3 s; longest freeze 19.6-23.9 s; video recovery for one 1-s outage 1.3-8.5 s, for the 14-s one
4.6-7.6 s (one outage per length in a cell: recovery per length is noisy, use several cells); command age p95 8.1 s
in all; control recovery 0.1-0.3 s. A difference inside these ranges is not an improvement.

What the baseline shows (no change made yet):
- PyAV UDP is frozen 92-105 s of 120 s on every Starlink trace (it holds the picture until a clean key frame and
  ~10 % loss rarely lets one through); FFmpeg/GStreamer UDP keep moving (frozen 14-66 s) but show 513-2373 damaged
  frames. TCP: 0 damaged, frozen 30-73 s, delay p95 395-4442 ms (TCP queues).
- Video recovery after a 6-14 s outage: 1.3-10 s on TCP, up to 22-45 s on UDP (typical480).
- Control on TCP: commands delivered after the outage are old (age p95 4.0-16 s on traces, 13-15 s on lte-bad);
  the longest gap at the robot 9-38 s vs 6-14 s on UDP; back to CONNECTED up to 12.6-24.2 s in some TCP cells.
  On UDP the first command reaches the robot 0.1-0.3 s after the link is back.
- False LOST: 0-2 per cell (TCP cells; a LOST without 3 s of cut).
- 11 cells have one outage of the trace with no video recovery measured (the cell ended inside the freeze or the
  first frame after it was damaged).
- Needless reopens: 0-4 per cell (video), mostly on UDP.
- No link: delay p95 69-110 ms, nothing frozen, command age p95 33-41 ms.

## B8. A question must not disappear when the robot is already armed at the start

`Teleop.driving()` was true for any robot the HEARTBEAT showed armed, so a robot armed before the program started
(or by another program) counted as «driven» and a question waited for a DISARM that never came from us. Now
«driving» = the operator's own ARM in this session (`_operator_armed`), until a HEARTBEAT newer than that ARM says
disarmed (the replica's ACK comes before its HEARTBEAT). Commit 765a01e.
Tests (failed before): `test_s12_no_block.ArmedAtStartTests` (2); the S9 keep-alive fixture now arms through the
operator. test_teleop 63 OK, related 68 OK.

## N4. Corrected link model

1. **TCP with congestion control** (`tools/sim/tcp_model.py`, profiles with `tcp_cc`: the S12 ones only; the old
   profiles are unchanged). Reno (growth per ACKed segment, slow start with ABC L=2), loss found when one later
   segment arrived (RACK-like, the link keeps order), tail loss probe, delayed ACKs (Windows: 2 segments or
   200 ms), RTO srtt + 4·rttvar, min 0.3 s, initial 1 s, doubling to 60 s; MSS 1240 B, send buffer 64 kB
   [ПРИПУЩЕННЯ both]. The camera side reads the server only while the buffer has room: a stream too big for the
   link queues at the camera and is dropped there. Simplified: no SACK blocks (RACK on an in-order link finds the
   same losses), no CUBIC (this PC runs CUBIC; at 130 ms and these losses Reno and CUBIC are close), no pacing.
   Check (bulk transfer, RTT 130 ms, 6 seeds, model / 1.22·MSS/(RTT·√p)):

   | loss | 2 % | 5 % | 10 % | 18 % |
   |---|---|---|---|---|
   | model / formula | 1.19-1.35 | 1.18-1.34 | 1.02-1.13 | 0.62-0.73 |

   Inside ±35 % except the low end at 18 %: there timeouts dominate, which the formula leaves out («less when timeouts
   are frequent»). Clean link: > 3 Mbit/s. Control (MAVLink, ~5 kbit/s) runs over the same model.
2. **TCP connect** (`connect_delay`): SYN tries at 0, 1, 3, 7, 15 s (this PC: initial RTO 1 s, 4 SYN retries,
   `netsh` and the registry), each lost in a cut or with the trace's loss (SYN and SYN-ACK), give up at 31 s.
   A SYN cannot be held back on Windows loopback, so the proxy and the relay accept at once and hold the connection
   (no byte either way) for the modelled time; a failed connect is closed at 31 s. Counters «slow connects» /
   «failed connects». Test: a relay connect started 1 s into a 6-s cut completes after 4-9.5 s.
3. **Video loss vs MAVLink loss.** No `video_link_check` output from the robot is in the project folder or `logs/`.
   What exists: `logs/robot/2026-12-20_16-42-12_BUCEFAL.mkv`, 186 s of what the operator saw (≈16:56:39-16:59:45,
   15 fps, UDP). The camera area of every frame against the previous one: no still run ≥ 2 s (longest 1.9 s,
   one GOP), while the journal shows MAVLink loss 5-6 % and no LOST then. The model at that loss freezes PyAV UDP
   most of the time, so the video lost fewer packets than MAVLink there [ПРИПУЩЕННЯ: the recording shows the shown
   picture, not packets]. So every UDP comparison runs at the model's loss and at a third of it
   (`link_bench --video-loss-scale 0.33`, the video proxy only; control keeps the model's loss).
   `fit_link --video-json FILE` refits the scale from one `video_link_check --json` taken on the robot.
4. **Very heavy loss.** In the records, the share of seconds with ≥ 60 % loss: 2026-12-15b 9.8 %, 15c 3.8 %,
   20b 9.3 %; 142 of 145 such seconds contain a silence ≥ 0.25 s (all 41 on 20b); a run of ≥ 60 % without a
   silence lasts at most 1 s. The journal's «втрати N %» (10-s window): 68 lines, p50 6, p95 17, max 18, none
   ≥ 30. So a jumping «60 % and more» fits short pauses counted as loss in a short window (S11 A3); the robot
   did not send fewer messages. The model shows such seconds about as often: replay 5.2 %, fit 10.2 %, stress
   20.8 %. Added anyway, as the prompt asks: `starlink-heavy` (120 s: bursts of 30/45/60/80 % for 1-5 s every 5-20 s
   over 5 % base loss, one 20-s phase at 60 % from 60 s, both ways [ПРИПУЩЕННЯ, from the user's words]) and
   `starlink-recovery` (520 s: 5 outages each of 1, 3, 6 and 14 s in a seeded order, 20 s calm between: recovery
   gets ≥ 5 outages per length and the median and worst; point 4).
5. **Baseline rows that changed** (today's defaults, 120 s a cell, seed 1, 2 cells at a time; bench run from a
   worktree of commit 40426fa). Cells started after the first R1 edit of `app.py` measured R1 code (the bench starts
   `video_link_check` afresh per cell) and were run again; only the clean ones are here. N3 rows of the same cells
   (old model, no congestion control) first:

```
cell                                         | delay p50/p95 | frozen/longest s | damaged | reopens (needless) tries/wasted | video rec 1/3/6/14 s   | cmd age p50/p95 | cmd gap s | ctl rec 1/3/6/14 s      | CONNECTED rec          | false LOST | CPU v/c % | kbit/s v/c
---------------------------------------------+---------------+------------------+---------+---------------------------------+------------------------+-----------------+-----------+-------------------------+------------------------+------------+-----------+-----------
weak · starlink-fit · ffmpeg-tcp             | 197/655       | 59.4/9.6         | 0       | 4 (0)                           | 0.8 (11.2)/-/2.7/-     | 316/4596        | 9.2       | 0.7 (4.5)/-/2.9/-       | 0.3 (0.5)/-/3.0/-      | 0          | 15/5      | 269/5     
weak · starlink-fit · ffmpeg-udp             | 181/356       | 30.0/10.0        | 615     | 1 (0)                           | 1.2 (21.0)/-/8.7/-     | 108/967         | 6.4       | 0.2 (0.8)/-/0.1/-       | 0.3 (0.4)/-/1.2/-      | 0          | 17/5      | 282/5     
weak · starlink-fit · gstreamer-tcp          | 215/900       | 57.5/14.1        | 0       | 1 (0)                           | 0.7 (13.5)/-/4.9/-     | 298/4338        | 9.2       | 0.7 (8.3)/-/1.6/-       | 2.5 (3.0)/-/3.0/-      | 1          | 18/6      | 267/5     
weak · starlink-fit · gstreamer-udp          | 191/409       | 24.7/8.4         | 634     | 1 (0)                           | 1.1 (28.3)/-/16.9/-    | 110/921         | 6.4       | 0.1 (0.8)/-/0.1/-       | 0.9 (1.4)/-/0.3/-      | 0          | 19/5      | 281/5     
weak · starlink-fit · pyav-tcp               | 201/444       | 58.3/11.6        | 0       | 2 (0)                           | 0.7 (5.5)/-/5.3/-      | 310/4430        | 9.2       | 0.7 (8.3)/-/1.6/-       | 0.4 (0.5)/-/1.9/-      | 1          | 15/5      | 282/5     
weak · starlink-fit · pyav-udp               | 187/341       | 95.0/35.1        | 0       | 2 (0)                           | 0.8 (26.2)/-/10.3/-    | 111/970         | 6.4       | 0.2 (0.8)/-/0.1/-       | 0.8 (1.4)/-/0.2/-      | 0          | 9/5       | 284/5     
weak · starlink-replay · ffmpeg-tcp          | 181/411       | 30.7/9.2         | 0       | 2 (0)                           | 0.5 (0.8)/3.8/2.4/-    | 199/4010        | 9.3       | 0.2 (0.5)/0.8/2.8/-     | 9.0/0.7/12.6/-         | 1          | 16/6      | 279/5     
weak · starlink-replay · ffmpeg-udp          | 175/258       | 16.8/6.9         | 804     | 2 (0)                           | 1.1 (1.9)/2.6/5.5/-    | 96/2346         | 6.6       | 0.1 (0.2)/0.1/0.1/-     | 0.8/0.3/0.2/-          | 0          | 18/5      | 286/5     
weak · starlink-replay · gstreamer-tcp       | 185/438       | 30.4/7.8         | 0       | 2 (0)                           | 0.6 (0.7)/1.9/1.3/-    | 194/4014        | 9.3       | 0.5 (0.7)/0.7/2.8/-     | -/5.5/3.0/-            | 1          | 21/6      | 276/5     
weak · starlink-replay · gstreamer-udp       | 178/270       | 13.7/7.7         | 722     | 2 (0)                           | 1.9 (9.4)/3.4/1.3/-    | 92/2342         | 6.6       | 0.1 (0.2)/0.2/0.1/-     | 0.5/0.2/0.1/-          | 0          | 22/5      | 275/5     
weak · starlink-replay · pyav-tcp            | 182/395       | 35.5/11.0        | 0       | 2 (0)                           | 0.4 (0.8)/3.9/4.4/-    | 183/4013        | 9.3       | 0.1 (0.4)/0.7/2.8/-     | 1.3/0.8/3.0/-          | 1          | 18/6      | 280/5     
weak · starlink-replay · pyav-udp            | 175/229       | 105.3/13.1       | 0       | 4 (1)                           | 3.5 (6.2)/3.2/3.1/-    | 93/2322         | 6.6       | 0.1 (0.1)/0.1/0.1/-     | 0.6 (0.8)/0.3/0.1/-    | 0          | 10/5      | 279/5     
weak · starlink-stress · ffmpeg-tcp          | 175/519       | 53.2/16.3        | 0       | 4 (0)                           | 0.8 (4.9)/5.5/3.4/2.4  | 303/13014       | 18.9      | 1.8 (9.1)/1.5/1.5/5.0   | 1.3 (1.4)/1.9/3.6/5.1  | 0          | 14/7      | 243/5     
weak · starlink-stress · ffmpeg-udp          | 172/308       | 35.2/13.5        | 615     | 2 (0)                           | 2.3 (10.3)/1.8/3.7/3.7 | 104/8094        | 14.0      | 0.2 (0.7)/0.1/0.1/0.1   | 4.0 (7.0)/1.5/0.3/0.3  | 0          | 16/8      | 252/5     
weak · starlink-stress · gstreamer-tcp       | 179/497       | 50.4/16.3        | 0       | 4 (0)                           | 0.8 (3.8)/4.3/2.2/2.4  | 300/13010       | 18.9      | 1.8 (9.1)/1.7/1.5/5.0   | 1.3/1.8/3.7/5.1        | 0          | 16/8      | 236/5     
weak · starlink-stress · gstreamer-udp       | 177/298       | 37.5/16.6        | 513     | 3 (0)                           | 4.6 (10.1)/5.7/2.6/4.6 | 100/8130        | 14.1      | 0.3 (0.8)/0.1/0.1/0.1   | 1.3 (6.9)/1.4/0.3/0.3  | 0          | 17/7      | 234/5     
weak · starlink-stress · pyav-tcp            | 174/415       | 55.2/17.6        | 0       | 4 (0)                           | 3.7 (10.8)/5.4/3.2/3.7 | 299/13069       | 19.0      | 1.8 (9.1)/1.6/1.5/5.1   | 0.7 (1.3)/1.9/3.5/5.0  | 0          | 14/7      | 249/5     
weak · starlink-stress · pyav-udp            | 169/296       | 97.3/23.9        | 0       | 5 (2)                           | 3.0 (23.0)/6.0/3.9/6.9 | 98/8098         | 14.0      | 0.3 (0.7)/0.1/0.1/0.1   | 3.3 (6.4)/0.1/0.1/0.1  | 0          | 10/7      | 242/5     
typical480 · starlink-stress · ffmpeg-tcp    | 254/978       | 63.6/13.2        | 0       | 5 (2)                           | 0.8 (4.8)/5.4/4.2/1.4  | 301/13010       | 18.9      | 1.8 (9.1)/1.7/1.5/5.0   | 0.9 (1.4)/1.9/3.7/5.1  | 0          | 24/8      | 1092/5    
typical480 · starlink-stress · gstreamer-tcp | 201/591       | 54.2/16.6        | 0       | 4 (1)                           | 2.5 (14.9)/4.3/7.4/2.7 | 330/16009       | 18.9      | 10.6 (18.6)/1.6/4.1/5.0 | 1.3 (1.3)/1.8/3.6/24.2 | 0          | 26/8      | 961/5     
typical480 · starlink-stress · pyav-tcp      | 151/492       | 65.7/21.1        | 0       | 4 (1)                           | 0.8 (4.8)/5.4/4.0/7.1  | 298/13018       | 18.9      | 1.8 (9.1)/1.6/1.5/5.0   | 1.3 (1.3)/1.9/3.7/5.1  | 0          | 21/7      | 1130/5
```

   N4, TCP with congestion control and the modelled connect:

```
cell                                         | delay p50/p95 | frozen/longest s | damaged | reopens (needless) tries/wasted | video rec 1/3/6/14 s      | cmd age p50/p95 | cmd gap s | ctl rec 1/3/6/14 s       | CONNECTED rec         | false LOST | CPU v/c % | kbit/s v/c
---------------------------------------------+---------------+------------------+---------+---------------------------------+---------------------------+-----------------+-----------+--------------------------+-----------------------+------------+-----------+-----------
weak · starlink-replay · pyav-tcp            | 188/1394      | 101.7/34.1       | 0       | 9 (5)                           | 11.3 (29.6)/4.5/14.9/-    | 2532/9132       | 9.2       | 0.4 (0.8)/0.7/2.4/-      | -/2.3/3.1/-           | 2          | 10/7      | 167/5     
weak · starlink-replay · ffmpeg-tcp          | 1399/3514     | 86.5/18.6        | 0       | 10 (7)                          | 5.7 (6.4)/6.5/10.1/-      | 2176/7916       | 9.1       | 0.3 (0.8)/4.7/1.5/-      | -/1.5/2.3/-           | 1          | 9/9       | 167/5     
weak · starlink-replay · gstreamer-tcp       | 1988/8841     | 57.5/14.9        | 0       | 6 (3)                           | 6.0 (23.1)/2.2/8.4/-      | 2942/7413       | 9.0       | 0.2 (1.4)/0.6/2.5/-      | -/0.6/3.1/-           | 2          | 15/6      | 167/5     
weak · starlink-fit · pyav-tcp               | 2461/2823     | 109.8/53.3       | 0       | 6 (4)                           | 20.4 (53.0)/-/5.9/-       | 6640/20650      | 18.8      | 1.3 (18.1)/-/2.2/-       | 4.1 (16.7)/-/2.8/-    | 2          | 7/9       | 111/5     
weak · starlink-fit · ffmpeg-tcp             | 2415/3257     | 96.6/31.5        | 6       | 9 (4)                           | 14.9 (23.2)/-/7.2/-       | 5571/17171      | 18.2      | 1.7 (17.2)/-/1.3/-       | 4.0 (12.7)/-/1.3/-    | 5          | 8/6       | 115/5     
weak · starlink-fit · gstreamer-tcp          | 1922/4743     | 87.0/19.7        | 0       | 8 (2)                           | 7.3 (18.3)/-/2.3/-        | 5792/24853      | 17.0      | 1.1 (15.5)/-/8.8/-       | 23.4 (30.8)/-/14.9/-  | 3          | 11/5      | 124/5     
weak · starlink-stress · pyav-tcp            | 177/2091      | 97.4/42.3        | 0       | 7 (4)                           | 16.9 (41.4)/24.4/3.4/4.8  | 2358/15898      | 21.5      | 1.2 (7.5)/2.0/0.9/7.6    | 4.7 (9.3)/1.9/1.8/8.0 | 2          | 11/8      | 154/5     
weak · starlink-stress · ffmpeg-tcp          | 175/2548      | 92.7/38.7        | 3       | 9 (6)                           | 18.7 (43.3)/26.3/5.3/5.0  | 3658/16288      | 21.5      | 1.3 (8.3)/1.8/1.6/7.5    | 3.5 (8.0)/3.8/1.7/7.8 | 2          | 10/8      | 137/5     
weak · starlink-stress · gstreamer-tcp       | 324/5847      | 72.4/25.9        | 0       | 4 (2)                           | 13.0 (22.0)/22.6/1.6/6.3  | 1960/16840      | 21.5      | 1.5 (8.6)/2.1/1.0/7.6    | 3.2 (7.8)/5.3/1.5/7.7 | 1          | 16/9      | 156/5     
typical480 · starlink-stress · pyav-tcp      | 133/265       | 110.1/60.6       | 0       | 6 (2)                           | 16.4 (40.9)/23.9/2.9/-    | 2636/31706      | 32.8      | 13.2 (22.3)/22.8/1.8/7.5 | 3.2 (8.5)/1.8/1.9/7.9 | 1          | 9/9       | 304/5     
typical480 · starlink-stress · ffmpeg-tcp    | 129/208       | 104.9/41.6       | 8       | 8 (5)                           | 18.2 (42.8)/25.8/4.8/-    | 2741/16361      | 21.4      | 1.2 (8.1)/1.9/1.5/7.5    | 2.6 (8.1)/2.1/1.5/7.5 | 1          | 10/8      | 301/5     
typical480 · starlink-stress · gstreamer-tcp | 138/1862      | 100.9/58.8       | 0       | 2 (1)                           | 15.7 (40.3)/23.3/2.3/44.9 | 2048/16008      | 21.5      | 1.1 (8.4)/1.7/1.8/7.6    | 1.8 (5.5)/1.6/2.3/8.5 | 2          | 14/8      | 291/5
```

   N4, UDP with the video loss at a third of the model's:

```
cell                                                    | delay p50/p95 | frozen/longest s | damaged | reopens (needless) tries/wasted | video rec 1/3/6/14 s    | cmd age p50/p95 | cmd gap s | ctl rec 1/3/6/14 s    | CONNECTED rec         | false LOST | CPU v/c % | kbit/s v/c
--------------------------------------------------------+---------------+------------------+---------+---------------------------------+-------------------------+-----------------+-----------+-----------------------+-----------------------+------------+-----------+-----------
weak · starlink-replay x0.33 video loss · pyav-udp      | 177/215       | 85.0/17.7        | 0       | 2 (1)                           | 0.9 (5.6)/4.4/9.3/-     | 100/2340        | 6.6       | 0.1 (0.2)/0.1/0.1/-   | -/0.6/0.4/-           | 0          | 16/7      | 268/5     
weak · starlink-replay x0.33 video loss · ffmpeg-udp    | 178/230       | 19.9/9.2         | 367     | 2 (0)                           | 1.9 (2.2)/4.9/5.8/-     | 95/2315         | 6.6       | 0.1 (0.2)/0.1/0.1/-   | -/1.2/1.1/-           | 0          | 25/7      | 278/5     
weak · starlink-replay x0.33 video loss · gstreamer-udp | 183/250       | 18.9/11.8        | 508     | 2 (0)                           | 1.6 (4.3)/3.3/5.2/-     | 95/2345         | 6.6       | 0.1 (0.2)/0.1/0.1/-   | 0.5/0.2/0.1/-         | 0          | 28/6      | 265/5     
weak · starlink-fit x0.33 video loss · pyav-udp         | 185/336       | 80.0/15.8        | 0       | 1 (0)                           | 0.9 (15.4)/-/5.4/-      | 106/976         | 6.5       | 0.2 (0.8)/-/0.2/-     | 0.5 (0.9)/-/0.2/-     | 0          | 17/8      | 286/5     
weak · starlink-fit x0.33 video loss · ffmpeg-udp       | 187/343       | 28.0/8.1         | 314     | 1 (0)                           | 1.0 (11.6)/-/4.8/-      | 110/970         | 6.4       | 0.2 (0.8)/-/0.1/-     | 0.3 (0.4)/-/0.2/-     | 0          | 22/6      | 288/5     
weak · starlink-fit x0.33 video loss · gstreamer-udp    | 188/355       | 26.2/11.0        | 560     | 1 (0)                           | 1.1 (11.4)/-/4.7/-      | 110/960         | 6.4       | 0.2 (0.8)/-/0.1/-     | 0.5 (2.4)/-/0.2/-     | 0          | 26/6      | 277/5     
weak · starlink-stress x0.33 video loss · pyav-udp      | 175/300       | 77.2/15.9        | 0       | 3 (0)                           | 1.4 (5.7)/6.2/4.1/4.1   | 98/8088         | 14.0      | 0.3 (0.7)/0.1/0.1/0.1 | 0.6 (0.6)/1.2/1.0/1.0 | 0          | 17/9      | 251/5     
weak · starlink-stress x0.33 video loss · ffmpeg-udp    | 180/335       | 34.6/15.8        | 367     | 2 (0)                           | 0.5 (11.6)/1.1/4.9/3.9  | 106/8096        | 14.0      | 0.3 (0.7)/0.1/0.1/0.1 | 0.4/0.9/0.8/0.8       | 0          | 20/7      | 254/5     
weak · starlink-stress x0.33 video loss · gstreamer-udp | 178/245       | 46.5/17.6        | 371     | 3 (0)                           | 3.5 (12.5)/13.0/5.0/3.7 | 106/8087        | 14.0      | 0.3 (0.7)/0.1/0.1/0.1 | 4.3 (6.4)/0.1/0.2/0.2 | 0          | 23/8      | 206/5
```

   `starlink-heavy` (one row per backend and transport; values are not tuned for video at 60 %):

```
cell                                  | delay p50/p95 | frozen/longest s | damaged | reopens (needless) tries/wasted | video rec 1/3/6/14 s | cmd age p50/p95 | cmd gap s | ctl rec 1/3/6/14 s | CONNECTED rec | false LOST | CPU v/c % | kbit/s v/c
--------------------------------------+---------------+------------------+---------+---------------------------------+----------------------+-----------------+-----------+--------------------+---------------+------------+-----------+-----------
weak · starlink-heavy · pyav-tcp      | 260/626       | 94.8/24.3        | 0       | 8 (8)                           | -                    | 373/15103       | 14.1      | -                  | -             | 5          | 10/6      | 203/5     
weak · starlink-heavy · pyav-udp      | 173/188       | 98.7/24.1        | 0       | 1 (1)                           | -                    | 89/219          | 0.8       | -                  | -             | 0          | 12/7      | 266/5     
weak · starlink-heavy · ffmpeg-tcp    | 414/2099      | 75.3/22.7        | 0       | 7 (7)                           | -                    | 501/16701       | 22.4      | -                  | -             | 2          | 13/7      | 190/5     
weak · starlink-heavy · ffmpeg-udp    | 172/254       | 7.7/1.6          | 785     | 0 (0)                           | -                    | 88/218          | 0.8       | -                  | -             | 0          | 24/6      | 296/5     
weak · starlink-heavy · gstreamer-tcp | 542/1626      | 60.7/25.2        | 0       | 6 (6)                           | -                    | 794/14883       | 17.3      | -                  | -             | 4          | 18/7      | 194/5     
weak · starlink-heavy · gstreamer-udp | 191/271       | 11.3/1.4         | 719     | 0 (0)                           | -                    | 96/216          | 0.8       | -                  | -             | 0          | 39/10     | 295/5     
```

   What changed and what it shows (no setting changed yet):
   - TCP is what the review expected: on the Starlink traces the weak camera (300 kbit/s) is at the edge of what TCP
     carries at ~10 % loss (≈ 320 kbit/s by the formula). Frozen 57-110 s of 120 (N3: 30-66 s), delay p95 1.4-8.8 s
     on replay / fit, video recovery after a 1-s outage p50 5.7-20 s (worst 53 s): the camera side queues and the
     queue drains slowly after each loss. typical480 (1.5 Mbit/s) over TCP: frozen 101-110 s, longest 42-61 s. So
     the N3 TCP rows (frozen 30-66 s) were far too good; the TCP numbers to tune against are these.
   - Control over TCP suffers the same way: command age p95 7.4-31.7 s (N3 4.0-16 s), back to CONNECTED up to 31 s,
     false LOST 1-5 a cell. Control over UDP is unchanged (command age p95 0.9-8.1 s, gap = outage length).
   - UDP at a third of the loss: FFmpeg frozen 20-35 s with 314-367 damaged frames; GStreamer frozen 19-46 s
     (it drops buffers flagged corrupt), 371-560 damaged; PyAV still frozen 77-85 s (it holds every frame after a
     loss until a clean key frame: U1 changes this).
   - Heavy: control over UDP keeps driving: the longest gap between commands at the robot 0.8 s (the robot's
     failsafe times on the replica's parameters: FS_TIMEOUT 1.5 s, RC_OVERRIDE_TIME 3 s; never exceeded), no false
     LOST, one connection, command age p95 0.2 s. Over TCP control breaks: gaps 14-22 s, 2-5 false LOST, 3-4
     connections. Video: UDP shows damage (FFmpeg 785, GStreamer 719 frames) or freezes (PyAV 99 s); TCP frozen
     61-95 s, all its reopens needless. No storm of reconnects (0-8 video reopens in 120 s); the bench program stayed
     responsive (CPU of the video process ≤ 39 %).
   - Bench time for N4: about 2.3 h (of 1 h): 35 min of cells measured R1 code by mistake, and the UDP ×0.33 and
     heavy rows (40 min) went through an orphan proxy (see U1); both were repeated. The first version of this
     section (b69565b) had those wrong UDP ×0.33 and heavy rows.

## R1. Video: fast and light reconnect

`video_reconnect.py` (Qt-free) + `CaptureWorker._race_rtsp`. Commits 3db8438 (race), de27e93 (probing).
- Usual pauses are not outages: the threshold stays `rtsp_stall_timeout_ms` 2 s (N1: silences p95 0.70 s, max 1.66 s
  on 2026-12-15; nothing between 1.7 and 3.6 s on 2026-12-20). Below it nothing happens (test: 20 pauses, 0 opens).
- Make before break: after the threshold the old session stays and is watched; a new frame on it ends the race and
  nothing visible changes (no tracker reset). A new session wins with its first clean frame; every other one is closed
  in the background, so its frames never reach the screen or the detector.
- The old session is given up separately: PyAV and GStreamer-UDP end a silent session only after
  `rtsp_old_session_keep_s` [NEW, 20 s, ПРИПУЩЕННЯ: longer than the longest outage seen, 15.4 s]; OpenCV keeps its read
  timeout (2 s): a longer one would block its reader thread past the reader's stop (5 s) and a release under a
  running read is not safe in OpenCV.
- Light: no full open goes into an outage. A tiny RTSP OPTIONS probe (~150 B, no credentials) every 0.5 s; a full
  open starts when a probe got any answer (a refusal counts: the host is there), or after a whole open timeout
  without one (a server that ignores OPTIONS still gets an open and its error text). At most 2 opens, 1.2 s apart;
  failed ones back off as before (`rtsp_reconnect_backoff_max_s`); each keeps the whole `rtsp_open_timeout_s`.
- A 453/503/reset answer to a second session: one session at a time for this camera until restart (old closed first).
- Extra cameras start their reconnect after the main one (at most 10 s later). Paused extra cameras are
  disconnected (S10), so they make no attempts.
- OpenCV: `OPENCV_FFMPEG_CAPTURE_OPTIONS` is shared by parallel opens with the same options; an open with other
  options waits until those end.
- TEARDOWN: every close goes through the backend's release (FFmpeg/PyAV `close`, GStreamer state NULL), which sends
  TEARDOWN when the link carries it; a dead session closes when its read times out.
- The opening itself (130 ms RTT, weak camera, 5 opens each; `probesize` / `analyzeduration`):

  | PyAV probing | open p50 | first frame p50 |
  |---|---|---|
  | 500 kB / 1 s (before) | 1.92 s | 2.35 s |
  | 500 kB / 0 (FFmpeg's 5 s) | 3.59 s | 4.34 s |
  | 32 kB / 0 | 1.59 s | 2.33 s |
  | **4 kB / 0.5 s (now)** | 0.85 s | 1.35 s |
  | 32 B / 0.5 s | 0.76 s | 1.34 s |

  The rest of an open is 5 round trips (TCP connect, OPTIONS, DESCRIBE, SETUP, PLAY = 0.65 s at 130 ms; FFmpeg cannot
  skip OPTIONS) and the wait for a key frame (GOP). OpenCV keeps 1 MB / 1 s (not measured; an unknown frame size may
  fail its open), GStreamer does not probe.

Tests (failed on the old code: 9 of 16): `tests/test_s12_video_reconnect.py`: 20 short pauses -> 0 opens; the old
session revives -> nothing changes; a new one wins -> the old one closed after; staggered, never more than 2; no open
while the probe gets no answer (an outage in the middle of the attempts); a camera that allows one session; a camera
that answers after 3.5 s of a 5-s timeout (the 7-s case scaled); stop during a reconnect < 1.5 s; 50 cycles leak no
thread and no session; PyAV keeps the session; parallel OpenCV options; the probe. Changed expectations:
`test_reconnect` gaps 1.2 s (the stagger), PyAV / GStreamer get the keep time.

Bench, `starlink-recovery` (520 s, 5 outages each of 1 / 3 / 6 / 14 s, 20 s apart), weak camera (GOP 1 s), video
recovery p50 (worst) s per outage length, before = 40426fa, after = de27e93, same trace and seed:

| mode | version | 1 s | 3 s | 6 s | 14 s | frozen s / 520 | reopens | opens tried / wasted | probes | video kbit/s | delay p95 ms |
|---|---|---|---|---|---|---|---|---|---|---|---|
| ffmpeg-tcp | before | 1.8 (4.8) | 4.8 (4.8) | 4.8 (5.8) | 2.8 (3.8) | 201 | 19 | - | - | 231.9 | 202.0 |
| ffmpeg-tcp | after | 1.5 (1.7) | 4.4 (4.5) | 3.4 (3.5) | 2.4 (3.4) | 196 | 20 | 30 / 0 | 148 | 269.5 | 193.0 |
| gstreamer-tcp | before | 3.0 (3.0) | 2.0 (2.2) | 5.0 (5.0) | 3.0 (3.1) | 181 | 19 | - | - | 228.8 | 204.0 |
| gstreamer-tcp | after | 1.9 (2.1) | 2.2 (4.2) | 2.3 (3.0) | 2.3 (5.2) | 169 | 14 | 36 / 12 | 199 | 255.7 | 207.0 |
| pyav-tcp | before | 5.2 (5.3) | 4.2 (4.3) | 4.2 (4.3) | 4.2 (4.3) | 202 | 19 | - | - | 230.8 | 205.0 |
| pyav-tcp | after | 2.9 (2.9) | 1.9 (2.1) | 1.9 (2.0) | 1.9 (2.9) | 164 | 20 | 40 / 0 | 194 | 259.6 | 196.0 |

- PyAV: recovery 1.9-2.9 s p50 (worst 2.9 s) instead of 4.2-5.2 s; frozen 164 s of 520 instead of 202 (of which
  120 s are the outages themselves). FFmpeg: 0.3-1.4 s shorter p50 (its open still probes 1 MB / 1 s). GStreamer:
  shorter after 1 and 6 s, the worst after 3 and 14 s longer (4.2 / 5.2 s vs 2.2 / 3.1 s); 12 of 36 opens were
  wasted: its old session came back after the race had started (rtspsrc keeps reading over TCP).
- **Target not reached**: ≤ 1.5 s p95 after 3-14 s outages. A new session needs the probe's wait (≤ 0.5 s) + 5
  round trips (0.65 s at 130 ms) + the next key frame (≤ 1 s at GOP 1 s): ≈ 1.4 s median, ≈ 2.1 s worst. Below
  that only the old session can be faster, and a TCP session after a long cut waits for the sender's retransmission
  timer, which neither the program nor the bench can shorten (the camera's TCP).
- Cost: video kbit/s over the 520 s +12-17 % (231 -> 256-270: new sessions start with a key frame and the
  handshake); 148-199 probes, ~150 B each way (≈ 60 kB). Needless reopens (no outage near): 0-1.
- 2026-12-24 00:00-01:43, about 1.3 h of cells for R1 (the open check included); the first «after» run went through
  an orphan proxy (see U1) and was repeated.

## U1. TCP and UDP each do their own job

Commits 87a6691 (show damage, the experiment), cac3753 (the experiment removed, bench port guard).
- TCP, all backends: as before plus R1 (only clean frames; PyAV holds after a loss until a clean key frame).
- UDP, FFmpeg and GStreamer: unchanged, the stream as it is (no new filter).
- UDP, PyAV: the picture keeps moving; a damaged frame is shown and marked (`frame_damaged()`), the corner says
  «втрата пакетів» (no «чекаю ключовий кадр»), no darkening; the age of a frozen picture stays as before. The
  detector skips the marked frames (one check in the worker). OpenCV and GStreamer give no such flag: their
  corrupt-frame filter works as before.
- The experiment «hide frames ruined as a whole» (PyAV UDP only; facts used: a key frame that lost more RTP packets
  than arrived, or a key frame overdue by GOP + 2 frames with at least half a key frame's packets lost; never the
  picture) failed its acceptance on the bench: drive scene (fast turn, plain wall, light change), weak camera, model
  loss, every hidden frame compared with the frame the camera drew (share of 16 × 9 blocks off):

  | trace | hidden | good | light (≤ 25 % of blocks) | heavy | unknown (no index) |
  |---|---|---|---|---|---|
  | replay | 135 | 1 | 33 | 75 | 26 |
  | fit | 157 | 3 | 59 | 85 | 10 |
  | stress | 47 | 9 | 8 | 30 | 0 |

  Good frames were hidden in every cell, so after this one attempt the code and its setting were removed, as the task
  says; PyAV UDP shows the stream as it is.
- PyAV UDP, frozen s of 120 / damaged frames shown (drive scene; before = N3 at the model's loss and the N4 rerun at
  a third of it, pan scene):

  | trace | before, model loss | after, model loss | before, x0.33 | after, x0.33 |
  |---|---|---|---|---|
  | replay | 105.3 / 0 | 15.2 / 641 of 972 | 85.0 / 0 | 14.3 / 361 |
  | fit | 95.0 / 0 | 28.8 / 510 of 821 | 80.0 / 0 | 31.4 / 343 |
  | stress | 97.3 / 0 | 32.3 / 442 of 891 | 77.2 / 0 | 29.9 / 271 |

  The scene differs (drive vs pan); the frozen time is mostly the outages and the waits after them.
- Found on the way: an orphan `rtsp_impair_proxy` (left at 23:45 by a bench run that crashed on a console encoding)
  kept port 8664, and every cell run on that port afterwards went through its link instead of its own: the N4 UDP
  ×0.33 and heavy rows, the first R1 «after» run and the first U1 ×0.33 run. All were repeated; `link_bench` now
  refuses a taken port and marks a cell whose proxy saw no session.

## Second half: bench plan (4 h of cell time, counted as the sum of all cells)

| part | cells | cell time |
|---|---|---|
| open points | starlink-recovery 520 s: pyav-udp, ffmpeg-udp, gstreamer-udp (fe90910); gstreamer-tcp with a longer first wait (one try) | 35 min |
| R2 | control only (`--no-control` off, video off): recovery 520 s, TCP before / after; UDP after | 26 min |
| T1 | see the T1 section (written before it starts) | 100 min |
| T2 | control_rate_hz 25 / 40 on heavy and replay, UDP, one light stream | 8 min |
| F | b9acb29 vs result, 6 modes x replay 120 s + recovery 520 s | 64 min (split over 2 queues) |

Every cell runs from a worktree of a fixed commit; before a queue: no bench process left, ports free (link_bench
checks the proxy port).

## Open points of R1 (second half)

`starlink-recovery` 520 s, weak camera (GOP 1 s), 5 outages per length (6 s: 6, one comes from the trace's loop),
video recovery p50 (worst) s; UDP cells from fe90910, the GStreamer-TCP try from 25f3226. 2026-12-24 05:49-06:07,
4 cells, 35 min of cell time (and 5 min of two cells started by mistake with 120 s, thrown away).

| mode | 1 s | 3 s | 6 s | 14 s | frozen s / 520 | reopens | opens tried / wasted | damaged shown | delay p50/p95 ms |
|---|---|---|---|---|---|---|---|---|---|
| pyav-udp | 1.0 (2.0) | 1.0 (2.0) | 1.1 (8.1) | 1.0 (1.1) | 124 | 0 | 5 / 5 | 204 | 179 / 199 |
| ffmpeg-udp | 1.1 (2.1) | 1.1 (2.1) | 3.1 (5.1) | 3.1 (3.1) | 153 | 10 | 20 / 0 | 134 | 177 / 198 |
| gstreamer-udp | 1.0 (1.0) | 1.0 (1.0) | 1.0 (8.1) | 1.0 (1.0) | 126 | 1 | 7 / 5 | 199 | 179 / 195 |
| gstreamer-tcp, R1 (de27e93) | 1.9 (2.1) | 2.2 (4.2) | 2.3 (3.0) | 2.3 (5.2) | 169 | 14 | 36 / 12 | 0 | - / 207 |
| gstreamer-tcp, wait 2 s (25f3226) | 1.7 (1.8) | 1.9 (2.1) | 2.0 (6.1) | 2.0 (2.1) | 159 | 12 | 25 / 5 | 0 | 180 / 583 |

- UDP: PyAV and GStreamer keep the old session; the picture comes back by itself with the next key frame (1.0 s
  = the GOP); 120 s of the 124-126 s frozen are the outages themselves. The opens tried were all wasted (the old
  session came back first), as they should be.
- FFmpeg (OpenCV) on UDP: its 2 s read timeout ends the session in every outage longer than 2 s; the reopen costs
  +2 s per outage (3.1 s instead of 1.0 s after 6 and 14 s) and 28 s more frozen in 520 s. Its timeout stays: a
  longer read would block its reader past the reader's stop (R1).
- GStreamer over TCP: the 2-s wait before the first new open helps: p50 shorter for every length, the worst after
  3 and 14 s 2.1 s (was 4.2 / 5.2 s), 10 s less frozen, wasted opens 5 of 25 (was 12 of 36). One worse number:
  the worst after 6 s 6.1 s (one outage), and delay p95 583 ms (was 207): the old session coming back more often
  brings its TCP backlog, which GStreamer shows late (T1). Kept.
- Control in these cells: UDP recovery 0.11-0.14 s p50 after every length.

### T1 plan (written before the cells; 100 min of cell time)

Weak camera, 120 s cells, `starlink-stress` with the video loss at a third (records: video lost less than MAVLink).
| group | cells | min |
|---|---|---|
| UDP wait: PyAV / FFmpeg `rtsp_udp_max_delay_ms` 50 / 100 / 200, GStreamer `gst_latency_ms` 0 / 50 / 100 | 9 | 18 |
| TCP latency guard: PyAV (400, 5 s) (500, 5 s) (800, 5 s) (500, 2 s); FFmpeg 400 / 500 / 800 | 7 | 14 |
| confirmation: the best two of each TCP group on seeds 2 and 3 (seed 1 is the screen) | 8 | 16 |
| camera advice, PyAV, `starlink-replay`: UDP and TCP x 150 kbit/s + key 1 s, 300 + 1 s, 300 + 0.5 s | 6 | 12 |
| final table: 3 backends x TCP / UDP with the chosen values on the replay and the fit (x0.33) | 12 | 24 |
The UDP wait shows only its cost (the model keeps the packet order): no confirmation round for it; its value is
chosen by reasoning. GStreamer has no latency guard that sees a backlog (see below): no TCP group for it.
T1 plan change (06:46, before the cells): the screen had no 600-ms reference at this loss; the confirmation runs 600
(today) on seeds 1 and 2 and the best two of each TCP group on seed 2 (12 cells, 24 min); the T1 final table is
the F table on the replay (the fit is left out for time).

### T2 plan (before the cells): `control_rate_hz` 25 vs 40, UDP control, one light video stream (weak camera,
pyav-udp), on `starlink-heavy` and `starlink-replay`: 4 cells, 8 min.

## R2 (second half): TCP control

Code: 50450c2 (a new connection next to a silent one; control through exactly one socket; the stale reset still
closes the old socket after 5 s, so no old command is sent late), robot settings `tcp_side_connect_s` 2 s (NEW,
[ПРИПУЩЕННЯ], 0 = off).

Packets in the first 5 s after a return (same board): before 59 PARAM_REQUEST_READ + 1 AUTOPILOT_VERSION request at
once; after 1 (the board uid request; the key parameters are read again 5 s later, `REREAD_AFTER_S`). Test:
`test_s12_same_robot.SameRobotReadsParametersLaterTests`.

`starlink-recovery` 520 s, pyav-tcp video + TCP control, seed 1; control recovery p50 (worst) s, link back -> the
first stick command applied:

| run | 1 s | 3 s | 6 s | 14 s | longest gap s | false LOST | connects |
|---|---|---|---|---|---|---|---|
| before (de27e93, R1) | 1.38 (1.42) | 1.76 (1.82) | 0.92 (0.98) | 7.48 (7.49) | 21.4 | 0 | 21 |
| after (50450c2), bench relay takes one client | 1.38 (1.42) | 1.78 (1.81) | 0.67 (2.15) | 7.07 (7.35) | 21.3 | 0 | 11 |
| after, relay where the newest connection wins (c2a416f) | 1.38 (1.39) | 0.39 (2.17) | 2.38 (2.41) | 0.40 (0.74) | 14.7 | 15 | 20 |

- With the one-client relay a new connection waits in the relay's backlog, so the gain is small (14 s: -0.4 s,
  half the connects). The newest-wins relay row is NOT validated: its LOST and CONNECTED times are shifted against
  the model's outage windows by about 1.5 s (LOST 13 s before CONNECTED after a 14-s outage), so its 15 «false
  LOST» and its recovery numbers measure the bench, not the code. Not rerun (R2's half hour is used).
- `starlink-heavy` 120 s (pyav-tcp): longest gap 26.2 s, 5 false LOST (N4: 14.1 s, 5); replay: gap 9.0 s,
  control recovery 0.46 / 0.87 / 2.5 s. One seed each: no gain shown on these.
- UDP control in the same cells: recovery 0.11-0.14 s p50 after every outage length, no stale commands (the
  robot rejects older ones), no reconnects. **UDP is the better choice for control over this link**: TCP waits for
  its retransmissions and a new connection; UDP's next packet after the outage is the newest stick position.

## T1 (second half) results

### UDP wait (`starlink-stress` x0.33 video loss, weak camera, seed 1, 120 s; 06:22-06:38, 9 cells)

| mode | value | delay p50/p95 ms | frozen s / longest | damaged of shown | reopens |
|---|---|---|---|---|---|
| pyav-udp | max_delay 50 | 177 / 306 | 27.9 / 14.2 | 313 of 1032 | 0 |
| pyav-udp | max_delay 100 (today) | 176 / 316 | 29.6 / 14.2 | 276 of 970 | 0 |
| pyav-udp | max_delay 200 | 169 / 326 | 30.2 / 14.2 | 288 of 886 | 0 |
| ffmpeg-udp | max_delay 50 | 176 / 321 | 32.8 / 15.9 | 289 of 961 | 2 |
| ffmpeg-udp | max_delay 100 | 176 / 313 | 33.3 / 15.1 | 342 of 1000 | 2 |
| ffmpeg-udp | max_delay 200 (today) | 168 / 301 | 36.9 / 14.4 | 291 of 958 | 2 |
| gstreamer-udp | latency 0 (today) | 175 / 307 | 28.3 / 14.1 | 436 of 1006 | 0 |
| gstreamer-udp | latency 50 | 177 / 320 | 28.7 / 14.1 | 401 of 1002 | 0 |
| gstreamer-udp | latency 100 | 174 / 304 | 30.0 / 14.2 | 356 of 971 | 0 |

The model keeps the packet order, so a longer wait shows only its cost: about +1-4 s frozen per 120 s from 50 to
200 ms; the differences are one seed each. Chosen by reasoning [ПРИПУЩЕННЯ]: PyAV keeps 100 ms (a reordered packet
on a real path still gets a 100-ms window; 50 ms is the floor the prompt allows, not a measured gain); FFmpeg
(OpenCV) uses the same RTSP demuxer as PyAV, so it gets PyAV's values: max_delay 100 ms (was 200), reorder queue
64 (was 0 = a late packet is dropped at once), its own UDP buffer follows `rtsp_udp_buffer_kb` 4096 KB (was a fixed
2048 KB). GStreamer keeps latency 0 (the jitterbuffer waits only when a packet is missing; more latency = more delay
on every lost packet, and it has retransmission requests).

### Camera advice (`starlink-replay`, video loss x0.33, PyAV, seed 1, 120 s; 06:45-06:59, 6 cells)

| camera | transport | frozen s / longest | damaged of shown | delay p50/p95 ms | reopens | kbit/s |
|---|---|---|---|---|---|---|
| 150 kbit/s, key 1 s | UDP | 13.6 / 6.7 | 185 of 1131 | 174 / 227 | 0 | 147 |
| 300 kbit/s, key 1 s | UDP | 12.8 / 6.7 | 369 of 1148 | 177 / 243 | 0 | 295 |
| 300 kbit/s, key 0.5 s | UDP | 12.3 / 6.8 | 201 of 1159 | 177 / 231 | 0 | 293 |
| 150 kbit/s, key 1 s | TCP | 26.7 / 8.8 | 0 of 1034 | 175 / 307 | 2 | 146 |
| 300 kbit/s, key 1 s | TCP | 46.7 / 9.1 | 0 of 703 | 193 / 511 | 4 | 273 |
| 300 kbit/s, key 0.5 s | TCP | 56.4 / 8.7 | 0 of 634 | 181 / 425 | 6 | 263 |

For driving: **150 kbit/s, a key frame every 1 s** (640x360, 12 fps). Over TCP it freezes 20 s less in 2 min
than 300 kbit/s; over UDP the frozen time is the same (it is the outages) and half the damaged frames reach the
screen. A key frame every 0.5 s helps UDP (201 damaged instead of 369) and hurts TCP (+10 s frozen): only for UDP.
One seed each. docs/weak_link_setup.md section 1 says so now (it advised 250-500 kbit/s, start at 300).

### F plan (07:05, before the cells): b9acb29 against the result, same seed 1, weak camera, 6 modes, on
`starlink-replay` (video loss x0.33, 120 s) and `starlink-recovery` (310 s: its first 12 outages, 1 and 6 s twice,
3 s three times, 14 s four times; 520 s does not fit the budget): 24 cells, about 86 min of cell time. b9acb29 runs with today's bench
tools laid over it (tools/, video_pairs.py for video_link_check); the app, the captures and robot/ are b9acb29's.

T2 addition (07:17, before the cells): 40 Hz beat the noise on `starlink-heavy`; the other links at 40 Hz, pyav-udp,
weak camera, seed 1: lte-bad, relay-tcp-like, none (3 cells, 7 min; 25 Hz: the N3 rows of the same cells).

### TCP latency guard (`starlink-stress` x0.33, weak camera, 120 s; seed 1 06:22-06:54, seed 2 06:54-07:14; 19 cells)

frozen s / longest s, delay p95 ms:

| mode | guard / catch-up | seed 1 | seed 2 | mean frozen |
|---|---|---|---|---|
| pyav-tcp | 400 / 5 s | 73.3 / 28.4, 5342 | - | - |
| pyav-tcp | 500 / 5 s | 70.6 / 26.9, 339 | 65.3 / 31.0, 409 | 67.9 |
| pyav-tcp | 500 / 2 s | 69.5 / 27.1, 432 | - | - |
| pyav-tcp | **600 / 5 s (today)** | 64.5 / 26.1, 472 | 69.9 / 30.0, 487 | 67.2 |
| pyav-tcp | 800 / 5 s | 66.7 / 27.0, 571 | 56.8 / 21.1, 500 | 61.7 |
| ffmpeg-tcp | 400 | 67.8 / 29.2, 541 | - | - |
| ffmpeg-tcp | 500 | 59.2 / 15.5, 1475 | 59.4 / 15.1, 889 | 59.3 |
| ffmpeg-tcp | **600 (today)** | 65.8 / 27.3, 1243 | 55.0 / 25.8, 683 | 60.4 |
| ffmpeg-tcp | 800 | 52.9 / 14.9, 816 | 58.4 / 16.5, 1052 | 55.6 |
| gstreamer-tcp | 400 | 59.3 / 15.8, 677 | 55.3 / 16.2, 559 | 57.3 |
| gstreamer-tcp | 500 | 55.9 / 19.4, 557 | - | - |
| gstreamer-tcp | **600 (f6860b9)** | 52.6 / 23.5, 663 | 55.4 / 15.7, 794 | 54.0 |
| gstreamer-tcp | 800 | 50.3 / 15.6, 810 | 51.8 / 16.1, 1177 | 51.0 |

No value wins beyond the spread of one value between seeds (5-10 s): the best mean (800 ms) is 3-6 s less frozen
and costs delay p95 (pyav +30-100 ms, GStreamer +150-380 ms). Catch-up 2 s against 5 s: no gain (69.5 / 70.6 s,
one more reopen). **All TCP pairs keep 600 ms and 5 s.** GStreamer over TCP: its guard sees the backlog through the
RTP times since f6860b9 (loopback: after a 20-s outage the estimate was 18.9-19.5 s against a true 19.1-19.6 s;
in steady state it reads 23-48 ms against a true 178-203 ms, so it never fires falsely).

## T2 (second half): control rate

`control_rate_hz` 25 vs 40, UDP control, one light video stream (weak camera, pyav-udp), seed 1, 120 s; 06:59-07:22,
7 cells (25 Hz on lte-bad / relay-tcp-like / none: the N3 rows). Command age at the robot p50 / p95 ms, longest gap
between commands s, control up kbit/s:

| link | 25 Hz | 40 Hz |
|---|---|---|
| starlink-heavy | 94 / 205, 0.68, 5.0 | 84 / 155, 0.40, 7.8 |
| starlink-replay | 95 / 2345, 6.61, 5.0 | 86 / 2325, 6.61, 7.8 |
| relay-tcp-like | 96 / 1326, 1.54, 5.0 | 86 / 1321, 1.52, 7.8 |
| lte-bad | 145 / 665, 3.08, 5.0 | 142 / 638, 2.97, 7.8 |
| none | 21 / 41, 0.04, 5.0 | 15 / 25, 0.03, 7.8 |

Noise of one cell (N3, 3 runs of the same cell): p50 98.9-101 ms. 40 Hz is ~10 ms better at p50 on the Starlink
links, no link is worse; video unchanged (frozen 7.8-13.0 s against 8.0-12.3 s). **Default 40 Hz** (8332659).
F plan change (07:52): the bench time of the second half (sum of cells from their logs) was 176 min before F;
F's 4 replay/recovery groups would have taken 94 min, 30 min over the 4 h. The «after» recovery group (34 min) was
cancelled before it started: F has b9acb29 against the result on the replay for all 6 modes, and b9acb29 alone on
the recovery trace (the result's recovery: the R1 open-point rows, 520 s, and the regression test).

## F: b9acb29 against the result (07:07-07:54, 18 cells: 13 + 32 + 13 min)

Weak camera, seed 1. b9acb29 runs with today's bench tools over it; the result is 896e67f with control at 40 Hz (the
UDP default; TCP was changed to 25 Hz after this table, see below).

== starlink-replay x0.33
| mode | run | delay p50/p95 ms | frozen / longest s | damaged of shown | reopens | video rec 1/3/6/14 s | cmd age p50/p95 ms | ctl rec 1/3/6/14 s | false LOST |
|---|---|---|---|---|---|---|---|---|---|
| pyav-tcp | b9acb29 | 184/510 | 73.7/20.1 | 0 of 457 | 5 | 5.3/5.4/13.3/- | 1631/11880 | 0.3/0.7/2.1/- | 0 |
| pyav-tcp | result | 187/512 | 61.7/10.1 | 0 of 580 | 5 | 2.7/2.5/2.5/- | 3561/9271 | 0.6/2.0/2.2/- | 2 |
| pyav-udp | b9acb29 | 175/216 | 80.2/19.6 | 0 of 475 | 2 | 0.8/3.2/10.2/- | 94/2344 | 0.1/0.1/0.1/- | 0 |
| pyav-udp | result | 178/252 | 12.7/6.7 | 399 of 1163 | 0 | 0.9/0.6/0.5/- | 86/2312 | 0.1/0.1/0.1/- | 0 |
| ffmpeg-tcp | b9acb29 | 202/699 | 43.9/10.2 | 0 of 655 | 6 | 1.1/3.8/5.7/- | 1393/5953 | 0.8/0.9/2.5/- | 0 |
| ffmpeg-tcp | result | 205/672 | 40.4/6.9 | 1 of 752 | 6 | 0.5/2.6/2.5/- | 5138/13538 | 1.7/5.6/2.2/- | 0 |
| ffmpeg-udp | b9acb29 | 177/227 | 21.5/15.9 | 396 of 1176 | 1 | 0.9/0.4/9.3/- | 98/2328 | 0.1/0.1/0.1/- | 0 |
| ffmpeg-udp | result | 177/277 | 18.0/7.0 | 307 of 1095 | 2 | 1.1/3.6/2.5/- | 87/2299 | 0.1/0.1/0.1/- | 0 |
| gstreamer-tcp | b9acb29 | 246/1319 | 30.4/11.8 | 0 of 765 | 4 | 1.1/2.8/5.3/- | 2347/5637 | 0.8/0.9/2.5/- | 0 |
| gstreamer-tcp | result | 204/890 | 37.0/8.0 | 0 of 755 | 8 | 0.9/2.8/1.5/- | 4674/12469 | 0.6/4.7/2.6/- | 0 |
| gstreamer-udp | b9acb29 | 179/245 | 18.8/11.9 | 529 of 1141 | 2 | 1.8/3.5/5.4/- | 94/2344 | 0.1/0.1/0.1/- | 0 |
| gstreamer-udp | result | 189/256 | 11.5/6.7 | 559 of 1228 | 0 | 0.9/0.3/0.2/- | 87/2312 | 0.1/0.1/0.1/- | 0 |
== starlink-recovery 310 s
| mode | run | delay p50/p95 ms | frozen / longest s | damaged of shown | reopens | video rec 1/3/6/14 s | cmd age p50/p95 ms | ctl rec 1/3/6/14 s | false LOST |
|---|---|---|---|---|---|---|---|---|---|
| pyav-tcp | b9acb29 | 182/204 | 125.3/17.9 | 0 of 2224 | 11 | 4.9/4.9/4.0/3.9 | 108/21058 | 1.4/1.8/0.8/10.9 | 0 |
| pyav-udp | b9acb29 | 186/205 | 109.5/17.1 | 0 of 2420 | 8 | 1.1/3.1/4.1/3.1 | 103/10234 | 0.1/0.2/0.1/0.1 | 0 |
| ffmpeg-tcp | b9acb29 | 183/205 | 123.5/17.3 | 0 of 2254 | 11 | 4.2/4.2/4.2/3.7 | 110/21040 | 1.4/1.8/0.9/10.9 | 0 |
| ffmpeg-udp | b9acb29 | 178/201 | 105.7/16.8 | 39 of 2463 | 7 | 0.8/0.8/4.8/2.8 | 104/10235 | 0.1/0.1/0.1/0.1 | 0 |
| gstreamer-tcp | b9acb29 | 182/203 | 112.9/17.7 | 0 of 2384 | 11 | 2.6/1.7/4.6/3.6 | 110/21090 | 1.4/1.8/0.9/11.0 | 0 |
| gstreamer-udp | b9acb29 | 182/203 | 106.3/17.4 | 28 of 2463 | 9 | 0.5/1.5/4.5/3.5 | 101/10241 | 0.1/0.1/0.1/0.1 | 0 |

- Video, the result against b9acb29 on the replay: UDP frozen 80.2 -> 12.7 s (PyAV: damage shown instead of a freeze,
  U1), 21.5 -> 18.0 (FFmpeg), 18.8 -> 11.5 (GStreamer); longest freeze 11.9-19.6 -> 6.7-7.0 s; recovery after a 6-s
  outage 5.4-10.2 -> 0.5-2.5 s. TCP: PyAV frozen 73.7 -> 61.7 s, longest 20.1 -> 10.1 s, recovery after 6 s 13.3 ->
  2.5 s; FFmpeg 43.9 -> 40.4 s; GStreamer 30.4 -> 37.0 s (worse, 8 reopens instead of 4) with delay p95 1319 -> 890 ms.
- Control over TCP got worse at 40 Hz: command age p50 1.4-2.3 -> 3.6-5.1 s, recovery after 3 s 0.9 -> 2.0-5.6 s,
  2 false LOST on pyav-tcp. At 25 Hz the same cells gave 0.9-2.9 s (R2 at 50450c2, N4, b9acb29 here), so TCP keeps
  25 Hz: the default rate follows the transport (UDP 40, TCP 25; tools/teleop.rate_for). Not measured again (no bench
  time left). UDP control: command age p50 94-98 -> 86-87 ms, recovery 0.1 s both.
- The recovery trace at the result was not run (budget). Closest result-side numbers: the R1 open points (520 s,
  UDP: 1.0 s after every length for PyAV and GStreamer, FFmpeg 3.1 s after 6 and 14 s; GStreamer TCP 1.7-2.0 s) and
  the PyAV-TCP regression test (fresh picture < 4 s after a 3-s cut; 1.9-2.1 s on the bench). b9acb29 on the same
  trace: TCP 3.7-4.9 s, UDP 0.5-4.8 s.

## Code review and full suites (second half)

`code-review` on master...HEAD (07:00, high): 8 findings, all fixed with a failing test first:
reader leak in the race, a damaged frame winning the race (UDP), «one session» after a TCP reset, an unbounded
FFmpeg options wait, P1 values lost on a parameter-file load, a pair key leaking through the common key (7859f0d);
the re-ARM offer holding ARM, the battery never read from a cache (07279b0).

Full suite 1 (07:54-08:41, 2325 tests, 46 min): 13 failures. Two were my FRAMEGUARD_RUNS_DIR in that run (pass
without it); three robot tests pass alone (load); the rest were real: the MTU hint gone since R1, R2's try numbers,
old video tests on common keys, tests of the 25-Hz default, the --rate form (fixed in 38e6d65, 14027e6). Teleop
files were edited while it ran, so a second full suite runs on 14027e6.

Full suite 2 on 14027e6 (09:05-09:52, 2328 tests, 46 min): 2 failures, both pass alone (rerun once):
`test_link_sources ... test_loss_of_the_vehicle_is_still_measured` (a wait timed out) and
`test_win_timer ... test_25_hz_with_a_python_thread_busy` (15.7/s under the suite's load, 24.5/s alone; pinned at
25 Hz, not the rate change).
