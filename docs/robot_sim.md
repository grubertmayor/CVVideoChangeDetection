# Robot simulation bench

Every robot-control stage is checked against three robots that speak MAVLink 2:

| Robot | Where it runs | Connection string from Windows |
|-------|---------------|--------------------------------|
| `tools/fake_robot.py` (Generic profile, reference) | Windows, pixi env | `udpout:127.0.0.1:14560` (default `--listen udp:14560`) |
| ArduPilot Rover SITL 4.7.3 stable, skid steer | Windows, Cygwin build from Mission Planner | `tcp:127.0.0.1:5762` |
| PX4 rover SITL | **pending**: needs WSL2 or Docker, not installed (see below) | – |

The contract the client relies on: `docs/robot_contract.md`. The automated check of any of them:
`python -m tools.sim_smoke <connection>`.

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
- `tools\sim\ardupilot_rover_contract.parm`: `RC_OVERRIDE_TIME 0.7` (robot contract item 5:
  stop when MANUAL_CONTROL is missing for 0.5–1 s; ArduPilot's default is 3 s).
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

Both clients use system id 255 (ArduPilot accepts MANUAL_CONTROL only from its GCS id: parameter
`MAV_GCS_SYSID` in 4.7.3, `SYSID_MYGCS` in older versions; 255 by default).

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
| Stop after MANUAL_CONTROL ends | HOLD + "Failsafe: control timeout"; stopped 0.91 s after the last packet (0.7 s timeout + braking, 5 Hz position) | stays in MANUAL, no STATUSTEXT; outputs neutral after 1.16 s (`RC_OVERRIDE_TIME` 0.7, then the throttle ramp), stopped after 2.06–2.57 s from 1.8 m/s (default `RC_OVERRIDE_TIME` 3 s: 4.23 s) | pending |
| GCS failsafe | 3 s without GCS HEARTBEAT → HOLD | `FS_GCS_ENABLE` 0 (off) by default; `FS_THR_ENABLE` 1, `FS_ACTION` 2, `FS_TIMEOUT` 1.5 s | pending |

The mapping is found by experiment: neutral first (all zeros; if that moves, `z` = 500, the 0..1000
style), then each field ±500 from neutral for 1.5 s, measuring forward displacement and the heading
change summed over every ATTITUDE (a pivot turns more than 180° in 1.5 s on ArduPilot SITL, so
end-minus-start would fold it back).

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
