# Robot simulation bench

> У вікні (S10): «Налаштування → Сервіс» запускає `sim_rover`, `fake_robot`, `sim_smoke` і проксі з втратами
> окремими процесами; кнопки «Профіль «sim»» / «Профіль «sitl»» створюють профіль. Див. [ui_guide.md](ui_guide.md), розділ 6.

Every robot-control stage is checked against three robots that speak MAVLink 2:

| Robot | Where it runs | Connection string from Windows |
|-------|---------------|--------------------------------|
| `tools/fake_robot.py` (Generic profile, reference) | Windows, pixi env | `udpout:127.0.0.1:14560` (default `--listen udp:14560`) |
| ArduPilot Rover SITL 4.7.3 stable, skid steer | Windows, Cygwin build from Mission Planner | `tcp:127.0.0.1:5762` |
| PX4 rover SITL | **pending**: needs WSL2 or Docker, not installed (see below) | – |

The contract the client relies on: `docs/robot_contract.md`. The automated check of any of them:
`pixi run sim_smoke <connection>`.

## Як запускати

Інструменти робота працюють лише в середовищі bgslibrary (там стоїть pymavlink), ніколи не звичайним `python`.
Два рівноцінні способи (з кореня репозиторію; додаткові аргументи передаються як є):

```
pixi run robot_deps                       :: один раз, і після pixi install у bgslibrary
pixi run sim_rover                        :: ArduPilot SITL, Ctrl+C зупиняє
pixi run sim_rover_wipe                   :: те саме з чистого аркуша: забути збережені параметри (eeprom.bin)
pixi run sim_smoke tcp:127.0.0.1:5762
bgslibrary\.pixi\envs\default\python.exe -m tools.sim_smoke tcp:127.0.0.1:5762
```

| Задача `pixi run …` | Що робить | Модуль |
|---|---|---|
| `robot_deps` | ставить pymavlink 2.4.50 у середовище bgslibrary (після `pixi install` там) | `pip install pymavlink==2.4.50` |
| `sim_rover` | ArduPilot Rover SITL (`tools\sim\run_ardupilot_rover.bat`) | – |
| `sim_rover_wipe` | те саме з `--wipe`: SITL забуває збережені параметри (`.sim\ardupilot-rover-N\eeprom.bin`), і діють файли `.parm` (після їх зміни, перед вимірами S5 / S6). `pixi run sim_rover --wipe` робить те саме (аргументи додаються) | – |
| `fake_robot` | еталонний робот | `tools.fake_robot` |
| `sim_smoke` | автоматична перевірка робота / симулятора | `tools.sim_smoke` |
| `mav_probe` | консольний перегляд з'єднання (стан, втрати, RTT) | `tools.mav_probe` |
| `lossy_relay` | затримка / втрати між клієнтом і SITL | `tools.sim.lossy_relay` |
| `teleop` | керування з пульта TX12: статус 5 Гц, журнал, Space = СТОП (нейтраль + DISARM, S4.6.3), q = вихід (без роззброєння: робот зупиняє власний таймаут); `--record FILE` (CSV кожні 50 мс), `--observe-after-quit S` | `tools.teleop` |

Якщо pymavlink не імпортується, інструмент друкує один рядок з виправленням (`pixi run robot_deps`) і
виходить з кодом 6.

**Додаткові функції (S8.6).** Реплика robot1 з лампою (RC9 → вихід 9), вільним виходом 10, реле 0 (RELAY1, пін 13)
і перемикачем `RC10_OPTION 28`: `set SITL_CONTRACT=0`, `set SITL_EXTRA_PARM=%CD%\tools\sim\robot1_replica.parm`,
`set SITL_EXTRA_PARM2=%CD%\tools\sim\robot1_aux.parm`, `tools\sim\run_ardupilot_rover.bat --wipe`; на 5760 має
висіти клієнт (Mission Planner або будь-який читач). Обрив: `python -m tools.sim.aux_link_loss_probe [--receiver
present]` (результати 2026-12-16 — docs/robot_aux.md). fake_robot: `--param RELAY1_FUNCTION=1 --param RELAY1_PIN=13`
вмикає реле, `--aux-ack-fail N` — перші N команд DO_SET_SERVO / DO_SET_RELAY без ACK.

## Link core: `robot/` (Qt-free)

`robot.link.MavLink` is one robot connection for the tools now and the UI later: transport chosen
by the type (`auto` searches all ways at once and then keeps the one it found; `udp_client` / `udp_listen` /
`tcp_client` / `tcp_listen` strictly, no fallback), GCS HEARTBEAT 1 Hz to the typed address from the start,
target = the autopilot behind the typed address (S17, never by its sysid; other robots, GCS and companions are
listed and get nothing),
states `DISCONNECTED → CONNECTING → WAITING_HEARTBEAT → CONNECTED ↔ DEGRADED (1.5 s) ↔ LOST (3 s)`,
TCP reconnect with backoff 0.5 → 5 s, loss of the vehicle only, RTT from TIMESYNC (else
COMMAND_ACK), Ukrainian hints. Once the vehicle has been heard the state follows its HEARTBEAT age
only (S2.1): a closed TCP socket is DEGRADED at once and LOST after 3 s while it reconnects
(`reconnecting`, attempt count and next retry in `LinkStatus`), never CONNECTING again; rx/tx rates are
over the last second ending now, RTT is n/a without a sample in the last 10 s or when LOST, and
armed / mode keep their last value with `vehicle_state_age_s` / `vehicle_state_stale`. Defaults: `robot/settings.py`; mode names: `robot/profiles.py`;
console view: `pixi run mav_probe`.

### Telemetry: `robot/telemetry.py` (S2.2)

`Telemetry(link)` reads the target vehicle only (other sources ignored). Every value is a `Field`
(value, unit, updated_at, source message, age, stale); stale = older than 3 × the expected period of
its message (requested rate; at least 1.5 s) or the link not CONNECTED / DEGRADED. MAVLink "unknown"
values (UINT16_MAX, -1, INT16_MAX, NaN) are None.

| Field | Source message | Conversion | Verified |
|---|---|---|---|
| Battery V, A, %, mAh | `BATTERY_STATUS` id 0 (preferred while fresh), else `SYS_STATUS` | V = sum of `voltages` + `voltages_ext` (mV), A = cA / 100; SYS_STATUS: mV, cA, % (no mAh) | ArduPilot SITL 4.7.3: BATTERY_STATUS 1 Hz, voltages[0] = 12600 (the pack), others UINT16_MAX, temperature INT16_MAX; SYS_STATUS 12600 mV |
| Cells, cell min/avg | `BATTERY_STATUS` when every value is 1–5 V (real cells); else `battery_cells`; else ceil(V / 4.25), "estimated" | cell = pack / cells unless per cell | SITL: estimated 3S (12.6 V) |
| Battery level | cell min (per cell) or avg vs `battery_cell_low_v` 3.5 / `battery_cell_crit_v` 3.3; worsened by remaining ≤ 20 / 10 % | None when stale (never "ok" from old data) | unit tests |
| Battery warning (S5.3, `robot/battery.py`) | the same level, changed only after `battery_hold_s` 3 s on fresh data; back up only `battery_hysteresis_v` 0.05 V per cell (and 2 % remaining) above the threshold; a level that flaps low ↔ critical does not restart the hold (the mildest level seen is confirmed); stale data: level unknown, the last warning shown with «(дані застарілі)»; `tools.teleop --battery-hysteresis V --battery-hold S` | teleop journals ПОПЕРЕДЖЕННЯ (low) / КРИТИЧНО (critical) / ІНФО «заряд відновився» with V, V per cell, %; status line «!!! БАТАРЕЯ НИЗЬКА: … !!!»; nothing sent to the robot | test_battery_watch, test_teleop_e2e BatteryTest (fake_robot sag / drain) |
| Roll, pitch, yaw, rates | `ATTITUDE` | rad → deg, yaw 0..360 | SITL: yaw −4.5° = VFR_HUD heading 355 |
| Accel, gyro | `HIGHRES_IMU` > `SCALED_IMU` > `SCALED_IMU2` > `SCALED_IMU3` > `RAW_IMU` (the best fresh one) | HIGHRES: SI, gyro rad/s → deg/s; SCALED: mG × 9.80665 / 1000, mrad/s → deg/s; RAW: profile scale, else unit "raw"; all-zero samples = no sensor | SITL: RAW_IMU and SCALED_IMU2 \|a\| = 1000–1001 mG at rest (9.82 m/s²); SCALED_IMU3 all zeros (no third IMU) |
| Ground speed, heading | `VFR_HUD` | m/s, deg | SITL: 2 Hz, heading 355 at rest |
| Armed, mode | link HEARTBEAT | stale with the link's `vehicle_state_stale` | – |
| System status, time since boot | `HEARTBEAT.system_status`; `SYSTEM_TIME` / `ATTITUDE.time_boot_ms` | MAV_STATE name; boot clock going back > 2 s = reboot | fake_robot `--reboot-at` |

ArduPilot Rover SITL telemetry on SERIAL1 at rest after REQUEST_DATA_STREAM (Hz, measured): ATTITUDE 10,
AHRS2 10, SIMSTATE 10, RAW_IMU 5, SCALED_IMU2 5, SCALED_IMU3 5, SCALED_PRESSURE/2 5, VFR_HUD 2,
BATTERY_STATUS 1, SYS_STATUS 1, SYSTEM_TIME 1, POWER_STATUS 1, GPS_RAW_INT 1, GLOBAL_POSITION_INT 1, and
other 1 Hz messages.

### Stream requests: `robot/streams.py` (S2.3)

On CONNECTED (first time, after LOST → CONNECTED, after an autopilot reboot seen by the telemetry; a
reboot seen while LOST is covered by the reconnect request) it requests SYS_STATUS 1 Hz, BATTERY_STATUS
1 Hz, ATTITUDE 10 Hz, the IMU message 5 Hz (the best of HIGHRES_IMU > SCALED_IMU > SCALED_IMU2 >
SCALED_IMU3 > RAW_IMU that is ACCEPTED) and VFR_HUD 2 Hz with `MAV_CMD_SET_MESSAGE_INTERVAL`; if the first
one is not ACCEPTED, `REQUEST_DATA_STREAM` (EXTENDED_STATUS, EXTRA1, RAW_SENSORS, EXTRA2). 3 s after the
last request the rates (from the intervals between messages) are compared with the requested ones
(±20 %); a missing or far-off message is reported once. Commands run on the streams thread.

ArduPilot Rover SITL 4.7.3, our link on 5762 (measured 2026-12-07): every SET_MESSAGE_INTERVAL ACCEPTED,
the IMU message is HIGHRES_IMU; measured SYS_STATUS 1.00, BATTERY_STATUS 1.00, ATTITUDE 9.96, VFR_HUD
1.99, HIGHRES_IMU 4.96 Hz.

`trim_streams` (default on since S3.0; it was off in S2) also sends SET_MESSAGE_INTERVAL −1 for every other periodic message the
vehicle sends us (with REQUEST_DATA_STREAM: stops RAW_CONTROLLER, RC_CHANNELS, POSITION, EXTRA3), 1.5 s
and again 3 s after the requests. ArduPilot applies it per channel: a second client on 5763 that
requested its own streams (like Mission Planner) kept them.

| | our rx on 5762 | other client on 5763 |
|---|---|---|
| trim off | 1616 B/s, 31 message types | 2912 B/s, 27 types (ATTITUDE 9.9, VFR_HUD 9.9, AHRS2 9.9, SIMSTATE 9.9, others 2–3 Hz) |
| trim on | 1030 B/s (−36 %), 18 types turned off (AHRS, AHRS2, EKF_STATUS_REPORT, GLOBAL_POSITION_INT, GPS_RAW_INT, LOCAL_POSITION_NED, MEMINFO, MISSION_CURRENT, POWER_STATUS, RAW_IMU, RC_CHANNELS, SCALED_IMU2/3, SCALED_PRESSURE/2, SERVO_OUTPUT_RAW, SIMSTATE, VIBRATION), the requested ones at their rates | 3019 B/s, 26 types, the same rates |

### Event journal: `robot/journal.py` (S2.4, levels / marks / debounce S3.0)

One list the operator reads later ("why did it not arm?"): time, level (АВАРІЯ / КРИТИЧНО / ПОМИЛКА /
ПОПЕРЕДЖЕННЯ / ІНФО / НАЛАГОДЖЕННЯ), source, text; a STATUSTEXT entry keeps its MAV_SEVERITY.

- STATUSTEXT of the target system: EMERGENCY / ALERT АВАРІЯ, CRITICAL КРИТИЧНО, ERROR ПОМИЛКА, WARNING
  ПОПЕРЕДЖЕННЯ, NOTICE / INFO ІНФО, DEBUG НАЛАГОДЖЕННЯ; an arming refusal (`PreArm:` / `Arm:`, any
  severity; ArduPilot sends them CRITICAL) is ПОМИЛКА. MAVLink 2 chunks (`id`, `chunk_seq`) joined in order once the NUL-terminated last one
  and all before it are in (else flushed after 2 s marked "[…частину втрачено]"); the text is decoded from
  the raw bytes (pymavlink's `text` replaces every non-ASCII byte), UTF-8 with bad bytes replaced.
- Link: state changes, hints, TCP reconnect attempts (the first 3, then one per 30 s). CONNECTED ↔
  DEGRADED is debounced in the journal only (the link state is unchanged): a DEGRADED or a recovery is
  journaled once it lasted 1 s (with the time it started); for shorter flaps the journal writes
  one line when short flaps start and one summary "Зв'язок нестабільний (підсумок): N перемикань за T с, макс. вік HB X с"
  after 30 s without a flap, only if more flaps came after the first (S7 C1). LOST (no message at all for lost_after_s) and leaving LOST at once.
- Vehicle: armed / disarmed, mode changes; one announced with `expect_mode()` / `expect_armed()` (stage 4)
  is "нашою командою", any other "змінено не нами" (the autopilot, e.g. a failsafe, or another GCS such as
  Mission Planner "Fly To Here").
- Stream request results and missing messages.
- `command(name, result, text)` (stage 4): the result in words since S4.6.1 («ARM прийнято (нашою командою)»,
  «ARM відхилено автопілотом (DENIED): PreArm: …», «DISARM: немає відповіді робота (TIMEOUT)»); DENIED / FAILED
  pairs with the target's STATUSTEXT from 1 s before to 1 s after it (fake_robot and ArduPilot send
  "PreArm: …" just before the COMMAND_ACK).
- `operator(text)` (S4.6.1): the operator's actions with their control, source `operator`, level ІНФО.
- Ring buffer `journal_size` (1000); JSON Lines file `journal_file` (e.g. `logs/robot/{date}_{time}_{robot}.jsonl`;
  S6.10.9: a file per run named after its start and the profile, or sysidN for a raw connection; never appended
  to, `_2` when the name exists; `logs/` is git-ignored).

### mav_probe `--telemetry` / `--journal` (S2.5)

    pixi run mav_probe tcp_client 127.0.0.1 5762 --seconds 60 --telemetry --journal

- `--telemetry` requests the streams (robot/streams.py; read-only: no control, no arming) and adds a
  second line per second: `BAT 11.8 V 4.2 A 76% 3S(est) ok | ROLL 3.1 PITCH -1.0 YAW 128 | ACC 0.1 -0.2 9.8 |
  SPD 1.8 m/s`. A stale value reads `11.8?(5 s)` (last value, its age), a missing one `--`; `3S(est)` = the
  cell count is estimated from the pack voltage; the level is `?` without fresh voltage.
- Journal entries (except link ones, which have their own lines) are printed as they arrive:
  `HH:MM:SS.mmm [ПОПЕРЕДЖЕННЯ] autopilot: PreArm: ...`.
- The summary adds: battery source and cell count (and where it came from), IMU source, |a| at rest
  (mean over the seconds with ground speed < 0.05 m/s), stream method, problems, trimming, mean rx B/s,
  reboots, and per field: source message, requested Hz, measured Hz over the last 3 s, seconds stale.
- `--journal [FILE]` writes JSON Lines (default `logs/robot/{date}_{time}_{robot}.jsonl`); entries made before
  the vehicle is identified wait for its name.

### S2 telemetry on SITL, measured 2026-12-07 (Rover 4.7.3; MP stand-in, not the MP GUI)

| Run | Result |
|---|---|
| GUIDED drive, our 5762 vs the HUD values (ATTITUDE, VFR_HUD) on 5763 | north 3.0 m/s: ours ROLL 0.2 PITCH 0.1 YAW 2 SPD 3.0 / HUD 0.1 0.1 2 3.00; turn: ours YAW 47 SPD 2.6 / HUD 46 2.65; hold: ours YAW 53 SPD 0.0 / HUD 53 0.05 |
| IMU | HIGHRES_IMU accepted; \|a\| at rest 9.82 m/s² (75 s); RAW_IMU zgyro × 0.001 / ATTITUDE.yawspeed = 0.995 (28 samples, up to 22.7°/s): the mrad/s scale holds |
| Battery | BATTERY_STATUS, 12.1–12.6 V, 0–37.5 A, 98→90 %; cells "3S(est)": SITL reports only the pack voltage |
| ARM from the MP stand-in in the first seconds | all 22 refusals in our journal ("Arm: System not initialised", "Arm: Accels inconsistent", "Arm: Gyros inconsistent"), the first 1 ms after CONNECTED; ACK result FAILED (4); STATUSTEXT before or after the ACK, 1–2 ms apart |
| `lossy_relay --profile bad`, 90 s | no field stale (0 of 88 s); measured 0.7–0.87 × requested; journal 29 entries, 26 of them link (12 CONNECTED ↔ DEGRADED flaps) |
| `trim_streams` off/on (S2.3) | our rx 1616 → 1030 B/s; the 5763 client 2912 → 3019 B/s, same message rates |

In S2 ArduPilot's arming refusals (MAV_SEVERITY_CRITICAL) read АВАРІЯ and a mode change by another GCS
"змінено автопілотом"; since S3.0 they are ПОМИЛКА and "змінено не нами", and the 12 bad-link flaps are
collapsed (see the journal section).

S3.0 re-check with `trim_streams` on by default (Rover 4.7.3, 10 s each): our rx 1605 B/s (trim off) →
1068 B/s (default, 18 types off); the 5763 client 2901 → 2994 B/s, 25 → 27 types (LOCAL_POSITION_NED and
one more appeared there once the EKF had GPS), same rates for the common types. LOCAL_POSITION_NED also
started on our channel after the trim pass (1.1 Hz): a stream that begins later than 3 s after the
request is not trimmed.

### mav_probe results, measured 2026-12-07

`pixi run mav_probe ...`, ArduPilot Rover 4.7.3 SITL with Mission Planner's traffic (replayed from its
tlog) on 5760; relay = `tools/sim/lossy_relay.py` on 5763, the probe on UDP 14570.

| Run | Loss (vehicle) | RTT median / max (TIMESYNC) | HB interval max | States | Exit |
|---|---|---|---|---|---|
| tcp_client 5762, 60 s | 0.0 % of 1490 | 1 / 2 ms | 1.02 s | CONNECTED all along; MP 255/190 listed apart | 0 |
| relay `mid`, 60 s | 1.8 % of 1483 | 316 / 398 ms | 2.00 s | 1 × DEGRADED (0.5 s) | 0 |
| relay `bad`, 60 s | 9.5 % of 1481 | 763 / 1018 ms | 2.78 s | 11 × DEGRADED (0.3–1.2 s), no LOST | 0 |
| SITL killed, restarted 16 s later: UDP via relay | 0.0 % | – | – | DEGRADED 1.55 s and LOST 3.00 s after the last HEARTBEAT; CONNECTED 0.66 s after the relay was back | 3 |
| same, tcp_client 5762 (before S2.1) | – | – | 1.04 s | CONNECTING 0.22 s after the kill (hints "розірвано", then "відхилено"); CONNECTED 4.5 s after the restart (backoff up to 5 s), 2 connections | 3 |
| fake_robot udp_client / tcp_client / udp_listen | 0.0 % | 1 / 1–2 ms | – | CONNECTED | 0 |

## ArduPilot Rover SITL (primary)

Version: ArduRover V4.7.3 (git `7881f752`, `AUTOPILOT_VERSION`), the "RoverStable" build that
Mission Planner downloads from `https://firmware.ardupilot.org/Tools/MissionPlanner/sitl/RoverStable/`
into `%USERPROFILE%\Documents\Mission Planner\sitl`:
`ArduRover.elf` (a Windows/Cygwin program despite the name) and `cygwin1.dll`, `cygatomic-1.dll`,
`cyggcc_s-1.dll`, `cyggcc_s-seh-1.dll`, `cyggomp-1.dll`, `cygiconv-2.dll`, `cygintl-8.dll`,
`cygquadmath-0.dll`, `cygssp-0.dll`, `cygstdc++-6.dll`. No WSL needed.

### (a) From the command line: `tools\sim\run_ardupilot_rover.bat`

```
tools\sim\run_ardupilot_rover.bat            :: Ctrl+C stops it
tools\sim\run_ardupilot_rover.bat --wipe     :: forget saved parameters (eeprom.bin) first
```

It runs, in `.sim\ardupilot-rover-<instance>\` (git-ignored; `eeprom.bin` and logs go there):

```
ArduRover.elf -Mrover-skid -s1 --home -35.363261,149.165230,584,353 --instance 0 --serial0 tcp:0
              --defaults rover.parm,rover-skid.parm,tools\sim\ardupilot_rover_contract.parm
```

- `rover.parm`, `rover-skid.parm`: ArduPilot's SITL defaults (`Tools/autotest/default_params`) from
  the same git commit as the binary; the .bat downloads them into the SITL folder when missing.
- `tools\sim\ardupilot_rover_contract.parm` (S5.1): link loss = motors neutral, the rover stays ARMED
  in MANUAL (`RC_OVERRIDE_TIME 0.7`, `RC_FS_TIMEOUT 0.7`, `FS_THR_ENABLE 1`, `FS_ACTION 0`,
  `FS_GCS_ENABLE 0`); battery warnings only (`BATT_LOW_VOLT 10.5`, `BATT_CRT_VOLT 9.9`, both actions 0,
  `ARMING_SKIPCHK 256`). Why and the SITL measurements: docs/robot_params.md. `SITL_EXTRA_PARM` adds one
  more file, e.g. `tools\sim\ardupilot_rover_no_receiver.parm` (`SIM_RC_FAIL 1`, no RC receiver).
- SITL's simulated RC receiver: UDP 5501 (16 × uint16 PWM), sticks centred by default.
- Robot parameter for teleop's reverse (S4.6.4, `reverse_steering` = `camera`): `PILOT_STEER_TYPE` 0 (the
  default) or 2. With 3 the yaw does not flip when backing and the `camera` rule turns the wrong way while
  reversing; type 1 (two paddles) is not supported. Measured table: docs/robot-control-plan.md, S4.6.4.
- Options by environment variable: `SITL_DIR` (binary folder), `SITL_HOME` (lat,lon,alt,heading),
  `SITL_INSTANCE` (0–9; ports move by 10 × instance).
- Mission Planner's own command line (from its program text) is the same apart from the frame:
  `-M<model> -s1 --home ... --instance N --serial0 tcp:0 <defaults> -P SYSID_THISMAV=<id>`.

### (b) By hand from Mission Planner

Mission Planner → **Simulation** → pick **Rover** (firmware "Stable") → Mission Planner downloads the
files above, starts SITL and connects to it on TCP 5760 itself. Mission Planner's default model is
the plain `rover` (Ackermann steering), not `rover-skid`, and it does not load
`ardupilot_rover_contract.parm`; use (a) for tests. (Not checked: whether the Simulation tab's extra
command-line field takes `-Mrover-skid`.)

### Ports: who connects where

SITL serves MAVLink on three TCP ports (instance 0). Checked: two clients at the same time
(5760 and 5762) both get the heartbeat and telemetry; 5762 and 5763 accept reconnects.

| Port | SITL serial | Who | Note |
|------|-------------|-----|------|
| 5760 | SERIAL0 | **Mission Planner** (reference GCS) | **SITL exits when the client on 5760 disconnects** (seen: "Closed connection on SERIAL0", then the process ends). Do not point short-lived tools at 5760. |
| 5762 | SERIAL1 | **Frameguard client, `tools.sim_smoke`** | `tcp:127.0.0.1:5762`; reconnect is fine |
| 5763 | SERIAL2 | spare: a second tool or `tools/sim/lossy_relay.py` | `tcp:127.0.0.1:5763` |

Telemetry rates are per link: what one client requests (SET_MESSAGE_INTERVAL) applies to its port only.
Mission Planner can also forward its link (Ctrl+F → "MAVLink Mirror"); not used and not checked here.

### Two GCS on one autopilot (Mission Planner + our client), measured 2026-12-07

ArduPilot routes MAVLink between its channels. Measured on Rover 4.7.3 SITL, a client on 5762 and
another GCS on 5760/5763 (Mission Planner's own traffic replayed from its tlog, 255/190):

- Forwarded to our channel: the other GCS's broadcasts (no target or target 0/0): `TIMESYNC`
  requests (Mission Planner: ~1 per 10 s), `COMMAND_LONG` to 0/0, `REQUEST_DATA_STREAM` to 0/0,
  `STATUSTEXT`, `SYSTEM_TIME`. Not forwarded: packets targeted at 1/1. The other GCS's `HEARTBEAT`
  was not forwarded to a channel whose client has the same sysid 255 (but 254/190 and a companion
  1/191 were forwarded to it).
- Forwarded packets keep the sender's sequence numbers. Counting their gaps as loss gave the
  "2.1 % downlink loss" on TCP localhost: in a 90 s replay 11–12 forwarded MP packets carried
  90–92 gaps (the MP packets in between, not forwarded): 3.9–4.0 % over all sources, 0 gaps from
  the vehicle 1/1. Loss is now counted for the vehicle only; other sources are listed apart
  (`tools.gcs_link`, sim_smoke "Other sources", mav_probe), BAD_DATA apart by message id.
- COMMAND_ACK goes back on the channel the command came from: two clients both 255/190 each got
  20/20 of their own ACKs and 0 of the other's.
- `MANUAL_CONTROL` is accepted by sysid only: parameter **`MAV_GCS_SYSID`** (255; `SYSID_MYGCS` does
  not exist in 4.7.3, there is also `MAV_GCS_SYSID_HI` = 0). From 255/25 and 255/190 the rover
  drove (2.3 m/s); from 254/190 it did not move (0.01 m/s).
- GCS failsafe (`FS_GCS_ENABLE`, 0 = off by default) watches HEARTBEATs of sysid 255 from any
  channel: while Mission Planner is connected, losing our client does not trigger it. The stop
  when our MANUAL_CONTROL ends is `RC_OVERRIDE_TIME` (0.7 s here), independent of that.

Our client: **sysid 255, compid 25** (`MAV_COMP_ID_USER1`), both configurable (`--gcs-sysid`,
`--gcs-compid`). 255 because ArduPilot takes MANUAL_CONTROL only from `MAV_GCS_SYSID`; a component
other than Mission Planner's 190 so that each GCS can tell the other's forwarded packets from its own.

### Teleop with the real TX12 on ArduPilot Rover SITL 4.7.3 (S4.5, measured 2026-12-08)

`pixi run teleop tcp_client 127.0.0.1 5762 --record ... --journal ... --observe-after-quit 6`, Mission Planner on
5760; the user drove with the TX12 (SC pulled towards the operator = MANUAL, middle = HOLD, away = spare).
Times from the `--record` CSV (samples every 50 ms, speed from VFR_HUD at 10 Hz).

| What | Direct (TCP 5762, 35 min) | `lossy_relay --profile mid` (150±50 ms, 2 %) | `--profile bad` (400±150 ms, 10 %) |
|---|---|---|---|
| ARM | ACCEPTED, "Озброєно (нашою командою)" 0.3–0.8 s later (HEARTBEAT 1 Hz) | ACCEPTED | one FAILED "Arm: Throttle (RC3) is not neutral" (see below), then ACCEPTED |
| Driving: forward / back / turns in place / figure eight | right directions, turns in place, no visible lag | "керувати нормально" | "в принципі керовано", no jumps seen |
| Stick leaves centre -> speed > 0.1 m/s | median 0.25–0.30 s (18 starts, 0.20–0.60) | median 0.60 s (4 starts, max 0.75) | 1.15 s (3 starts) |
| Estop (SD) while driving -> speed 0 | 1.10–1.20 s from 3.7–4.0 m/s (4 runs) | 1.45 s from 2.65 m/s | 2.05 s from 3.62 m/s |
| Estop ON + throttle held / after OFF before a fresh SF edge | did not move | – | – |
| SC to HOLD while driving | stopped, MANUAL again on the switch | – | – |
| TX12 unplugged while driving | neutral at once, silence after 0.55 s, speed 0 after 1.55 s; stays armed, MANUAL | – | – |
| `q` while driving -> speed 0 | 1.70 s; stays armed | 1.80 s | 2.30 s |
| Send rate / p95 interval (10 s windows) | 25.0 Hz, p95 40.5 ms; 97.9 % of windows p95 <= 45 ms; dips to 17.5 Hz / 113 ms only at 61–449 s, while the full test suite (incl. a 10 s all-cores load test) ran on the same PC | 25.0–25.4 Hz, p95 <= 41.7 ms | 25.0–25.2 Hz, p95 <= 40.7 ms |
| Link | CONNECTED all along | 3 short DEGRADED (0.5–0.6 s), no LOST | 23 state changes incl. one LOST (1.6 s, robot kept its state) |
| Unexpected journal entries | none: every mode / arm change "нашою командою", no failsafe | none | the ARM FAILED |

The `bad` ARM failure: the ARM was accepted locally with centred sticks but waited in the command queue behind a
DISARM retrying on the bad link; when it was sent the throttle was already at 0.66. Fixed after S4.5: the ARM is
checked again when it leaves the queue and dropped after 1 s (`robot/teleop.py`, ARM_REQUEST_MAX_AGE_S).
SITL's simulated battery ran from 100 % to 0 % during the run; no battery failsafe is configured there.

### DISARM while driving on ArduPilot Rover SITL 4.7.3 (S4.6.3, measured 2026-12-11)

rover-skid, MANUAL, full throttle to ~3 m/s, then COMPONENT_ARM_DISARM 0 from our client (scratch script on
port 5760; times from its own clock, speed from VFR_HUD, outputs from SERVO_OUTPUT_RAW):

| DISARM | from | ACK | outputs neutral | speed 0 | STATUSTEXT |
|---|---|---|---|---|---|
| param2 21196 (run 1) | 3.13 m/s | 21 ms ACCEPTED | 52 ms | 1.05 s | Throttle disarmed |
| param2 21196 (run 2) | 3.09 m/s | 28 ms ACCEPTED | 59 ms | 1.34 s | Throttle disarmed |
| param2 21196 (run 3) | 3.01 m/s | 24 ms ACCEPTED | 58 ms | 1.29 s | Throttle disarmed |
| param2 0 | 3.05 m/s | 7 ms ACCEPTED | – | – | Throttle disarmed |

A plain DISARM was not refused while moving on this version; teleop sends 21196 on every DISARM anyway
(S4.6.3), for autopilots that do refuse. On fake_robot (`--deny-disarm-moving`), SF up while driving:
neutral at the robot 32 ms after the switch, stopped 0.11 s later (test_teleop_e2e, --max-accel 8).

### Link loss: stop only, ARMED in MANUAL (S5.4, measured 2026-12-11)

`python -m tools.sim.failsafe_probe --robot sitl|fake --scenario S [--y 400] [--loss-s 300]`: a sender
(MANUAL_CONTROL 25 Hz + HEARTBEAT 1 Hz, as teleop) drives at throttle 750 through an in-process lossy_relay;
the robot is watched on a separate link (SITL: SERVO_OUTPUT_RAW / VFR_HUD at 25 Hz, HEARTBEAT, STATUSTEXT on
5763, the Mission Planner stand-in; fake_robot: its state at 50 Hz, `--max-speed 4`). The stick stays forward
through the loss and the resume. Times (s) are from the last MANUAL_CONTROL the relay passed to the robot;
resume times from the first one passed after the link is back.

Scenarios: kill = the sending process killed with taskkill /F, resume = a new process; cut = the relay drops
everything both ways (`LinkImpairment.blackout`; `--outage START:DUR` on lossy_relay / fake_robot for fixed
times); bad-burst = `bad` profile (400±150 ms, 10 %) plus a 2 s cut; unplug = TX12 unplugged: teleop's 0.5 s
of neutral, then silence; mp-off = cut while the observer (Mission Planner) stops its GCS heartbeats too;
turning = cut with steering 400; 5 min = cut for 300 s. Each row is one run.

ArduPilot Rover 4.7.3 SITL, `tools/sim/ardupilot_rover_contract.parm` after `--wipe`. "receiver" = SITL's
simulated RC input at neutral (its default); "no receiver" = `SITL_EXTRA_PARM=tools\sim\ardupilot_rover_no_receiver.parm`
(SIM_RC_FAIL 1). "drop" = outputs first off the driving value; "neutral" = SERVO_OUTPUT_RAW 1500±10 from then on.

| receiver | scenario | speed before m/s | drop | neutral | speed < 0.1 | state during the loss | loss | resume: outputs | resume: speed > 0.1 | STATUSTEXT |
|---|---|---|---|---|---|---|---|---|---|---|
| yes | kill | 2.89 | 0.79 | 1.44 | 1.99 | ARMED MANUAL | 6.36 | 0.07 | 0.21 | – |
| yes | cut | 2.90 | 0.78 | 1.42 | 1.98 | ARMED MANUAL | 6.04 | 0.08 | 0.19 | – |
| yes | bad-burst | 2.91 | 0.78 | 1.44 | 2.00 | ARMED MANUAL | 2.55 | 0.07 | 0.22 | – |
| yes | unplug ¹ | 2.90 | – | 0.74 | 1.30 | ARMED MANUAL | 5.52 | 0.06 | 0.19 | – |
| yes | mp-off | 2.90 | 0.72 | 1.41 | 1.98 | ARMED MANUAL | 6.05 | 0.06 | 0.16 | – |
| yes | cut, turning | 2.69 | 0.75 | 1.38 | 2.02 | ARMED MANUAL | 6.04 | 0.07 | 0.21 | – |
| yes | cut, 5 min | 2.89 | 0.77 | 1.42 | 1.97 | ARMED MANUAL | 300.05 | 0.05 | 0.19 | – |
| no | kill | 2.90 | 0.78 | 1.48 | 2.01 | ARMED MANUAL | 6.36 | 0.11 | 0.23 | 2.27 Radio Failsafe; Cleared on resume |
| no | cut | 2.90 | 0.79 | 1.44 | 2.01 | ARMED MANUAL | 6.08 | 0.09 | 0.21 | 2.25 Radio Failsafe; Cleared on resume |
| no | bad-burst | 2.91 | 0.80 | 1.44 | 2.03 | ARMED MANUAL | 2.57 | 0.04 | 0.20 | 2.27 Radio Failsafe; Cleared on resume |
| no | unplug ¹ | 2.90 | – | 0.75 | 1.31 | ARMED MANUAL | 5.52 | 0.04 | 0.17 | 2.28 Radio Failsafe; Cleared on resume |
| no | mp-off | 2.90 | 0.80 | 1.45 | 1.97 | ARMED MANUAL | 6.09 | 0.07 | 0.19 | 2.25 Radio Failsafe; Cleared on resume |
| no | cut, turning | 2.70 | 0.77 | 1.38 | 2.02 | ARMED MANUAL | 6.08 | 0.03 | 0.18 | 2.24 Radio Failsafe; Cleared on resume |
| no | cut, 5 min | 2.89 | 0.81 | 1.45 | 2.01 | ARMED MANUAL | 300.01 | 0.06 | 0.14 | 2.27 Radio Failsafe; Cleared on resume |

¹ unplug: neutral and stop counted from the unplug (our own neutral commands stop the robot); the last command
left 0.49 s after the unplug, and the loss is counted from it.

ArduPilot's outputs ramp down from 0.8 s (RC_OVERRIDE_TIME 0.7) and reach neutral at 1.4 s; without a
receiver "Radio Failsafe" at 2.25 s (RC_FS_TIMEOUT 0.7 + FS_TIMEOUT 1.5) does nothing (FS_ACTION 0). The
STATUSTEXT columns hold everything the autopilot sent from 0.5 s before the loss to 3 s after the resume.
These runs sent as component 190; the probe now sends as 255/25 like teleop (docs/robot_contract.md). One
re-check after that change (no receiver, cut): neutral 1.49 s, speed < 0.1 at 2.02 s, ARMED MANUAL, Radio
Failsafe / Cleared, resume 0.06 / 0.18 s: ArduPilot does not look at the component.

fake_robot (`--control-timeout 0.7`, `--max-accel 8`; no receiver to simulate):

| scenario | speed before m/s | neutral | speed < 0.1 | state during the loss | loss | resume: outputs | resume: speed > 0.1 | STATUSTEXT |
|---|---|---|---|---|---|---|---|---|
| kill | 3.00 | 0.72 | 1.09 | ARMED MANUAL | 6.32 | 0.07 | 0.07 | 0.70 Control timeout: motors neutral |
| cut | 3.00 | 0.73 | 1.10 | ARMED MANUAL | 6.04 | 0.01 | 0.01 | 0.71 Control timeout: motors neutral |
| bad-burst | 3.00 | 0.73 | 1.10 | ARMED MANUAL | 2.55 | 0.05 | 0.05 | 0.72 Control timeout: motors neutral |
| unplug ¹ | 3.00 | 0.09 | 0.43 | ARMED MANUAL | 5.53 | 0.02 | 0.02 | 0.73 Control timeout: motors neutral |
| mp-off | 3.00 | 0.73 | 1.07 | ARMED MANUAL | 6.05 | 0.01 | 0.01 | 0.71 Control timeout: motors neutral |
| cut, turning | 2.70 | 0.75 | 1.06 | ARMED MANUAL | 6.05 | 0.03 | 0.03 | 0.72 Control timeout: motors neutral |
| cut, 5 min | 3.00 | 0.73 | 1.10 | ARMED MANUAL | 300.06 | 0.03 | 0.03 | 0.71 Control timeout: motors neutral |

Not covered by the probe: teleop itself (after a restart or a joystick reconnect it sends neutral until the
sticks pass the centre: tests/test_teleop_e2e.py), and the real TX12 and Mission Planner GUI (a user run).

## sim_smoke findings per autopilot

`python -m tools.sim_smoke <connection>` (S0.4; exit codes and steps in its `--help`). Measured
2026-12-06 with the defaults (5 s rate window, 1.5 s probes at ±500, 2 s drive steps):
fake_robot `udpout:127.0.0.1:14560`, ArduPilot SITL `tcp:127.0.0.1:5762` (fresh start, `--wipe`).

| | Generic (fake_robot) | ArduPilot Rover 4.7.3 SITL | PX4 |
|---|---|---|---|
| HEARTBEAT autopilot / type | GENERIC / GROUND_ROVER, sysid 1 compid 1 | ARDUPILOTMEGA / GROUND_ROVER, sysid 1 compid 1 | pending |
| Manual / hold mode (`custom_mode`) | 0 MANUAL / 1 HOLD | 0 MANUAL / 4 HOLD (16 INITIALISING at boot) | 1<<16 MANUAL / AUTO.LOITER (assumed, not run) |
| Set mode | `MAV_CMD_DO_SET_MODE` p1=1, p2=mode: ACCEPTED | same: ACCEPTED in 0.03 s | p2=main, p3=sub (not run) |
| Throttle axis | `x`, +1000 forward, reverse yes | **`z`**, +1000 forward, reverse yes | pending |
| Steering axis | `y`, +1000 right (pivot in place) | `y`, +1000 right (pivot in place, skid) | pending |
| Range / neutral | -1000..1000 / 0 | -1000..1000 / 0 (`x`, `r` ignored) | pending |
| IMU message | SCALED_IMU | RAW_IMU (also SCALED_IMU2/3) | pending |
| Position message | LOCAL_POSITION_NED | GLOBAL_POSITION_INT; LOCAL_POSITION_NED only after EKF origin is set | pending |
| SET_MESSAGE_INTERVAL | works (rates within 1%) | works, per link (SYS_STATUS 1.0, ATTITUDE 10.0, RAW_IMU 5.0, GLOBAL_POSITION_INT 5.0 Hz measured) | pending |
| Other telemetry by default | none | ~20 types at 1 Hz on SERIAL1: AHRS, AHRS2, BATTERY_STATUS, EKF_STATUS_REPORT, GPS_RAW_INT, MEMINFO, MISSION_CURRENT, POWER_STATUS, RC_CHANNELS, SCALED_IMU2/3, SCALED_PRESSURE/2, SERVO_OUTPUT_RAW, SIMSTATE, SYSTEM_TIME, VFR_HUD, VIBRATION | pending |
| ARM prerequisites | throttle neutral (`x` within ±50); `--prearm-seconds` simulates a boot delay | pre-arm checks: GPS fix, EKF origin, consistent accels/gyros ("Arm: Accels inconsistent", "Arm: Gyros inconsistent"); fresh start: accepted on attempt 8, 14.2 s after the first attempt (~24 s after SITL start); later: first attempt, ACK in 0.01–0.06 s | pending |
| Stop after MANUAL_CONTROL ends | stopped 0.91 s after the last packet (0.7 s timeout + braking, 5 Hz position); since S5.2 stays ARMED in MANUAL, "Control timeout: motors neutral" (until S5.1: HOLD + "Failsafe: control timeout") | stays in MANUAL, no STATUSTEXT; outputs neutral after 1.16 s (`RC_OVERRIDE_TIME` 0.7, then the throttle ramp), stopped after 2.06–2.57 s from 1.8 m/s (default `RC_OVERRIDE_TIME` 3 s: 4.23 s) | pending |
| GCS failsafe | none since S5.2 (was: 3 s without GCS HEARTBEAT → HOLD) | `FS_GCS_ENABLE` 0 (off) by default; `FS_THR_ENABLE` 1, `FS_ACTION` 2, `FS_TIMEOUT` 1.5 s | pending |

The mapping is found by experiment: neutral first, then each field ±500 from neutral for 1.5 s,
measuring forward displacement and the heading change summed over every ATTITUDE (a pivot turns more
than 180° in 1.5 s on ArduPilot SITL, so end-minus-start would fold it back). Every probe starts from
a full stop (< 0.05 m/s for 0.3 s).

- ArduPilot (known profile): only the documented neutral (all zeros) is sent; the documented mapping
  (throttle `z`, steering `y`, ±1000) is verified, and a vehicle that moves at neutral or a different
  measured mapping is a failure (exit 4). No non-zero neutral is ever tried: `z` = 500 is half
  throttle on ArduPilot.
- Generic / unknown: neutral is all zeros, or `z` = 500 (the 0..1000 style) if zeros move.

Start state (S1.5): a vehicle that is armed or moving is first switched to its hold mode and must stay
below 0.05 m/s for 1 s within `--stop-timeout` (15 s), else exit 7. Measured 2026-12-07, ArduPilot
SITL driving in GUIDED to a point 300 m away, Mission Planner's traffic on 5760: "armed, GUIDED,
moving 2.98 m/s -> switched to HOLD (ACCEPTED in 0.03 s), still for 1 s after 5.4 s"; neutral moved
0.01 m; documented mapping confirmed; a warning named the other GCS 255/190; exit 0.

## Weak link

No netem: WSL2 is not installed (PX4 skipped), so `tc netem` and `tools/sim/netem.sh` are not
available. Two built-in tools give the same impairment (delay ± uniform jitter, random loss, each
direction, per MAVLink packet, seeded; `tools/link_impairment.py`). Both also take `--outage START:DUR`
(repeatable, S5.4): everything dropped both ways for DUR s from START s after the start, packets in
flight included, as a cut cable:

- fake_robot: `python -m tools.fake_robot --delay-ms 150 --jitter-ms 50 --loss 0.02`;
- ArduPilot SITL: `tools/sim/lossy_relay.py` between the client and SITL:
  ```
  python -m tools.sim.lossy_relay --target tcp:127.0.0.1:5763 --profile mid   :: UDP 14570
  python -m tools.sim_smoke udpout:127.0.0.1:14570
  ```
  The relay takes SITL's spare port 5763 and serves the client on UDP 14570 (`--listen`).

Profiles (as the planned netem ones): `good` 0 ms; `mid` 150 ± 50 ms, 2 % loss; `bad` 400 ± 150 ms,
10 % loss (one way; the round trip doubles the delay). For a manual test of any Windows program,
Clumsy (https://jagt.github.io/clumsy/) does the same on the network driver level (not installed,
not checked here).

### What a weak mobile link does (S6.1)

`tools/link_impairment.py` also models the deployment link (a weak mobile link with frequent drops, large
delays, RTSP video and MAVLink sharing it). Every feature is seeded (`--seed`) and per direction; fake_robot
and lossy_relay take the same options, and `--profile NAME` (both tools) gives a profile's values as defaults
that explicit options override, e.g. `--profile lte_weak --reorder-p 0.05`.

| Feature | Options | Model |
|---|---|---|
| Bursty loss (Gilbert–Elliott) | `--burst-share F` (share of packets in the bad state), `--burst-len N` (mean bad-state length, packets), `--burst-loss P` (loss in the bad state); `--loss` = loss in the good state | per packet: bad → good with p = 1 / N, good → bad with p = F / (1 − F) / N; mean loss (1 − F) · loss + F · P |
| Outages | `--outage-every S` (mean interval), `--outage-min` / `--outage-max` (1 / 5 s) | seeded schedule: exponential gaps, uniform length; both directions cut together, packets in flight lost (as `--outage START:DUR`) |
| Reordering | `--reorder-p P`, `--reorder-ms D` | a packet is held back D ms more with probability P; later ones overtake it |
| Bandwidth cap with a queue | `--rate-kbps R`, `--queue-ms Q` | one FIFO bottleneck per direction: a packet waits until the ones before it are sent at R (bufferbloat) and is dropped only if it would wait longer than Q |
| Competing stream (dummy video) | `--competing-kbps`, `--competing-fps` (25), `--competing-gop` (1), `--competing-iframe` (1) | downlink only: frames of 1200-byte packets fill the same bottleneck and are never delivered; every gop-th frame is iframe × larger at the same mean rate |
| Slow delay, in order | `--jitter-tau-s T`, `--in-order` | the jitter is a slowly varying process (time constant T, SD jitter / 2, clipped to ± jitter) instead of independent per packet; in order = a packet never leaves before an earlier one (one late packet holds back the ones behind it, which then arrive in a burst) |

Profiles (values per direction; `lte_weak` and `video_full` are **assumptions** about a weak mobile link, not
measured on one):

| Profile | Delay | Loss | Other |
|---|---|---|---|
| `good` / `mid` / `bad` | 0 / 150 ± 50 / 400 ± 150 ms, uniform per packet (reorders) | 0 / 2 / 10 % random | – |
| `lte_weak` | 375 ± 225 ms (150..600), `--jitter-tau-s 1`, `--in-order` | 1 % + bursts: 4 % of packets in bursts of ~8 with 60 % loss (~3.4 % in all) | 1 % of packets held back 150 ms; a 1–5 s outage every ~60 s |
| `video_full` | 60 ± 20 ms, `--jitter-tau-s 1`, `--in-order` | 0.5 % | cap 2 Mbit/s each way, queue 1000 ms; downlink video 1.8 Mbit/s, 25 fps, an I-frame 5 × a P-frame every 25 frames |

Tests: tests/test_link_profiles.py (each feature's statistics over 3000–40000 packets with a fixed seed).

### Stale and reordered MANUAL_CONTROL (S6.2)

MANUAL_CONTROL has no timestamp: a robot applies whatever arrives, so a reordered (older) packet sets the sticks
back for one period, and after an outage everything held up arrives together. Measured 2026-12-12 with
`python -m tools.sim.command_age` (25 Hz MANUAL_CONTROL through the real `MavLink` and `lossy_relay`, 120 s,
seed 1, defaults otherwise): each packet carries a code in `y`; fake_robot reports what it applied, ArduPilot SITL
4.7.3 through RC_CHANNELS on 5763 (25 Hz, so SITL rows are sampled, and `applied` < `sent`). Stale = applied after a
newer one; lag = how much older than the newest applied; age = how old the command in effect is (send → now).

| Robot, profile, UDP | Stale applied | Lag p50 / max | Stale held max | Age p50 / p95 / max | Longest freeze |
|---|---|---|---|---|---|
| fake `mid` (uniform jitter) | 518 (17.6 %) | 40 / 83 ms | 156 ms | 190 / 240 / 350 ms | 167 ms |
| fake `bad` (uniform jitter) | 1306 (48.4 %) | 81 / 280 ms | 233 ms | 442 / 592 / 732 ms | 233 ms |
| fake `lte_weak` (in order, outages) | 17 (0.6 %) | 160 / 241 ms | 95 ms | 423 / 1573 / 5402 ms | 5.05 s |
| fake `lte_weak --reorder-p 0.05` | 121 (4.5 %) | 120 / 280 ms | 132 ms | 429 / 1579 / 5409 ms | 5.05 s |
| SITL `mid` | 143 (7.2 %) | – | – | 226 / 296 / 906 ms | 683 ms |
| SITL `bad` | 642 (36.4 %) | – | – | 480 / 640 / 1300 ms | 715 ms |
| SITL `lte_weak` | 12 (0.7 %) | – | – | 463 / 643 / 1203 ms | 4.46 s |
| SITL `lte_weak --reorder-p 0.05` | 73 (3.9 %) | – | – | 464 / 644 / 1134 ms | 4.38 s |

After an outage on UDP at most 8 packets (fake) / 5 (SITL samples) arrive in a burst, the first one ≤ 0.53 s old:
the relay (like a real link) drops what it cannot deliver, so nothing minutes old comes back. The S4.5 "jerks" on
`bad` were reordering: `good`/`mid`/`bad` draw the jitter independently per packet, which reorders far more than a
mobile link that keeps one flow in order (`lte_weak`: 0.6 %).

Decision (S6.2):
- (b) **done, needed**: on `tcp_client` a full socket made the non-blocking `sendall` cut a packet in half (measured
  130845 bytes = 6230 × 21 + 15 written: the stream was corrupt) after the kernel had buffered ~120 kB (~5700
  MANUAL_CONTROL, minutes of driving at 25 Hz). Now a started packet is always finished and MANUAL_CONTROL is dropped,
  never queued, while the socket would block (`LinkStatus.send_blocked`; `tests/test_command_age.py`
  `TcpSendNeverQueuesControlTest`). UDP never queues (a datagram either goes or not). TCP itself still delivers old
  commands late: S6.3.
- (c) **optional, recommended for custom firmware**: `fake_robot --fresh-only` rejects a MANUAL_CONTROL whose MAVLink
  `seq` is behind the last one applied from the same sender (docs/robot_contract.md). Measured with it (fake, UDP,
  same seeds): stale applied 0 on every profile (`mid` 512 rejected, `bad` 1303, `lte_weak` 17, reorder 5 % 120); age
  p95 `mid` 240 → 220 ms, `bad` 592 → 501 ms; longest freeze `mid` 167 → 164 ms, `bad` 233 → 306 ms (rejected packets
  leave the older command in effect a little longer); `lte_weak` unchanged (1.58 s p95, 5.04 s freeze: the outages).
  ArduPilot is not changed: on an in-order link it applies 0.7 % stale commands, each at most ~0.24 s older.
- (a) for ArduPilot over UDP on a mobile link: nothing more is needed on our side.

### Reconnect behaviour (S6.9.1, S6.9.2)

- Identity: the robot key is `sysid{N}-{board uid}`; `robot_identity.json` (next to the mapping files) remembers
  (address, sysid) -> uid, so an unanswered AUTOPILOT_VERSION after a reconnect keeps the key, the verified mapping and
  the dead band (journal: «uid плати не прочитано, використовую відомий для цієї адреси»). With a remembered uid only,
  key parameters (SERVOx_FUNCTION, failsafe) differing from the saved ones refuse ARM («можливо, інший робот»); a
  different uid is another robot.
- The mapping in use never changes silently: a different plan after a reconnect holds the channels in use at trim and
  refuses ARM until the robot is recognised again or the operator types «так». An unverified mapping (a guess,
  `--manual` without `--check`) never allows ARM.
- TCP: after `tcp_hold_silence_s` (1.0 s since S6.10.8, was 0.7; at least 2 usual gaps) of silence teleop sends one neutral and holds the
  sticks; after `tcp_stale_reconnect_s` (5 s) of silence on an open socket (also a new socket never heard) the link
  closes it with RST and reconnects; the backoff resets only when the robot was heard. UDP needs none of this: a lost
  datagram is gone, control is sent through LOST as before.
- Prefer UDP to the robot where the bridge offers it (`udp_client HOST PORT`): one program at a time on the robot
  (docs/robot_params.md).

### Reconnects: outage and a stuck robot server (S6.9.4)

`python -m tools.sim.reconnect_drive --target tcp:127.0.0.1:5762|fake --link tcp|udp --case outage|stuck`: TeleopTool
(fake TX12) through a relay in the script to SITL with `tools/sim/robot1_replica.parm` (RCIN1/3/5/6 on outputs 1-4,
RCn_DZ 30) or to fake_robot with the same outputs; robot1's verified direct mapping (RC3 / RC1, dead band 40 %) saved
for the robot's key. ARM, throttle 0.6 for 5 s; then 15 s of `outage` (TCP: the relay neither reads nor accepts, what
teleop sends waits in the TCP buffers; UDP: every datagram dropped) or `stuck` (the bridge never serves its connection
again, only new ones after 15 s: robot1's second loss). The stick is released 2 s into it; after it, throttle 0.6 for
60 s. Stale = RC overrides with RC3 > 1550 reaching the robot after the outage (the stick has been centred for 13 s);
burst = overrides reaching it in the first 100 ms; follows = time until every override of the last 0.3 s is forward.
Before = 39b1447 (S6.8.7), after = S6.9.1-S6.9.3. 2026-12-13.

| Robot | Link, case | Code | Stale forward | Burst 100 ms | Reconnects | Follows stick | After 60 s |
|---|---|---|---|---|---|---|---|
| SITL | TCP outage 15 s | before | 50 | 377 | 0 | 0.31 s | CONNECTED, 25 Hz |
| SITL | TCP outage 15 s | after | 0 | 2 | 2 | 0.30 s | CONNECTED, 25 Hz |
| SITL | TCP stuck 15 s | before | 0 | 0 | 0 | never (SF re-armed at 10 s) | LOST all 60 s |
| SITL | TCP stuck 15 s | after | 0 | 0 | 3 | 1.01 s | CONNECTED, 25 Hz |
| SITL | UDP outage 15 s | before | 0 | 2 | - | 0.30 s | CONNECTED, 25 Hz |
| SITL | UDP outage 15 s | after | 0 | 1 | - | 0.30 s | CONNECTED, 25 Hz |
| fake | TCP outage 15 s | before | 50 | 378 | 0 | 0.31 s | CONNECTED, 25 Hz |
| fake | TCP outage 15 s | after | 0 | 2 | 2 | 0.30 s | CONNECTED, 25 Hz |
| fake | TCP stuck 15 s | before | 0 | 0 | 0 | never (SF re-armed at 10 s) | LOST all 60 s |
| fake | TCP stuck 15 s | after | 0 | 0 | 3 | 0.60 s | CONNECTED, 25 Hz |
| fake | UDP outage 15 s | before | 0 | 2 | - | 0.30 s | CONNECTED, 25 Hz |
| fake | UDP outage 15 s | after | 0 | 2 | - | 0.30 s | CONNECTED, 25 Hz |

In every run: no mapping change, no guess, no ARM refusal, no dropout in the journal (SITL and fake_robot answer
AUTOPILOT_VERSION after a reconnect; the unanswered case of robot1 is tests/test_robot_identity.py, ReconnectScenarioTest).
The TCP "before" burst carries the whole outage: 15 s of commands (the first 2 s forward) reach the robot within 50 ms;
"after": teleop sends one neutral after 0.7 s of silence (the default then; 1.0 s since S6.10.8) and holds the sticks, and after 5 s of silence closes the
socket with RST (the queued commands are dropped) and reconnects. The stuck server "before" is robot1's second loss: the
socket stays open, nothing arrives, the link stays LOST until Ctrl+C. Reconnect behaviour: prefer UDP to the robot where
the bridge offers it; on TCP a lost segment holds back everything after it (table below).

### UDP or TCP for control (S6.3)

Same runs as S6.2 (`python -m tools.sim.command_age --transport udp|tcp`, 120 s, seed 1): our `MavLink` on
`udp_client` or `tcp_client` to `lossy_relay` (`--listen tcp:PORT` for TCP). Over TCP the relay applies the same
impairment through a TCP model (`reliable=True`: nothing lost, delivered in order; a lost segment is resent after a
fast retransmit, 2 × delay + 120 ms, or after the retransmission timeout, ≥ 300 ms, doubling, one timer per
connection), so the TCP rows are a model of TCP over that link, not a kernel TCP over a real mobile network. Age = how
old the command in effect at the robot is; freeze = longest time with no new command applied; burst = commands
arriving together after a gap > 0.5 s; neutral = time ArduPilot spent stopped because no command came for 0.7 s
(`RC_OVERRIDE_TIME`), of 120 s.

| Robot, profile | Transport | Age p50 / p95 / max, ms | Longest freeze | Freezes > 0.5 s | Largest burst | Neutral (SITL) |
|---|---|---|---|---|---|---|
| fake `mid` | UDP | 189 / 240 / 350 | 0.16 s | 0 | - | - |
| fake `mid` | TCP | 191 / 531 / 1151 | 1.01 s | 6 | 29 pk, first 1120 ms old | - |
| fake `bad` | UDP | 442 / 592 / 732 | 0.25 s | 0 | - | - |
| fake `bad` | TCP | 1239 / 2859 / 5650 | 4.44 s | 74 | 129 pk, first 5612 ms old | - |
| fake `lte_weak` | UDP | 425 / 1585 / 5405 | 5.05 s | 2 | 8 pk, first 403 ms old | - |
| fake `lte_weak` | TCP | 897 / 9398 / 12828 | 12.32 s | 32 | 150 pk, first 12794 ms old | - |
| fake `lte_weak --outage-every 20` | UDP | 438 / 3082 / 5678 | 5.19 s | 4 | 7 pk, first 445 ms old | - |
| fake `lte_weak --outage-every 20` | TCP | 1300 / 9540 / 12750 | 12.43 s | 31 | 146 pk, first 12723 ms old | - |
| fake `lte_weak --reorder-p 0.05` | UDP | 432 / 1703 / 5522 | 5.17 s | 2 | 8 pk, first 488 ms old | - |
| fake `lte_weak --reorder-p 0.05` | TCP | 880 / 9391 / 12830 | 12.35 s | 32 | 160 pk, first 12792 ms old | - |
| fake `video_full` | UDP | 93 / 113 / 153 | 0.09 s | 0 | - | - |
| fake `video_full` | TCP | 92 / 113 / 353 | 0.30 s | 0 | - | - |
| SITL `mid` | UDP | 226 / 296 / 906 | 0.68 s | 1 | - | 0.0 s |
| SITL `mid` | TCP | 229 / 579 / 1129 | 0.71 s | 10 | 5 pk, first 415 ms old | 0.9 s |
| SITL `bad` | UDP | 480 / 640 / 1300 | 0.72 s | 1 | - | 0.0 s |
| SITL `bad` | TCP | 1129 / 1829 / 5619 | 3.77 s | 98 | 5 pk, first 5553 ms old | 36.2 s |
| SITL `lte_weak` | UDP | 463 / 643 / 1203 | 4.46 s | 5 | 4 pk, first 528 ms old | 7.3 s |
| SITL `lte_weak` | TCP | 531 / 1279 / 12731 | 11.55 s | 45 | 6 pk, first 12688 ms old | 49.5 s |
| SITL `lte_weak --outage-every 20` | UDP | 465 / 658 / 1277 | 4.44 s | 9 | 5 pk, first 496 ms old | 13.6 s |
| SITL `lte_weak --outage-every 20` | TCP | 521 / 1561 / 12046 | 11.80 s | 46 | 6 pk, first 12030 ms old | 61.0 s |
| SITL `lte_weak --reorder-p 0.05` | UDP | 464 / 644 / 1134 | 4.38 s | 5 | 4 pk, first 411 ms old | 7.1 s |
| SITL `lte_weak --reorder-p 0.05` | TCP | 535 / 1286 / 11646 | 11.63 s | 45 | 6 pk, first 11608 ms old | 49.9 s |
| SITL `video_full` | UDP | 130 / 170 / 780 | 0.68 s | 1 | - | 0.0 s |
| SITL `video_full` | TCP | 132 / 182 / 722 | 0.68 s | 1 | - | 0.0 s |

On a clean link (`video_full` without overload) both are equal. Wherever packets are lost TCP is worse on every
measure: a lost segment holds up everything behind it (head-of-line blocking), retransmission timeouts double during
an outage, and after the gap the backlog arrives at once: up to 160 commands, the first 12.8 s old, which the robot
applies one after another. ArduPilot spent 36–61 s of 120 s stopped on TCP against 0–14 s on UDP. On UDP a lost
command is simply replaced by the next one 40 ms later.

Recommendation: `udp_client` to the robot (or to its Tailscale address, 100.x) for control on any mobile or lossy
link; `tcp_client` only where UDP cannot pass (a firewall, a TCP-only serial bridge) and the link loses nothing.
The transport is the operator's choice in the settings; there is no automatic switch (S6.3, as for RTSP).

### Link quality grade for the operator (S6.4)

`robot/link_quality.py` grades the link good / poor / bad («Зв'язок добрий / поганий / дуже поганий») from
`LinkStatus` every teleop tick, with the main reasons: «Зв'язок поганий: RTT 900 мс, втрати 12 %». teleop shows
it in the status line (`LINK CONNECTED  RTT ...  loss ... | Зв'язок поганий: ...`) and the journal (source `link`)
gets each shown change: good = ІНФО, poor = ПОПЕРЕДЖЕННЯ, bad = ПОМИЛКА. `LinkStatus` gained `rtt_p95_s`,
`rx_silence_s` (since the last vehicle message), `rx_window_packets` (the loss sample) and `rx_gap_max_window_s` (longest gap between vehicle messages,
last 10 s, the current silence included).

Thresholds (`LinkQualitySettings`, NEW; ≥ poor = poor, ≥ bad = bad; [П] = [ПРИПУЩЕННЯ], not measured on a real link):

| Metric | Poor | Bad | Note |
|---|---|---|---|
| Silence (no vehicle message) | 0.3 s [П] | 0.5 s | an outage is bad 0.60–0.64 s after it starts (measured below) |
| HEARTBEAT age | 1.5 s | 3.0 s | as DEGRADED / LOST |
| Loss, last 10 s | 5 % [П] | 15 % [П] | counted from 100 packets in the window (right after connecting 9 of 71 lost on `mid` graded it bad) |
| RTT median, last 10 s | 600 ms [П] | 1.5 s [П] | |
| RTT p95, last 10 s | 1.0 s [П] | 2.5 s [П] | |
| Longest gap, last 10 s | 1.0 s [П] | 2.5 s [П] | a past outage keeps the grade for 10 s |
| Command age estimate (RTT / 2 + half a period) | 400 ms [П] | 1.0 s [П] | UDP (S6.3) |
| Hysteresis | 20 % [П] | | a metric leaves a level only 20 % below the threshold |
| Hold | worse after 0.2 s | better after 3 s [П] | no flapping |

Calibration, measured 2026-12-12 on fake_robot (UDP, 60 s per profile, graded every 40 ms from 3 s on; outage runs:
`--outage 8:3 --outage-every 0`, 5 seeds/profiles). Targets from the task: good → good; mid → good/poor; bad and
lte_weak → poor/bad; an outage → bad within 1 s.

| Profile | Not yet graded | Good | Poor | Bad | Main reason when not good |
|---|---|---|---|---|---|
| `good` | – | 100 % | – | – | – |
| `mid` | 2.3 % | 92.0 % | 5.7 % | – | HEARTBEAT age (a lost 1 Hz HEARTBEAT: 2 s) |
| `bad` | – | – | 99.4 % | 0.6 % | RTT median, then HEARTBEAT age |
| `lte_weak` | – | – | 55.4 % | 44.6 % | RTT, longest gap, silence |
| `video_full` | – | 100 % | – | – | – |
| Outage 3 s (`good` × 3, `mid`, `lte_weak`) | | | | bad after 0.635 / 0.644 / 0.633 / 0.621 / 0.600 s | silence |

No grade is shown until the first RTT sample (a «good» before it was wrong on `bad`), unless a metric is already poor
(silence, HEARTBEAT age); the loss share counts from 100 packets. Before these two rules (same runs): `mid` 82.9 % good
/ 17.1 % poor and now and then bad right after connecting (loss 13 % from 71 packets); `bad` 91.5 % poor / 8.5 % bad.

Not calibrated on SITL, a real mobile link or a real robot. Tests: tests/test_link_quality.py.

### Traffic budget on a weak link (S6.5)

Measured 2026-12-12 on ArduPilot SITL 4.7.3 through `lossy_relay` (UDP, 60 s, seed 1), our client with its telemetry
streams (`robot.streams`, trim on: ATTITUDE 10, the IMU message 5, VFR_HUD 2, SYS_STATUS 1, BATTERY_STATUS 1 Hz,
the `TelemetrySettings` defaults) and MANUAL_CONTROL: `python -m tools.sim.command_age --robot sitl --telemetry
[--rate-hz 15] [--timesync-s 0] [--attitude-hz 5] --profile video_full`. Bytes are MAVLink bytes counted by the relay
(no IP/UDP headers). Command age as in S6.2; telemetry delay = how much later an ATTITUDE arrived than the earliest
one of the run (arrival − `time_boot_ms`, minus its minimum), gap = longest interval between two ATTITUDE.

| Profile, variant | Up (to robot) | Down (from robot) | Command age p50 / p95 / max, ms | Telemetry delay p50 / p95 / max, ms | ATTITUDE gap max |
|---|---|---|---|---|---|
| `good`, defaults (25 Hz, TIMESYNC 2 s, ATTITUDE 10 Hz) | 26.5 pk/s, 609 B/s | 21.7 pk/s, 988 B/s | 64 / 94 / 714 | 28 / 49 / 65 | 134 ms |
| `video_full`, defaults | 26.5 pk/s, 609 B/s | 21.8 pk/s, 994 B/s | 126 / 165 / 826 | 81 / 175 / 202 | 296 ms |
| `video_full`, control 15 Hz | 16.5 pk/s, 379 B/s | 21.8 pk/s, 994 B/s | 139 / 185 / 792 | 72 / 165 / 201 | 261 ms |
| `video_full`, control 10 Hz | 11.5 pk/s, 264 B/s | 21.8 pk/s, 994 B/s | 154 / 214 / 784 | 74 / 169 / 206 | 252 ms |
| `video_full`, TIMESYNC off | 26.0 pk/s, 596 B/s | 21.3 pk/s, 981 B/s | 124 / 164 / 804 | 76 / 172 / 211 | 372 ms |
| `video_full`, ATTITUDE 5 Hz | 26.5 pk/s, 609 B/s | 16.8 pk/s, 793 B/s | 122 / 162 / 792 | 76 / 169 / 194 | 543 ms |
| `video_full`, video 2.1 Mbit/s > the 2 Mbit/s cap | 26.5 pk/s | 21.8 pk/s | 116 / 166 / 766 | 821 / 880 / 908 | 271 ms |
| `lte_weak` (no outages), defaults | 26.5 pk/s, 611 B/s | 21.8 pk/s, 991 B/s | 396 / 596 / 1046 | 267 / 436 / 597 | 560 ms |
| `lte_weak` (no outages), 10 Hz, ATTITUDE 5 Hz, TIMESYNC off | 11.0 pk/s, 253 B/s | 16.4 pk/s, 783 B/s | 455 / 645 / 1105 | 236 / 416 / 473 | 798 ms |

The command age max (~0.7–0.8 s) and the 0.68 s freezes appear on `good` too: SITL's RC_CHANNELS (25 Hz) stalls now
and then, not the link. On the wire every packet also carries IPv4 + UDP (28 B) and, over Tailscale, WireGuard
(32 B) + outer IPv4/UDP (28 B) (protocol sizes, not measured): defaults ≈ 26.5 × 111 B ≈ 2.9 kB/s ≈ 24 kbit/s up and
≈ 2.9 kB/s down, about 1.2 % of a 2 Mbit/s video.

Recommendations (defaults **not changed**, no `weak_link_preset`: the numbers do not justify one):
- Control rate: keep 25 Hz. 10 Hz saves ≈ 15 pk/s (≈ 1.7 kB/s ≈ 13 kbit/s with Tailscale headers) but adds 28 / 49 ms
  to the command age p50 / p95 on `video_full` and 59 / 49 ms on `lte_weak`; MAVLink is too small to matter next to
  the video.
- TIMESYNC: keep on (2 s). Off saves 13 B/s and changes nothing measurable, but the RTT (and the S6.4 grade, the
  command-age estimate) would be lost.
- ATTITUDE: keep 10 Hz. 5 Hz saves ≈ 200 B/s down and doubles the longest gap (296 → 543 ms).
- What matters is the video bitrate: when the video fills the bottleneck its queue delays everything sent the same
  way, here the telemetry by 0.82–0.91 s (RTT median 1.08 s), while control (the other direction) stayed at
  116 / 166 ms. Keep the RTSP bitrate well below the sustained capacity of the robot's upload (≈ 70–80 %
  [ПРИПУЩЕННЯ]); the S6.4 grade shows the overload as «Зв'язок поганий: RTT ...».

Video side, no code (from documentation, **not verified**): DSCP EF on MAVLink packets would not survive the path.
WireGuard, which Tailscale uses (wireguard-go / the kernel module), does not copy the inner DSCP to the outer packet
(the kernel module carries only the ECN bits), so the network sees every tunnel packet the same; and mobile operators
apply QoS per bearer (QCI / 5QI) set by the network, while DSCP set by a subscriber is commonly ignored or rewritten
at the operator's edge. Prioritisation therefore has to come from keeping the video bitrate below the capacity, not
from marking.


Measured 2026-12-06 with `python -m tools.sim_smoke` (defaults): fake_robot with its built-in
impairment, ArduPilot SITL through `lossy_relay` on 5763. Heartbeat age = time since the last vehicle
HEARTBEAT at the end; max gap = longest interval between two received heartbeats; loss = downlink
sequence gaps over the whole run (relay counters agree: mid 1.7 % up / 1.9 % down, bad 10.1 % / 9.6 %).

| Robot, profile | Rates ATTITUDE / SYS_STATUS / IMU, Hz | ARM ACK | Heartbeat age / max gap | Downlink loss | Drive (fwd / rev m, left / right deg) | Stop after control ends | Result |
|---|---|---|---|---|---|---|---|
| fake_robot good | 10.0 / 1.0 / 5.0 | 0.011 s | 0.03 / 1.03 s | 0.0 % | +1.00 / -1.00, -87 / +85 | 0.80 s, HOLD | OK |
| fake_robot mid | 9.4 / 1.0 / 5.0 | 0.359 s | 0.62 / 2.01 s | 1.8 % | +0.98 / -0.99, -87 / +91 | 1.26 s, HOLD | OK |
| fake_robot bad | 9.4 / 1.0 / 4.6 | 1.073 s | 0.72 / 3.01 s | 9.6 % | +1.01 / -0.86, -90 / +86 | 1.51 s, HOLD | OK (3 of 3 seeds; one earlier run failed, see below) |
| ArduPilot good | 10.0 / 1.0 / 5.0 | 0.031 s | 0.04 / 1.02 s | 0.0 % | +3.63 / -3.70, -252 / +259 | outputs 1.12 s, stopped 1.96 s | OK |
| ArduPilot mid | 9.8 / 1.0 / 5.2 | 0.298 s | 0.38 / 2.09 s | 1.9 % | +3.67 / -3.65, -265 / +257 | outputs 1.42 s, stopped 2.31 s | OK |
| ArduPilot bad | 9.6 / 1.0 / 4.4 | 0.595 s | 0.80 / 2.08 s | 9.6 % | +3.53 / -3.90, -252 / +239 | outputs 1.90 s, stopped 2.82 s | OK |

Stop times include the link delay (MANUAL_CONTROL already sent is still in flight, and the
telemetry that shows the stop arrives one way late). On `bad` the heartbeat gap reached 3.01 s,
which was fake_robot's GCS-lost limit (3 s) until S5.2, when that failsafe was removed.
One fake_robot `bad` run (before the probe fix below, seed 1) failed the axis mapping: after the
first probe the robot no longer moved. The cause was not identified (sim_smoke did not yet check the
mode); sim_smoke now stops with "the vehicle left manual control during the test" and the
STATUSTEXT when that happens. The probe fix: on a slow link a command's motion starts and ends one
round trip late, so each probe now waits a round trip and for the stop before it reads the end pose
(without it, motion spilled into the next probe and the mapping came out wrong).

## RC override on any robot (S6.7, measured 2026-12-12)

Rover 4.7.3 SITL (git 7881f752), rover-skid, stock parameters (`SITL_CONTRACT=0 pixi run sim_rover`: the contract
parm file is not loaded), `--wipe`. `tools/sim/rc_override_probe.py` sends RC_CHANNELS_OVERRIDE as 255/25 at 25 Hz
on TCP 5762, observes SERVO_OUTPUT_RAW, VFR_HUD, HEARTBEAT and STATUSTEXT as 255/190 on 5763 and plays the receiver
on UDP 5501 (`--receiver none|present|lost`). Outputs: `tools/sim/passthrough2.parm` (RCIN1 on output 1, RCIN3 on
output 3) or `tools/sim/robot1_replica.parm` (robot1's four outputs RCIN1/3/5/6, its RC ranges, `RC7_OPTION 153`
arm switch, `MODE_CH 8`, its failsafe values, `ARMING_REQUIRE 1`, accelerometer not calibrated). Command 1700 µs
on our channels; times from the last override. JSON in `.sim/probe/`.

    SITL_CONTRACT=0 pixi run sim_rover -- --wipe          (plus --defaults ...,tools\sim\passthrough2.parm)
    python -m tools.sim.rc_override_probe --channels 1,3 --outputs 1,3 --receiver none --scenario all

Disarmed and channels left alone:

| What | 2-ch raw, receiver | 2-ch raw, no receiver | robot1 replica, no receiver |
|---|---|---|---|
| state | DISARMED MANUAL | DISARMED HOLD (radio failsafe at boot, `FS_ACTION 2`) | DISARMED HOLD |
| outputs follow the override while DISARMED | yes, 1700 | yes, 1700 | yes, outputs 1–4 at 1700 (`ARMING_REQUIRE 1` changes nothing for pass-through) |
| other channels (RC2, RC7, RC8) with 65535 / 0 | untouched | untouched | RC7 (arm switch), RC8 (mode) untouched (0) |
| arm / mode change caused by the override | none | none | none |
| `chan2_raw = 0` after an override 1700 | RC2 back to the receiver (1500) | RC2 **stays 1700** (no receiver to go back to) | stays 1700 |
| ARM by the autopilot | – | – | refused: «Arm: 3D Accel calibration needed», «Arm: Radio failsafe on», «PreArm: no motor, sail or scripting outputs define» |

Link loss (our overrides stop; a killed teleop, a cut network and a dead modem are the same for the autopilot:
nothing arrives):

| # | Outputs | Receiver | Parameters | Outputs leave 1700 | Last moving | During the loss |
|---|---|---|---|---|---|---|
| L1 | raw RCIN1/3 | present (1500) | stock | 3.02 s → the receiver's 1500 | 3.69 s | stock `RC_OVERRIDE_TIME 3` |
| L2 | raw | none from boot | stock | **never** (10 s) | 9.96 s (end) | 1.58 m/s throughout, «PreArm: Radio failsafe on» |
| L3 | raw | lost at the cut | stock | **never** (8 s) | 7.98 s (end) | HOLD at 2.58 s («Radio Failsafe»), still 1.61 m/s: HOLD does not stop pass-through |
| L4 | raw | none | `RC_OVERRIDE_TIME 0.7` | never | 7.99 s (end) | 1.58 m/s |
| L5 | raw | none | `SERVO_RC_FS_MSK 5` | never | 8.02 s (end) | 1.58 m/s: the mask works only for the Scaled functions |
| L6 | RCIN1Scaled/3Scaled (140/142) | none | `SERVO_RC_FS_MSK 5` | 1.08 s → trim | 1.76 s | output 1680 for 1700 (rescale + dead zone) |
| L7 | Scaled | lost | mask 5 | 1.06 s → trim | 1.78 s | |
| L8 | Scaled | present | mask 5 | 3.03 s → the receiver | 3.72 s | |
| L9 | Scaled | lost | mask 0 | never | 7.96 s (end) | 1680 held, 1.46 m/s |
| L10 | robot1 replica (raw ×4) | none | robot1 | never | 8.04 s (end) | max 1.60 m/s |
| G1 | raw | present | stock, 2 s gap then 1700 again | 1700 through the gap | – | min 1.62 m/s; a new value obeyed 0.07 s after the gap |

What this means: raw pass-through has no failsafe at all (ArduPilot copies `radio_in` to the output; reverse,
range and failsafe do not apply), so without a receiver it drives on until the battery dies. RCINnScaled with the
channel's `SERVO_RC_FS_MSK` bit (bit rc-1) goes to trim after `RC_FS_TIMEOUT` (1 s stock, `FS_THR_ENABLE` ≠ 0).
Scaled outputs apply `SERVOn_REVERSED` and the RC reverse (`AP_SRV_Channel::pwm_from_angle`, `RC_Channel::
norm_input_dz`), raw ones do not: the `P` fix sets `SERVOn_REVERSED = RCn_REVERSED` where they differ so that the
direction stays as before (robot1: `SERVO2_REVERSED 1 → 0`, because RC3 is not reversed).

### Driving through teleop on SITL (S6.7.7, measured 2026-12-12)

`tools/sim/teleop_drive.py` runs `tools/teleop.py` itself with a fake TX12 and typed keys against the SITL
(TCP 5762) and observes as above: summary and audit from the journal, `P` + «так» (`--fix`), the stand test (`S`,
answers from the outputs seen during each pulse), the risk prompt «так», ARM (SF up), throttle stick 0.5 for 4 s,
DISARM (SF down), ARM again, 3 s, then the link cut (teleop's link sends nothing) for 8 s. No receiver in all runs.
JSON in `.sim/drive/`.

| Robot | Method / ARM | Stand test → mapping | Driving | DISARM: outputs trim / stopped | Cut: outputs trim / stopped | During the cut |
|---|---|---|---|---|---|---|
| classic rover, S5 contract (`ardupilot_rover_contract.parm`) | MANUAL_CONTROL / autopilot ARM | – | 1.79 m/s, ARMED MANUAL | 0.03 / 0.85 s | 1.17 / 1.71 s | ARMED MANUAL, «Radio Failsafe» |
| 2-ch raw RCIN1/RCIN3, stock | RC override / software ARM (DISARMED HOLD throughout) | tank: left RC1, right RC3 | 1.91 m/s | 0.04 / 0.82 s | **never / never** | 1.88 m/s at 8 s |
| 2-ch after `P` (140/142, mask 5) | RC override / software | (guess, same) | 1.77 m/s | 0.10 / 0.81 s | 1.05 / 1.77 s | |
| robot1 replica (4-ch raw), as is | RC override / software (its own ARM is refused) | tank: left RC1, RC3; right RC5, RC6 | 1.52 m/s | 0.03 / 0.78 s | **never / never** | 1.49 m/s at 8 s |
| robot1 replica after `P` (6 changes incl. `SERVO2_REVERSED 1 → 0`, mask 53) | RC override / software | tank: left RC1, RC3; right RC5, RC6 — all four outputs forward on «газ уперед» (direction kept) | 1.82 m/s | 0.04 / 0.85 s | 1.04 / 1.81 s | |

The S5 contract run (`python -m tools.sim_smoke tcp:127.0.0.1:5762`, contract + no receiver) still passes: loss
while driving → stopped 2.12 s, MANUAL, «Radio Failsafe»; DISARM accepted in 0.024 s; BAD_DATA 0. The first run
right after a `--wipe` start showed a speed of ≥ 0.1 m/s for 3 s after DISARM with the outputs at trim in 0.08 s;
the same drive a minute later stopped in 0.78 s: the EKF speed is not valid in the first tens of seconds (as in D0
of docs/robot_params.md), so the runs above start 45 s after SITL.

### BAD_DATA: what the reason means (S6.7.6)

The link counts a packet pymavlink cannot decode as BAD_DATA, keeps pymavlink's reason and the address it came
from (`LinkStatus.bad_data_reason`, `.bad_data_source`), journals the first one and then at most one per 30 s
(«Пошкоджені дані MAVLink (BAD_DATA) від 100.64.0.20:14550: invalid MAVLink CRC in msgID 30 …; усього 7»), and
`mav_probe` prints one summary line with the likely cause. Likely causes by reason:

| pymavlink reason | Likely cause |
|---|---|
| `invalid MAVLink CRC in msgID N` | bytes damaged on the way (weak radio, a serial line with noise or the wrong baud rate), or message N of another MAVLink dialect / version: its CRC extra differs (a custom or newer ArduPilot message) |
| `invalid MAVLink prefix` / `Bad prefix` | not MAVLink on this port: another protocol, two programs writing to the same UDP port, a console or NMEA on the serial port |
| `Invalid signature` | MAVLink 2 signing is on at the robot; the client does not sign |
| `invalid MAVLink message length` / `Unable to unpack` | truncated packets: a lossy bridge, a UDP MTU limit |
| `invalid incompat_flags` | a MAVLink 2 feature the client does not support |

## robot1 follow-up on SITL (S6.8, measured 2026-12-12)

All runs: Rover 4.7.3 SITL with the robot1 replica after `P` (`.sim/r1_fixed.parm`: RCINnScaled 140/142/144/145,
`SERVO_RC_FS_MSK 53`, no receiver, `ARMING_REQUIRE 1`, `BRD_SAFETYOPTION 3`, `RC7_OPTION 153`, `RC_FS_TIMEOUT 1.0`).

### Jerky driving on a weak link (S6.8.4)

`python -m tools.sim.jerk_probe --profile bad|lte_weak [--relay-args "..."] --seconds 120 --out .sim/jerk/X.json`
runs teleop (fake TX12, `--record`, `--journal`) through `tools/lossy_relay.py` (UDP 14570 → SITL TCP 5763) with a
mapping direct throttle RC3 / steering RC1, ARMs, and sends a triangle throttle 0.25..0.8 (period 8 s) after 3 s;
an observer on TCP 5762 (not through the relay) records SERVO_OUTPUT_RAW and RC_CHANNELS. A dropout = output 2
within 3 µs of 1500 while the command is above trim (the start latency excluded). Each dropout's cause: the uplink
gap before it (RC3 input unchanged; ≥ 0.9 × RC_FS_TIMEOUT → RC failsafe), our send stall (record `sent_age` >
0.2 s), trim sent by teleop itself, RCn_DZ, else other. "DERP-like" = `--delay-ms 60 --jitter-ms 20 --loss 0.01
--outage-every 10 --outage-min 0.7 --outage-max 3`.

| Profile, 120 s | Uplink gaps 0.2-0.5 / 0.5-1 / 1-1.5 / 1.5-3 / >3 s (max) | Dropouts by cause | Output at trim, total |
|---|---|---|---|
| bad | 17 / 0 / 0 / 0 / 0 (0.28 s) | none | 0 s |
| lte_weak, before | 3 / 1 / 0 / 0 / 2 (7.78 s) | link gap → RC failsafe 2 | 10.04 s |
| lte_weak, after the fix | 4 / 1 / 0 / 0 / 1 (3.39 s) | link gap → RC failsafe 1, teleop trim 1 (0.84 s) | 3.19 s |
| DERP-like, before | 0 / 0 / 1 / 6 / 3 (7.58 s) | link gap → RC failsafe 6; teleop's own trim 4 (1.6-7.5 s each, after LOST → CONNECTED) | 27.67 s |
| DERP-like, after the fix | 2 / 0 / 1 / 6 / 0 (2.85 s) | link gap → RC failsafe 7; teleop trim / RC DZ / other 3 (0.16-0.25 s) | 9.70 s |

Our send loop never stalled (max `sent_age` 0.05-0.07 s in every run). When the link came back the output jumped
from trim to the commanded value: 79-370 µs.

Finding: after every LOST → CONNECTED teleop sent trim until the configuration was read again (S6.7.2: maybe
another robot); through DERP-like outages that read took 1.6-7.5 s, longer than the outage itself. Fix (S6.8.4):
`VehicleConfigWatch.on_same_robot` — the reconnect got the same board uid (a fresh AUTOPILOT_VERSION) → teleop goes
on at once; no uid or another uid → it still waits. The remaining dropouts are uplink gaps ≥ RC_FS_TIMEOUT: that is
the link-loss stop working as designed. Raising `RC_FS_TIMEOUT` would hide only the 1.0-1.5 s gaps (1 of 7 in the
DERP-like run, estimated from the gap distribution, not run) and add the same time of driving on a real cut, so no
parameter change is proposed.

### Arming an RC override robot (S6.8.5)

`python -m tools.sim.arm_probe --out .sim/arm/r1_fixed.json` (override from sysid 255 on TCP 5763, commands on
5760, observer on 5762):

| Step | Result |
|---|---|
| DISARMED, override RC1 / RC3 1700 | outputs 1 and 2 → 1729: they follow without ARM |
| override stops | outputs at trim after 1.03 s (RC failsafe, mask 53) |
| override again while the RC failsafe is active | outputs follow after 0.08 s |
| RC7 (`RC7_OPTION 153`) 1100 → 1900 by override | not armed; «Arm: 3D Accel calibration needed», «PreArm: no motor, sail or scripting outputs defined»: the switch runs the arming checks |
| MAVLink ARM (param2 0) | MAV_RESULT_FAILED, the same texts |
| MAVLink ARM param2 2989 | ACCEPTED, armed |
| MAVLink ARM param2 21196 | ACCEPTED, «Throttle armed» |
| DISARM param2 21196 | ACCEPTED each time |

So the software ARM (`--arm auto`) stays the default for such robots; `--arm force` (21196, «так» once per robot)
arms the autopilot past its checks when that is wanted; RC7 is never used by default.

### BAD_DATA headers (S6.8.6)

pymavlink's BAD_DATA carries the whole bad frame; `robot.link.frame_header` reads its header (MAVLink 1 / 2, sysid,
compid, seq, len, msgID) into `LinkStatus.bad_data_header`, the journal line and `mav_probe`'s summary. A bad
HEARTBEAT from a sysid / compid other than the robot's is journaled once per pair: «на цьому порту ще одна програма
шле HEARTBEAT з неправильним CRC (sysid X, compid Y), не автопілот; на керування не впливає». The link state is not
touched.

S6.9.3: another program that sends control commands to the robot (RC_CHANNELS_OVERRIDE, MANUAL_CONTROL, COMMAND_LONG
ARM/DISARM to our robot or to all; from a bad frame's header only for a sender already heard in valid frames) is
journaled once per sysid / compid and kind as a WARNING: «Інша
програма (sysid 255 compid 1 …) теж керує роботом: …; її команди можуть перекривати наші». ArduPilot takes RC override
from any sender with sysid MAV_GCS_SYSID (255), so two programs overwrite each other: control from one program at a time
(docs/robot_params.md, «Одна програма за раз»). Our own sysid / compid cannot be told from us and is not reported.

S6.9.3, dropout causes: 'override' only when RC_CHANNELS shows none of the values we sent within its age + 0.3 s (it
comes at 10 Hz and lags our 20+ Hz sends); then a value sent within RCn_DZ of trim is 'rc_dz' (the scaled output is trim
by design). robot1 2026-12-12, t = 121.8 s: the stick returned to the centre, 1518 was sent
(inside RC1_DZ 30), RC_CHANNELS still showed the previous 1532: reported as «override не дійшов», now «у мертвій зоні
RC1_DZ 30».

### Manual channel roles, `--check` and driving (S6.8.7)

`python -m tools.sim.manual_probe --mixing tank --left 1,3 --right 5,6` / `--mixing direct --throttle 3 --steering
1` runs `robot_setup --manual ... --check` in-process (answers to «що робили колеса?» from the outputs during each
pulse: tank — left wheels = outputs 1, 2, right = 3, 4; direct — a mixing ESC, throttle output 2, steering output
1), then teleop with the saved mapping: ARM (SF), throttle 0.5 for 4 s, steering 0.5 for 3 s, DISARM.

| Mapping | `--check` | Journal in teleop | Throttle 0.5: outputs (µs from trim) / speed | Steering 0.5: outputs / speed |
|---|---|---|---|---|
| tank: left RC1, RC3; right RC5, RC6 | 4 of 4 right («вв», «нн», «вн», «нв»), exit 0 | «мапінг каналів RC (задано вручну, перевірено на підставці)», software ARM | 1, 2: +214; 3, 4: +236 / 1.65 m/s | 1, 2: +214; 3, 4: −236 / 0.09 m/s (turn in place) |
| direct: throttle RC3, steering RC1 | 4 of 4 right, exit 0, 7.7 s | the same | 2: +214 / 0.03 m/s | 1: +214 / 0.88 m/s |

The direct run shows the outputs only: SITL's skid physics reads outputs 1 and 3 as left / right, so a "mixing
ESC" robot cannot be driven in SITL (throttle on output 2 does not move it; steering on output 1 drives the left
side).

Found here: without a receiver ArduPilot sends RC_CHANNELS with `chancount 0` but the override values in the
channels (`chan1_raw 1600`, unused 0). The stand-test diagnostics (S6.8.2) used `chancount` and showed «вхід ?»
on such robots (robot1 has no receiver); `rc_monitor.rc_channels_values` now takes every channel with a value
then. After the fix: «RC3 надіслано 1620 → вхід 1620 → вихід 2 1621».

## SITL on another machine over Tailscale (manual, not automated)

1. On the machine with SITL: start `tools\sim\run_ardupilot_rover.bat` and allow `ArduRover.elf` in
   Windows Firewall for private networks (Tailscale counts as one), or add an inbound rule for
   TCP 5760–5763 on the Tailscale interface.
2. Find its address: `tailscale ip -4` on that machine (`100.x.y.z`).
3. From this machine: `tailscale ping 100.x.y.z` shows whether the path is direct
   (`pong from ... via <ip>:<port>`) or relayed (`via DERP(<region>)`); relayed adds tens of ms and
   is less steady. `tailscale status` shows the same per peer.
4. Connect: `python -m tools.sim_smoke tcp:100.x.y.z:5762` (Mission Planner on the SITL machine keeps
   5760). The relay can run on either side, e.g. `--target tcp:100.x.y.z:5763`.

Teleop shows the path itself (S6.6, `robot/tailscale.py`): for a 100.x / fd7a:115c:a1e0:: host and when the
`tailscale` CLI is found, a background thread runs `tailscale ping --c 1` every 30 s (never on the control
threads). The status line gets `TS direct 35 ms` or `TS relay waw 120 ms`; a change of path (direct ↔ relay,
another DERP region, no reply) goes to the journal (relay = WARNING). `--no-tailscale` turns it off.

S7 V1 made it any tunnel (`robot/tunnel.py` TunnelWatch, read only, every 30 s): Tailscale by address, host name
or MagicDNS name (`tailscale status --json`, then `tailscale ping`); else WireGuard (`wg show all dump`: the
peer whose AllowedIPs cover the host, handshake age, stale above 180 s, byte counters; on Windows `wg` needs an
administrator console, otherwise «не перевіряється (потрібні права адміністратора)»); else «тунель не визначено
/ не перевіряється». The readiness line is «тунель»; `video_link_check` shows the same for a camera.

## Video on a very bad link (S7)

A bench that reproduces the field symptoms (smeared frames on UDP, freezes and seconds of delay on TCP, false
reopens) without the robot. Everything runs on this PC; nothing touches a real camera or router.

### Components

| Part | What it does |
|---|---|
| `tools/sim/bench_camera.py` (`pixi run bench_camera`) | MediaMTX (`.bench/mediamtx/mediamtx.exe`, v1.22.1, downloaded once) + one FFmpeg encoder per camera profile, publishing `rtsp://127.0.0.1:8554/<profile>` (SRT on 8890). Every frame carries a burnt-in machine clock (`tools/video_clock.py`). |
| `tools/video_clock.py` | 2 × 32 cells under the picture: wall clock ms (40 bit), frame index (16 bit), CRC-8. The receiver reads it back: delay = receive time − code (camera and receiver share one clock). It also renders the expected frame for an index, so a smeared frame is told from a clean one (16 × 9 blocks, mean abs diff > 28 in any block). |
| `tools/sim/rtsp_impair_proxy.py` (`pixi run rtsp_impair_proxy`) | An RTSP proxy that rewrites SETUP ports and impairs the media: UDP per packet (`tools/link_impairment.py`), TCP interleaved as a reliable stream (losses become retransmission delay, never holes). |
| `tools/video_link_check.py` (`pixi run video_link_check`) | Opens a camera the way the app does (PyAV, FFmpeg/OpenCV or GStreamer, the transport as given) for 60 s and reports delay, freezes, smears, reopens, the stream's GOP / key frame size / bitrate / B-frames, and what to change (S7 V1). |
| `tools/sim/video_bench.py` (`pixi run video_bench`) | The matrix: camera profiles × link profiles × modes, one `video_link_check` process per cell; a table plus JSON. |
| `tools/sim/clumsy_profile.ps1`, `tools/sim/netem_profile.sh` | The same link profiles for a real camera: Clumsy on Windows (restarted with new values on schedule), `tc netem` on Linux. The proxy stays the reproducible reference. |

### Camera profiles (`bench_camera.PROFILES`)

| Profile | Picture | Encoder |
|---|---|---|
| weak | 640×360, 12 fps | H.264 baseline, 300 kbit/s CBR, GOP 1 s |
| typical480 | 640×480, 25 fps | H.264 high, 1.5 Mbit/s VBR, GOP 2 s |
| typical720 | 1280×720, 25 fps | H.264 high, 2 Mbit/s VBR, GOP 4 s |
| h265 | 640×480, 25 fps | H.265 (x265 ultrafast: this 4-core PC), 1 Mbit/s, GOP 2 s |
| bframes | 640×480, 25 fps | H.264 high, 1.5 Mbit/s, GOP 2 s, 2 B-frames |

### Link profiles (`tools/link_impairment.py` PROFILES, one way)

| Profile | Delay ± jitter | Loss | Outages | Spikes |
|---|---|---|---|---|
| field-starlink | 65 ± 75 ms, in order | phases of 20–40 s: 5 % then 18 % | every 60–120 s for 0.7–1.7 s | every 15 s +100–300 ms for 0.5 s |
| lte-bad | 110 ± 90 ms | 1 % + bursts | every 45 s for 0.5–3 s | every 20 s +200–600 ms for 1 s |
| relay-tcp-like | 60 ± 20 ms | 0 | none | every 8 s +300–1500 ms for 1 s (a relay / TCP-in-TCP queue) |
| starlink-replay (S12) | RTT/2 of the ride 2026-12-20 (~60 ms) ± 10 ms | the ride's, per second (~10 %) | the ride's: 16 silences in 439 s, 5 of 3.9–14.1 s | the ride's |
| starlink-fit (S12) | blocks of 10–30 s of 2026-12-15 (RTT p50 ~130, p95 ~400 ms) ± 10 ms | the blocks' (~14 %) | the blocks' short silences (~17/min, 0.4 s) + long ones of 2026-12-20: 20 an hour, 3.6–15.4 s | the blocks' |
| starlink-stress (S12) | real pieces, 120 s | normal, high-loss piece | 1, 3, 6, 14 s | a real 400-ms piece |
| starlink-heavy (S12 N4) | the calm RTT of 2026-12-20, 120 s | 5 %, bursts of 30 / 45 / 60 / 80 % for 1–5 s every 5–20 s, one 20-s phase at 60 % [ПРИПУЩЕННЯ: the user's words] | none | none |
| starlink-recovery (S12 N4) | the calm RTT of 2026-12-20, 520 s | ~0 | 5 × each of 1, 3, 6, 14 s, 20 s apart, seeded order | none |

S12 profiles play a trace (`--trace NAME|FILE`, `tools/sim/traces`, `tools/sim/link_model.py`): a cut drops what is
sent during it, both ways for `outage_both/unknown`, the downlink only for `outage_no_failsafe`. Give every proxy of
one bench the same `--trace-start` (a `time.time()` value) and seed: video and MAVLink then lose the link together.

S12 N4: TCP on the S12 profiles (`tcp_cc`) is tools/sim/tcp_model.py: a congestion window (Reno growth per ACKed
segment, as Linux counts; loss found when a later segment arrived, as RACK; tail loss probe; delayed ACKs of Windows),
a 64 kB send buffer with back pressure (the proxy stops reading the camera, MediaMTX then drops for a slow reader;
lossy_relay drops what does not fit, as ArduPilot does) and the connect (a SYN in a cut or lost is tried again after
1, 3, 7 and 15 s; Windows loopback cannot hold a real SYN, so the proxy holds the accepted connection that long).
Bulk transfer at 130 ms against the formula 1.22 × MSS / (RTT × √loss): 2 % 1.19–1.35×, 5 % 1.18–1.34×, 10 %
1.02–1.13×, 18 % 0.62–0.73× (timeouts), 6 seeds. The older profiles keep the older TCP model (no window).
`--loss-scale X` multiplies a trace's loss (not its cuts); `link_bench --video-loss-scale 0.33` gives it to the
video proxy only: whether video packets are lost as often as MAVLink messages is not measured yet
(`fit_link --video-json` turns one `video_link_check --json` from the robot into the scale).

Any profile takes a small path MTU after a colon: `field-starlink:--mtu-bytes=1280:--mtu-mode=fragment` (UDP:
a lost fragment loses the whole packet) or `...:--mtu-mode=drop` (a PMTU black hole: a too-big packet is
dropped; on TCP the model learns the smaller MSS after 4 timeouts, as Windows' black-hole detection does).

### Commands

```
pixi run bench_camera --profiles weak,typical480                       :: cameras on 8554 (Ctrl+C stops)
pixi run rtsp_impair_proxy --upstream 127.0.0.1:8554 --listen 8654 --profile field-starlink
pixi run video_link_check rtsp://127.0.0.1:8654/weak --backend pyav --transport udp --seconds 60
pixi run video_bench --seconds 45 --out .bench/results/before.json     :: the whole matrix (~3 min a cell)
```

### A new ride: add it and refit the model (one command)

```
python -m tools.sim.fit_link logs\robot\<record>.csv --journal logs\robot\<journal>.jsonl --trace tools\sim\traces\ride_<YYYY-MM-DD><x>.csv
```

It prints the ride's numbers and writes the reduced trace (time, duration, RTT, loss, episode: no address).
`starlink-fit` takes its blocks from every `ride_*.csv` in `tools/sim/traces` except the replay ride
(`link_model.fit_sources`), and its long outages from the measured ones of 2026-12-20 plus every cut of 3 s or longer
of a ride added later, at the rate those rides give together (`link_model.long_outages`). The next `link_bench` run
uses the new model; nothing else to edit. A new replay ride: set `REPLAY` in `tools/sim/link_model.py`. Commit the
reduced trace only, never the record or the journal.

If the same ride has a `video_link_check --json` (`video_udp.json` / `video_tcp.json`), add `--video-json FILE`:
it prints the video's loss against MAVLink's as `link_bench --video-loss-scale`.

A real camera on a real bad link: run `video_link_check` against it from the operator PC. Without the burnt-in
clock the delay is measured with a phone stopwatch: film the stopwatch with the camera and, in one phone photo,
the stopwatch and the app window side by side; delay = stopwatch − the time shown in the app (5 photos, take
the median).

### Before S7 (measured 2026-12-18, 45 s per cell, this PC)

Delay of the frame shown (burnt-in clock), ms; frozen = total time with no new frame for > 0.5 s; smeared =
frames shown that differ from the expected picture; shown = frames that reached the screen; reopens = RTSP
reopens by the app. The app's default settings were used (`--settings defaults`: stall 2000 ms, latency
guard 1000 ms, backoff up to 4 s, GStreamer decoder auto, jitter buffer 0); transport as in the cell.

| Camera | Link | Mode | p50 ms | p95 ms | max ms | frozen s | longest s | smeared | shown | reopens |
|---|---|---|---|---|---|---|---|---|---|---|
| weak | none | ffmpeg-udp | 104 | 141 | 181 | 0.0 | 0.0 | 0 | 522 | 0 |
| weak | none | ffmpeg-tcp | 101 | 114 | 137 | 0.0 | 0.0 | 0 | 514 | 0 |
| weak | none | gstreamer-udp | 109 | 129 | 146 | 0.0 | 0.0 | 0 | 520 | 0 |
| weak | none | gstreamer-tcp | 111 | 131 | 174 | 0.0 | 0.0 | 0 | 526 | 0 |
| weak | field-starlink | ffmpeg-udp | 201 | 283 | 454 | 0.0 | 0.0 | 251 | 503 | 0 |
| weak | field-starlink | ffmpeg-tcp | 190 | 440 | 858 | 2.6 | 0.8 | 0 | 405 | 0 |
| weak | field-starlink | gstreamer-udp | 195 | 379 | 582 | 0.0 | 0.0 | 281 | 419 | 0 |
| weak | field-starlink | gstreamer-tcp | 201 | 477 | 879 | 7.6 | 0.9 | 0 | 346 | 0 |
| weak | lte-bad | ffmpeg-udp | 251 | 326 | 813 | 0.6 | 0.6 | 69 | 496 | 0 |
| weak | lte-bad | ffmpeg-tcp | 232 | 725 | 1584 | 12.4 | 5.7 | 0 | 343 | 2 |
| weak | lte-bad | gstreamer-udp | 247 | 595 | 786 | 5.5 | 4.4 | 114 | 418 | 1 |
| weak | lte-bad | gstreamer-tcp | 226 | 598 | 1102 | 17.4 | 10.0 | 0 | 305 | 2 |
| weak | relay-tcp-like | ffmpeg-udp | 182 | 1374 | 1547 | 18.0 | 4.0 | 0 | 325 | 3 |
| weak | relay-tcp-like | ffmpeg-tcp | 185 | 1031 | 1413 | 11.4 | 4.0 | 0 | 390 | 2 |
| weak | relay-tcp-like | gstreamer-udp | 183 | 1280 | 1507 | 6.8 | 1.4 | 0 | 465 | 1 |
| weak | relay-tcp-like | gstreamer-tcp | 183 | 1327 | 1633 | 7.6 | 1.6 | 0 | 456 | 1 |
| typical480 | none | ffmpeg-udp | 58 | 67 | 81 | 0.0 | 0.0 | 0 | 1072 | 0 |
| typical480 | none | ffmpeg-tcp | 56 | 68 | 84 | 0.0 | 0.0 | 0 | 1073 | 0 |
| typical480 | none | gstreamer-udp | 60 | 69 | 95 | 0.0 | 0.0 | 0 | 1074 | 0 |
| typical480 | none | gstreamer-tcp | 60 | 69 | 97 | 0.0 | 0.0 | 0 | 1077 | 0 |
| typical480 | field-starlink | ffmpeg-udp | 135 | 268 | 412 | 0.0 | 0.0 | 965 | 1029 | 0 |
| typical480 | field-starlink | ffmpeg-tcp | 261 | 614 | 942 | 4.8 | 0.7 | 0 | 643 | 0 |
| typical480 | field-starlink | gstreamer-udp | 139 | 354 | 2440 | 0.0 | 0.0 | 651 | 734 | 0 |
| typical480 | field-starlink | gstreamer-tcp | 266 | 690 | 1650 | 10.5 | 1.6 | 0 | 430 | 0 |
| typical480 | lte-bad | ffmpeg-udp | 190 | 269 | 644 | 0.5 | 0.5 | 795 | 959 | 0 |
| typical480 | lte-bad | ffmpeg-tcp | 387 | 1566 | 2275 | 29.5 | 6.3 | 19 | 367 | 3 |
| typical480 | lte-bad | gstreamer-udp | 173 | 269 | 755 | 3.5 | 1.9 | 775 | 888 | 0 |
| typical480 | lte-bad | gstreamer-tcp | 244 | 1166 | 2219 | 36.1 | 11.2 | 0 | 158 | 4 |
| typical480 | relay-tcp-like | ffmpeg-udp | 132 | 1303 | 1493 | 17.5 | 5.2 | 0 | 662 | 3 |
| typical480 | relay-tcp-like | ffmpeg-tcp | 131 | 974 | 1338 | 12.0 | 4.3 | 0 | 801 | 2 |
| typical480 | relay-tcp-like | gstreamer-udp | 134 | 1248 | 1445 | 5.5 | 1.4 | 0 | 962 | 1 |
| typical480 | relay-tcp-like | gstreamer-tcp | 132 | 1272 | 1576 | 7.6 | 1.5 | 0 | 931 | 1 |
| typical720 | field-starlink | ffmpeg-udp | - | - | - | 0.0 | 0.0 | 0 | 0 | 11 |
| typical720 | field-starlink | ffmpeg-tcp | 355 | 1158 | 1638 | 8.6 | 1.4 | 0 | 770 | 0 |
| h265 | field-starlink | ffmpeg-udp | 218 | 294 | 539 | 26.9 | 3.8 | 347 | 389 | 1 |
| h265 | field-starlink | ffmpeg-tcp | 380 | 973 | 1632 | 10.9 | 1.4 | 0 | 707 | 0 |
| bframes | field-starlink | ffmpeg-udp | 984 | 1066 | 2775 | 0.7 | 0.7 | 931 | 947 | 0 |
| bframes | field-starlink | ffmpeg-tcp | 1066 | 1446 | 2518 | 3.7 | 1.5 | 0 | 676 | 0 |
| weak | field-starlink, MTU 1280 fragment | ffmpeg-udp | 203 | 305 | 539 | 1.0 | 1.0 | 329 | 486 | 0 |
| weak | field-starlink, MTU 1280 drop | ffmpeg-tcp | - | - | - | 0.0 | 0.0 | 0 | 0 | 5 |

Findings:

- UDP with losses: no freezes, but most frames shown are smeared (typical480 on field-starlink: 965 of 1029).
  OpenCV's FFmpeg capture and GStreamer hand every concealed frame on as a good one.
- TCP with losses: no smears, but freezes and p95 delay of 0.4–1.4 s; on lte-bad up to 5.7 s in one freeze.
- relay-tcp-like (delay spikes, no loss): p95 > 1 s on every mode, and the latency guard reopens even UDP.
- typical720 (GOP 4 s, big key frames) on field-starlink UDP: not one frame in 45 s, 11 reopens: a key frame
  of ~100 UDP packets never arrives whole at 5–18 % loss, and the stall timeout reopens again and again.
- H.265 on UDP: 27 s of 45 frozen and 347 smeared. B-frames (2) on field-starlink: p50 ~1 s on both
  transports, against 135 / 261 ms for the same stream without B-frames (typical480). Two B-frames alone
  explain ~80 ms (2 frames at 25 fps); the rest is not explained yet (open question for V5/V6).
- Path MTU 1280: on UDP (fragments) the smears stay as without it; on TCP with a black hole (too-big segments
  dropped) not one frame: the app reopens every 2 s, before the model's black-hole detection (4 timeouts)
  learns the smaller segment size, and each reopen starts over.

### After V2: PyAV capture, no smeared frame (measured 2026-12-18)

The app reads RTSP through PyAV (`pyav_capture.py`, backend `pyav`, the default for new settings when PyAV is
installed; FFmpeg/OpenCV and GStreamer stay as the user's choice). FFmpeg's messages on the reader's thread
('RTP: missed N packets', 'error while decoding MB ...', late packets) mark the packet as damaged; from then on
every frame is held back until a key frame decodes with no new damage. The screen keeps the last good frame,
darkened, with «втрата пакетів · чекаю ключовий кадр»; the detector gets nothing in between. Silence is measured
on packets: waiting for a key frame is not a stall; the session is reopened when it died, when no packet came
for the stall timeout, or after 5 × the stall timeout with packets but no clean frame. UDP receive buffer:
`rtsp_udp_buffer_kb` (4096 KB). Same cells, same settings as the "before" table:

| Camera | Link | Mode | p50 ms | p95 ms | max ms | frozen s | longest s | smeared | shown | reopens |
|---|---|---|---|---|---|---|---|---|---|---|
| weak | none | pyav-udp | 111 | 132 | 159 | 0.0 | 0.0 | 0 | 513 | 0 |
| weak | none | pyav-tcp | 113 | 132 | 150 | 0.0 | 0.0 | 0 | 514 | 0 |
| weak | field-starlink | pyav-udp | 214 | 246 | 269 | 34.6 | 9.0 | 0 | 108 | 0 |
| weak | field-starlink | pyav-tcp | 195 | 406 | 889 | 2.8 | 0.8 | 0 | 393 | 0 |
| weak | lte-bad | pyav-udp | 256 | 351 | 819 | 8.9 | 1.8 | 0 | 400 | 0 |
| weak | lte-bad | pyav-tcp | 229 | 447 | 1274 | 15.1 | 7.2 | 0 | 317 | 2 |
| weak | relay-tcp-like | pyav-udp | 192 | 1362 | 1552 | 15.3 | 3.6 | 0 | 348 | 3 |
| weak | relay-tcp-like | pyav-tcp | 189 | 1041 | 1405 | 11.4 | 4.0 | 0 | 383 | 2 |
| typical480 | none | pyav-udp | 59 | 73 | 90 | 0.0 | 0.0 | 0 | 1067 | 0 |
| typical480 | none | pyav-tcp | 59 | 73 | 86 | 0.0 | 0.0 | 0 | 1071 | 0 |
| typical480 | field-starlink | pyav-udp | - | - | - | 0.0 | 0.0 | 0 | 0 | 3 |
| typical480 | field-starlink | pyav-tcp | 278 | 1136 | 1640 | 8.3 | 1.5 | 0 | 592 | 0 (*) |
| typical480 | lte-bad | pyav-udp | 146 | 235 | 435 | 35.1 | 7.7 | 0 | 145 | 0 |
| typical480 | lte-bad | pyav-tcp | 261 | 1405 | 2144 | 29.9 | 8.1 | 0 | 323 | 2 (*) |
| typical480 | relay-tcp-like | pyav-udp | 133 | 1449 | 1595 | 17.2 | 4.9 | 0 | 682 | 3 |
| typical480 | relay-tcp-like | pyav-tcp | 134 | 1286 | 1504 | 12.2 | 5.2 | 0 | 786 | 2 |
| typical720 | field-starlink | pyav-udp | - | - | - | 0.0 | 0.0 | 0 | 0 | 3 |
| typical720 | field-starlink | pyav-tcp | 355 | 1249 | 1708 | 15.2 | 7.7 | 0 | 430 | 1 |
| h265 | field-starlink | pyav-udp | 198 | 486 | 513 | 25.9 | 9.6 | 0 | 41 | 1 |
| h265 | field-starlink | pyav-tcp | 376 | 1120 | 1776 | 10.3 | 1.4 | 0 | 639 | 0 |
| bframes | field-starlink | pyav-udp | - | - | - | 0.0 | 0.0 | 0 | 0 | 3 |
| bframes | field-starlink | pyav-tcp | 1147 | 1950 | 2467 | 19.9 | 8.0 | 0 | 447 | 1 |
| weak | field-starlink, MTU 1280 fragment | pyav-udp | 206 | 365 | 455 | 36.9 | 7.7 | 0 | 57 | 0 |
| weak | field-starlink, MTU 1280 drop | pyav-tcp | 196 | 694 | 5839 | 0.5 | 0.5 | 0 | 306 | 1 |

(*) re-measured after the last fix (a new session holds frames until its first clean key frame; before it the
first P-frames after a reopen, decoded without a reference, showed 8 smeared frames in typical480 · lte-bad).

Findings (V2):

- Smeared frames shown: 0 in every cell (before: 251–965 per cell on UDP with losses, 19 on TCP lte-bad).
- The price on UDP: the picture now waits for a clean key frame. weak on field-starlink UDP shows 108 frames in
  45 s (35 s frozen, counted between frames shown); typical480, typical720 and bframes on field-starlink UDP show
  none at all: a key frame of typical480 (77 KB ≈ 55 packets, measured) arrives whole at 18 % loss in ~0.002 % of
  tries (0.82^55) (before, the same cells showed 965 smeared of 1029, or none).
  This is the camera side (GOP, key frame size: docs/weak_link_setup.md, section 1), not something the program can
  repair; such a stream is usable on this link only over TCP or with a smaller key frame.
- TCP cells: like before (no smears before either); p95 delay 0.4–1.4 s stays: V3/V4 (latency guard on TCP).
- relay-tcp-like: still 2–3 reopens per 45 s from the latency guard, also on UDP: V3.
- Path MTU 1280 with a black hole on TCP: 306 frames shown and 1 reopen (before: none, 5 reopens); probably
  because PyAV's stall is measured on packets, so the session outlives the model's 4 black-hole timeouts (not
  checked further).


### V3: when to reopen, what a failure says

- The latency guard («RTSP stream N ms behind; reopening») works on TCP only. On UDP there is no queue to drain
  (FFmpeg drops a late packet): relay-tcp-like showed 2–3 such reopens per 45 s on UDP in both tables above,
  with the longest freeze of those cells 3.6–5.2 s.
  After V3, the same cells (PyAV UDP, 45 s):

  | Camera | p50 ms | p95 ms | max ms | frozen s | longest s | smeared | shown | reopens |
  |---|---|---|---|---|---|---|---|---|
  | weak | 179 | 1288 | 1706 | 4.3 | 1.6 | 0 | 478 | 0 (V2: 15.3 s frozen, 348 shown, 3 reopens) |
  | typical480 | 133 | 1294 | 1636 | 4.1 | 1.5 | 0 | 981 | 0 (V2: 17.2 s frozen, 682 shown, 3 reopens) |

  The p95 delay (~1.3 s) is the link's own spikes (300–1500 ms in this profile); nothing on our side can remove
  it on UDP.
- A reopen keeps the detector (its background model is not rebuilt); only the alerts restart.
- A failed open names the cause, never the address: connect timeout or refusal (-138, 10060, 10061, «timed
  out») → «камера не відповідає на RTSP (TCP) — перевірте зв'язок / тунель / адресу»; 401 → login / password /
  token; 404 → the path; only a 461 says «використайте UDP/TCP». The camera is shown by its profile name
  («передня»), else as `rtsp://203.0.*.*:****/…`; host, port, path, credentials and query tokens are removed
  from the error text and the log lines.

### V4: TCP latency guard (measured 2026-12-18, 45 s a cell, PyAV TCP)

- PyAV on TCP measures how far packets arrive behind their PTS (against the session's minimum, which may
  creep up 10 ms/s for clock drift). Behind by more than `rtsp_latency_guard_ms` (default now 600, was 1000):
  it drops packets unseen up to the newest key frame that is within the guard, after flushing the decoder;
  frames that still reference dropped ones go through the damage path (held until clean). A PTS step back
  of more than 1 s restarts the measure.
- Reopen only when catching up failed for `rtsp_catchup_timeout_s` (NEW, 5 s); other backends keep the
  short hold.
- Two TCP sessions in a row that opened but brought no frame: every reopen status carries «схоже на «чорну
  діру» MTU — виміряйте: pixi run path_mtu_check …». Open attempts that fail are not counted (a camera that
  is off would get the MTU hint too); on the bench the MTU-drop link lets the open succeed.
- Buffers: the TCP path has no buffer of its own beyond FFmpeg's demuxer (`fflags nobuffer`, reorder queue
  64); nothing to shrink further was found.

| Camera | Link | p50 ms | p95 ms | max ms | frozen s | longest s | smeared | shown | reopens | V2 p95 / frozen / shown / reopens |
|---|---|---|---|---|---|---|---|---|---|---|
| weak | field-starlink | 209 | 396 | 481 | 6.6 | 1.3 | 0 | 349 | 0 | 406 / 2.8 / 393 / 0 |
| weak | lte-bad | 257 | 373 | 781 | 7.8 | 2.4 | 0 | 402 | 0 | 447 / 15.1 / 317 / 2 |
| weak | relay-tcp-like | 188 | 217 | 556 | 9.1 | 3.4 | 0 | 403 | 0 | 1041 / 11.4 / 383 / 2 |
| typical480 | field-starlink | 253 | 424 | 687 | 13.7 | 4.5 | 0 | 411 | 0 | 1136 / 8.3 / 592 / 0 |
| typical480 | lte-bad | 215 | 438 | 552 | 30.2 | 10.3 | 0 | 197 | 3 | 1405 / 29.9 / 323 / 2 |
| typical480 | relay-tcp-like | 127 | 156 | 515 | 10.6 | 3.4 | 0 | 823 | 0 | 1286 / 12.2 / 786 / 2 |
| typical720 | field-starlink | 280 | 418 | 661 | 23.0 | 4.3 | 0 | 260 | 0 | 1249 / 15.2 / 430 / 1 |
| bframes | field-starlink | 1047 | 1202 | 1481 | 15.3 | 4.0 | 0 | 312 | 0 | 1950 / 19.9 / 447 / 1 |
| weak | field-starlink, MTU 1280 drop | 222 | 1439 | 5457 | 6.4 | 1.5 | 0 | 330 | 0 | 694 / 0.5 / 306 / 1 |

Findings: p95 delay fell to 0.16–0.44 s in every cell except B-frames (1.2 s, its ~1 s floor is still
unexplained) and MTU drop. The price: frames dropped while catching up count as frozen time, so
typical480/typical720 on field-starlink show fewer frames (411 vs 592, 260 vs 430) and more frozen seconds.
In the MTU-drop cell p95 rose (694 → 1439 ms) and frozen time rose (0.5 → 6.4 s), with no reopen: the
guard waits up to 5 s where V2 reopened; one run each, not repeated.

The guard default 600 ms also applies to FFmpeg and GStreamer TCP (not requested for them). FFmpeg TCP,
same cells, guard 600 vs 1000:

| Camera | Link | p95 ms 600 / 1000 | frozen s 600 / 1000 | shown 600 / 1000 | smeared 600 / 1000 | reopens 600 / 1000 |
|---|---|---|---|---|---|---|
| weak | lte-bad | 1014 / 1153 | 7.6 / 7.4 | 436 / 437 | 0 / 0 | 0 / 0 |
| weak | relay-tcp-like | 1199 / 1376 | 17.5 / 15.3 | 314 / 348 | 0 / 0 | 4 / 3 |
| typical480 | lte-bad | 921 / 1172 | 27.8 / 26.6 | 202 / 330 | 0 / 6 | 5 / 3 |
| typical480 | relay-tcp-like | 1008 / 1113 | 19.2 / 17.2 | 599 / 676 | 0 / 0 | 4 / 3 |

With FFmpeg, 600 ms buys 105–250 ms of p95 for one or two extra reopens and 1–2 s more frozen time.

### V5: why GStreamer was slower (measured 2026-12-18)

The pipeline as it runs (`video_link_check --backend gstreamer` prints it, and the app logs it on open):

    rtspsrc protocols=tcp latency=0 drop-on-latency=true do-retransmission=false ntp-sync=false
      ! rtph264depay ! h264parse ! d3d11h264dec discard-corrupted-frames=true
      ! queue leaky=downstream max-size-buffers=1 max-size-time=0 max-size-bytes=0
      ! d3d11convert ! video/x-raw(memory:D3D11Memory),format=BGRA ! d3d11download
      ! videoconvert ! video/x-raw,format={I420,NV12,BGRA,BGRx,BGR} ! appsink drop=true max-buffers=1 sync=false

The suspects from the task were already handled (rtspsrc latency 0, drop-on-latency, appsink drop / one
buffer / no sync, no decodebin). The root cause was the colour conversion: `videoconvert` (one thread)
turned the software decoder's I420 (or a hardware decoder's NV12) into BGR. Measured per frame:

| Frame | videoconvert I420 | videoconvert NV12 | OpenCV BT.601 | OpenCV BT.709 (remap) |
|---|---|---|---|---|
| 640x480 | 7.7 ms | 20.1 ms | 0.3 ms | — |
| 1280x720 | 24.6 ms | 59.4 ms | 2.5 ms | 6.3 ms |
| 1920x1080 | 55.4 ms | 134.4 ms | 5.3 ms | 13.0 ms |
| 2560x1440 | 97.4 ms | 237.8 ms | 8.2 ms | 20.3 ms |

Above the 40 ms frame period (25 fps) the leaky queue drops frames. Now the appsink takes I420 / NV12 / BGRA
as they come and `retrieve()` converts with OpenCV, honouring the stream's colorimetry: BT.601 limited goes
straight through `cvtColor`; BT.709 / BT.2020 / full range are first remapped (a 2x2 chroma mix at chroma
size plus one chroma term added to luma) so the same fast decode gives their colours (≤ 2 levels off the
exact equations).

Bench, clean link, TCP, 30 s, GStreamer (hd1080 = 1920x1080 25 fps, 4 Mbit/s, new bench camera):

| Camera | Decoder | before: p50 / p95 ms, fps shown | after: p50 / p95 ms, fps shown | FFmpeg / PyAV same stream |
|---|---|---|---|---|
| hd1080 | software (avdec) | 171 / 230, 9.6 | 72 / 130, 22.9 | 96 / 122, 23.9 / 100 / 131, 24.0 |
| hd1080 | auto (d3d11) | 117 / 139, 24.6 | 120 / 169, 22.6 | |
| bframes | software | 866 / 874, 25.0 | 857 / 866, 25.0 | |
| bframes | auto (d3d11) | 861 / 892, 19.2 | 861 / 874, 18.4 | 897 / 904, 25.0 (FFmpeg) |

Findings:
- On the software decoder the 1080p stream went from 9.6 to 22.9 fps shown and p50 171 → 72 ms. The d3d11 path
  converts on the GPU already and did not change.
- d3d11 shows ~18–19 fps of a 25 fps stream with B-frames; a 3-buffer queue did not help (559 vs 516–554
  frames). Not solved: with B-frames choose «програмний» decoder.
- The ~0.9 s on the bframes camera is the same for FFmpeg, PyAV and GStreamer on a clean link: it is the
  sender side, not the receiver. Likely the bench encoder (libx264 runs without `-tune zerolatency` when
  B-frames are on: lookahead and frame threads); that cause is not verified. A real camera with B-frames
  adds its own encoder delay; the receiver adds none.
- Exposed as settings (NEW, guessed): `gst_drop_on_latency` (on), `gst_retransmission` (off; UDP only,
  needs a server with RTX). Not measured on the bench: MediaMTX offers no RTX.

### V6: HUD and «слабкий зв'язок» (measured 2026-12-18)

- HUD (bottom-left of the live picture, RTSP only): «відео: OK / втрата пакетів / наздоганяю / немає
  сигналу / перепідключення · спроба K · відставання N мс · M кбіт/с · слабкий зв'язок»; red when not OK.
  «відставання» is measured against the session's best frame (PTS vs arrival), so the link's constant delay
  is not in it; it is shown only in OK / наздоганяю (in other states it is an old number). kbit/s: PyAV only
  (it counts packets), hidden after 2 s without packets.
- «Слабкий зв'язок» (NEW setting `weak_link_mode`, off; form checkbox + «URL під-потоку»; app
  `--weak-link --sub-url URL`; `video_link_check ROBOT --weak-link` takes the profile camera with the new role
  `sub`): opens the sub stream instead of the main one, strictly — no sub URL, no connection, never a fall
  back. The detector runs on the sub stream at its own size up to 640 px (larger sub streams are scaled to
  640 to keep SuBSENSE in its 50 ms budget). A CLI start without `--weak-link` turns the switch off for that
  session. The app shows one camera, so there are no extra cameras to pause.

Bandwidth: `tools.sim.command_age` (fake robot, UDP, MANUAL_CONTROL 25 Hz, our telemetry streams, 60 s) through
a 600 kbit/s bottleneck with a 1 s queue; the dummy video stream shares the robot → us direction:

| Video in the bottleneck | telemetry samples | telemetry delay p95 | link loss | RTT median | commands applied |
|---|---|---|---|---|---|
| none | 630 | 16 ms | 0 % | 15 ms | 1500 / 1500 |
| 300 kbit/s (a weak sub stream) | 630 | 17 ms | 0 % | 30 ms | 1500 / 1500 |
| 550 kbit/s (sub stream near the cap) | 630 | 39 ms | 0 % | 46 ms | 1500 / 1500 |
| 1500 kbit/s (a typical main stream) | 482 | 41 ms | 19 % | 1005 ms | 1500 / 1500 |

A sub stream that fits leaves MAVLink untouched; a main stream above the link's rate fills the queue
(RTT 1 s) and drops 19 % of the robot's messages. Commands (the other direction) were not affected here:
the dummy video is one-way. Not measured with a real rate-limited radio.

### V7: SRT input and the board relay (measured 2026-12-18, 45 s a cell)

libsrt is in none of our builds: PyAV 19.1.0 wheels (FFmpeg without `srt` in `-protocols`), OpenCV's FFmpeg,
the pixi FFmpeg 9.1 (conda-forge `gpl` build: `ffmpeg -protocols` has no srt; conda-forge has no libsrt
package: `pixi search` finds only libsrtp2 (SRTP, another thing) and `srt` (a subtitle library)), GStreamer
1.28.9 (no `srtsrc`). Not checked: PyAV built from source against an FFmpeg with `--enable-libsrt`, other
GStreamer installers. What works without them: MediaMTX (one Go binary, SRT built in, already used by the bench)
as a local gateway: `pixi run srt_gateway "srt://ROBOT:8890?streamid=read:cam" --latency-ms 400` reads SRT and
serves `rtsp://127.0.0.1:8564/robot` on this PC only; the app opens that (PyAV, TCP: loopback, no loss).
An `srt://` URL typed in the app goes to PyAV strictly; without libsrt it says so and names the gateway (no
fall back). Units: MediaMTX source `latency` is in **milliseconds** (measured: 400 → glass-to-glass ~600 ms,
400000 → ~7 s); FFmpeg's `latency` is in microseconds; `srt_url()` turns a URL latency below 10000 into µs.

Board relay (`tools/relay/`, for the user, we deploy nothing): `mediamtx_board.yml` (pulls the camera over
RTSP TCP, serves RTSP 8554 and SRT 8890; read-only user `operator`, publish only from 127.0.0.1) and
`install_board.sh` (arm64 / armv7 / armv6 / x86_64; the release checksum is verified; the yml installed 0600:
it holds the camera password; systemd unit). The guide: docs/weak_link_video.md.

Bench: `video_bench --modes srt` = bench camera → MediaMTX SRT 8890 → `udp_impair_proxy` (the link profile on
the SRT UDP, both ways) → `srt_gateway` (latency 400 ms) → app (PyAV TCP). SRT has no RTP loss to see, and the
gateway passes on frames that referenced a frame SRT gave up on: FFmpeg flags none of them (probe, typical480
field-starlink: 516 smeared of 1329, `is_corrupt` 0, `decode_error_flags` 0). New rule in the PyAV reader (NEW
setting `rtsp_gap_hold`, on): a non-key frame more than 1.5 usual frame steps after the previous one means a
missing frame: hold the picture to the next key frame (the probe: all 516 caught, 10 clean frames held).

| camera | link | mode | p50 ms | p95 ms | max ms | frozen s | longest s | smeared | shown | reopens |
|---|---|---|---|---|---|---|---|---|---|---|
| weak | none | srt | 601 | 624 | 644 | 0.0 | 0.0 | 0 | 523 | 0 |
| weak | none | pyav-udp | 102 | 120 | 135 | 0.0 | 0.0 | 0 | 524 | 0 |
| weak | none | pyav-tcp | 101 | 108 | 131 | 0.0 | 0.0 | 0 | 523 | 0 |
| weak | field-starlink | srt | 665 | 688 | 987 | 7.5 | 2.8 | 0 | 420 | 0 |
| weak | field-starlink | pyav-udp | 196 | 251 | 378 | 33.4 | 5.5 | 0 | 102 | 0 |
| weak | field-starlink | pyav-tcp | 181 | 387 | 558 | 4.5 | 3.3 | 0 | 363 | 0 |
| weak | lte-bad | srt | 775 | 799 | 1121 | 10.5 | 4.4 | 0 | 384 | 1 |
| weak | lte-bad | pyav-udp | 241 | 305 | 797 | 10.6 | 2.1 | 0 | 378 | 0 |
| weak | lte-bad | pyav-tcp | 222 | 295 | 757 | 15.7 | 7.4 | 0 | 304 | 2 |
| weak | relay-tcp-like | srt | 657 | 904 | 1529 | 4.4 | 2.0 | 0 | 458 | 0 |
| weak | relay-tcp-like | pyav-udp | 175 | 931 | 1673 | 4.3 | 1.6 | 0 | 470 | 0 |
| weak | relay-tcp-like | pyav-tcp | 172 | 185 | 241 | 11.3 | 2.7 | 0 | 389 | 0 |
| typical480 | none | srt | 507 | 515 | 529 | 0.0 | 0.0 | 0 | 1048 | 0 |
| typical480 | none | pyav-udp | 61 | 70 | 107 | 0.0 | 0.0 | 0 | 1058 | 0 |
| typical480 | none | pyav-tcp | 61 | 70 | 102 | 0.0 | 0.0 | 0 | 1070 | 0 |
| typical480 | field-starlink | srt | 548 | 558 | 672 | 15.0 | 7.7 | 0 | 713 | 0 |
| typical480 | field-starlink | pyav-udp | - | - | - | 0.0 | 0.0 | 0 | 0 | 3 |
| typical480 | field-starlink | pyav-tcp | 198 | 385 | 673 | 22.9 | 7.7 | 0 | 289 | 1 |
| typical480 | lte-bad | srt | 735 | 745 | 906 | 13.9 | 5.3 | 0 | 744 | 1 |
| typical480 | lte-bad | pyav-udp | 192 | 262 | 288 | 32.3 | 8.8 | 0 | 125 | 0 |
| typical480 | lte-bad | pyav-tcp | 214 | 461 | 584 | 32.8 | 16.1 | 0 | 154 | 3 |
| typical480 | relay-tcp-like | srt | 581 | 946 | 1452 | 3.6 | 2.0 | 0 | 989 | 0 |
| typical480 | relay-tcp-like | pyav-udp | 132 | 1289 | 1633 | 4.1 | 1.5 | 0 | 1009 | 0 |
| typical480 | relay-tcp-like | pyav-tcp | 130 | 147 | 424 | 13.4 | 3.6 | 0 | 760 | 0 |

SRT rows: with `rtsp_gap_hold`; RTSP rows: the same code without it (run before the rule). Before the rule the
SRT rows showed smeared frames: weak 23-26 per lossy cell, typical480 386 (field-starlink) and 122 (lte-bad);
frozen time then 1.8 / 12.1 s (typical480 field-starlink / lte-bad), now 15.0 / 13.9 s: the picture waits for
the next key frame (GOP 2-4 s) instead of smearing. RTSP control cells with the rule on (weak and typical480 ×
field-starlink and relay-tcp-like × UDP/TCP): frozen time within run-to-run noise (e.g. weak field-starlink TCP
4.5 → 5.8 s, typical480 field-starlink TCP 22.9 → 14.6 s), smeared 0 throughout.

Reading the table: SRT adds its latency window (≈ 400 ms here, p50 500-780 ms vs 60-240 ms for RTSP) and in
return recovers what RTSP-UDP cannot: on field-starlink typical480 RTSP-UDP showed no frame at all (a 2-4 s GOP
never arrives whole at 5-18 % loss), SRT 713 frames; on weak field-starlink frozen 7.5 s vs 33.4 s (UDP). TCP
stays the lowest delay on these profiles when the path has no long stalls. SRT does not depend on the camera's
RTSP-over-UDP or on an MTU-safe path for TCP; it needs a board on the robot to run the relay.

## Control on a very bad link (S7 C1-C5)

### C1: LOST means silence, not an old HEARTBEAT

The 2026-12-15 rides (bucefal_try2 / try3 records) had 6 LOST episodes; in each the robot's other messages kept
coming (longest silence during LOST 1.02 s; anywhere 1.66 s / 1.11 s): only HEARTBEATs were lost. LOST now needs
`lost_after_s` (3 s) with no message at all; an old HEARTBEAT with live telemetry is DEGRADED. Replay
(`tests/data/ride_2026-12-15_link.csv`, `tests/test_link_silence_c1.py`): 6 LOST -> 0; a real 4 s silence -> LOST.

### C2: why bucefal2 disarmed itself twice (ArduRover 4.6.2 source + SITL replica)

bucefal2: FS_THR_ENABLE 1, FS_ACTION 5, FS_TIMEOUT 1.5, FS_GCS_ENABLE 0, RC_OVERRIDE_TIME 3, no RC receiver
frames while driving (MANUAL_CONTROL only). In Rover 4.6.2 (`Rover/radio.cpp`, `failsafe.cpp`):

1. no RC input and no new MANUAL_CONTROL / RC override for 0.5 s (fixed) -> the radio failsafe condition;
2. after FS_TIMEOUT (1.5 s) more -> «Radio Failsafe», overrides cleared, FS_ACTION;
3. FS_ACTION 5 = Terminate = disarm -> «Throttle disarmed» in the same millisecond.

The GCS failsafe is off (FS_GCS_ENABLE 0), so our HEARTBEAT played no part. What stopped our commands: after a
short LOST and reconnect the parameter re-read timed out, the config became «мотори: не знайдено» and teleop stopped
sending while the robot was armed (try2 t=168.0 s, 2.7 s without commands, disarm 2.3 s after the config line;
try3 3.4 s). C3 keeps the configuration of the same board, so sending goes on.

SITL replica (`tools/sim/terminate_failsafe.parm` + `ardupilot_rover_no_receiver.parm`, SITL 4.7.3,
`failsafe_probe`, driving at 1.3 m/s):

| Case | Autopilot texts (s from the last command) | Result |
|---|---|---|
| FS_ACTION 5, teleop stops sending (unplug) | 2.569 Radio Failsafe, 2.570 Throttle disarmed | disarmed |
| FS_ACTION 5, link cut 1.76 s | none | drives on 0.079 s after the link is back |
| FS_ACTION 5, link cut 2.84 s | 2.569 Radio Failsafe, 2.570 Throttle disarmed | disarmed |
| FS_ACTION 0, teleop stops sending (unplug) | 2.547 Radio Failsafe | outputs neutral 0.79 s after the unplug, armed, resume 0.074 s |

So with FS_ACTION 5 any silence of our commands longer than ≈ 2-2.5 s disarms; with FS_ACTION 0 (or Hold) the
robot stops (RC_OVERRIDE_TIME / our neutral) and stays armed. `robot_audit` says this for any robot's params
(«DISARM через ≈ X с (FS_ACTION 5 Terminate …)», the 4.6 / 4.7 timing, GCS failsafe when enabled) and proposes
FS_ACTION 0, written only after «так». Our GCS HEARTBEAT rate is `--gcs-heartbeat-hz` (2 Hz). The field-starlink
bench for C2 was not run: the probe's relay has no profile replay; the cut / unplug cases above bound it.

### C3-C5

- C3: same board uid after a reconnect keeps the cached configuration and audit; the re-read retries in the
  background; streams are re-requested only where the measured rate dropped (test: 0 SET_MESSAGE_INTERVAL commands instead of 4 when the rates held).
- C4: SERVO_OUTPUT_RAW at `--servo-rate-hz` (5 Hz) -> `servo_out` / `servo_age_ms` in `--record`; «затримка стік
  → вихід мотора» in the exit summary and the readiness block; `pixi run ride_report` reads record + journal.
- C5: ARM / DISARM sent by us are «нашою командою» whether the HEARTBEAT or the ACK comes first (the 2026-12-15
  journal had 3 of ours marked «змінено не нами»); `--dscp-ef` marks MAVLink packets DSCP EF.

## PX4 rover SITL: pending

PX4 SITL runs on Linux only (WSL2 or Docker). Neither is installed on this machine, and installing
them was declined for now (2026-12-06), so PX4 is not set up and not checked. To be done when
WSL2 or Docker is available: pick the differential-rover target of the PX4 version used, run it
headless, check Windows ↔ WSL2 networking (NAT vs mirrored, UDP and TCP), and if PX4 ignores
MANUAL_CONTROL, set `COM_RC_IN_MODE` (or its current equivalent) in the start script, not in the client.

## One-time setup (для користувача)

1. Встановити pymavlink у pixi-середовище (вже зроблено на цій машині):
   `bgslibrary\.pixi\envs\default\python.exe -m pip install pymavlink==2.4.50`.
   Увага: `pixi install` / `pixi update` у `bgslibrary` може прибрати пакети, поставлені через pip;
   тоді повторити цю команду.
2. Отримати Rover SITL одним зі способів:
   - Mission Planner → Simulation → Rover → Stable (він сам завантажить файли в
     `Documents\Mission Planner\sitl`), або
   - завантажити файли зі списку вище з `https://firmware.ardupilot.org/Tools/MissionPlanner/sitl/RoverStable/`
     у ту саму папку (так зроблено на цій машині 2026-12-06).
3. Запустити `tools\sim\run_ardupilot_rover.bat`. Якщо Windows Firewall запитає дозвіл для
   `ArduRover.elf`, дозволити для приватних мереж (для 127.0.0.1 він не потрібен, потрібен для
   доступу з іншої машини, наприклад через Tailscale).
4. Перевірити Mission Planner як еталонну GCS (вручну):
   1. праворуч угорі вибрати **TCP**, натиснути **Connect**, хост `127.0.0.1`, порт `5760`;
   2. дочекатися завантаження параметрів; у Flight Data → Actions вибрати режим **MANUAL**,
      натиснути **Arm/Disarm** (перші ~20–30 с після старту SITL arm може бути відхилено
      pre-arm перевірками: GPS/EKF ще не готові);
   3. поїхати: або джойстик (Setup → Optional Hardware → Joystick, пізніше для TX12), або
      режим **GUIDED** і на карті правою кнопкою **Fly To Here**: ровер має поїхати до точки;
   4. не закривати з'єднання Mission Planner на 5760, поки потрібен SITL (див. таблицю портів).
5. Паралельно з Mission Planner запустити перевірку нашого клієнта на порту 5762:
   `bgslibrary\.pixi\envs\default\python.exe -m tools.sim_smoke tcp:127.0.0.1:5762`.

## S17: many robots at once: `tools/sim/robot_net.py`

`python -m tools.sim.robot_net` runs robots with one address each (127.A.B.N, no administrator rights) and one sysid for all:
boards that wait for us, send by themselves, answer from another address, dial us over TCP, hide two autopilots behind one
address, answer no TIMESYNC and so on, with other robots and noise around them. It counts what every other robot received
from us by type; the number has to be 0. Our side is bound to 127.0.0.1, because Windows does not allow 0.0.0.0:P next to
127.0.0.10:P. Numbers: `docs/s17_progress.md`.

`python -m tools.sim.robot_soak soak|switch|fuzz|load` are long runs over it: random sequences (a printed seed repeats one), switches
between two profiles, broken packets while driving, 20 talking robots. `python -m tools.sim.sitl_net` starts `ArduRover.elf` three times
with sysid 1, each behind its own board, and drives them one after the other: ARM, wheels, DISARM; the other two must not notice.
The clock of SITL on a busy PC stops and catches up by up to 0.2 s; the program takes that for one robot.

## S9: визначення підключення і схема з параметрів на SITL (2026-12-19)

> Стан до S17. Тепер кадри з чужої адреси нікого не вибирають, а випадок (2) лишається без робота.


SITL-копія robot1 (`SITL_CONTRACT=0`, `SITL_EXTRA_PARM=tools\sim\robot1_replica.parm`, `--wipe`), потім
`python -m tools.sim.detect_check`: (1) «127.0.0.1 5762» → `tcp_client`, 1 мс RTT, 3,0 с; (2) релей читає SITL на TCP
5763 і штовхає кадри UDP на 14550 з 127.0.0.1, введено «127.0.0.2 5999» → `udp_listen 0.0.0.0 14550` з поясненням
«дані приходять не з введеної адреси…», 2,9 с; (3) схема з параметрів → direct RC3/RC1, впевненість середня. Потім
`robot_setup tcp_client 127.0.0.1 5762 --from-params` + «так» зберіг direct RC3/RC1 (з параметрів, не перевірено), і
`python -m tools.sim.teleop_drive --rc-mapping-from <папка>` проїхав з нею: RC3 1689 → вихід 2 +189 мкс. Фізика
rover-skid читає виходи 1 і 3, тож швидкість копії мала (0,14 м/с) — це обмеження копії, не схеми.
Серійний міст через pty (Linux) — лише тест `tests/test_serial_s9.py` (на Windows пропускається); не запускався.
