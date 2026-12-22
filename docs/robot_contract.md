# Minimal robot contract (MAVLink)

The Frameguard teleoperation client supports any robot that meets this contract: ArduPilot Rover,
PX4 rover, or custom firmware. `tools/fake_robot.py` is the reference implementation (Generic
profile); `tools/sim_smoke.py` checks a real robot or simulator against it.

A robot that the client must support:

1. Sends `HEARTBEAT` at 1 Hz.
2. Accepts `MANUAL_CONTROL` and turns it into throttle and steering.
3. Accepts `COMMAND_LONG` `MAV_CMD_COMPONENT_ARM_DISARM` and answers `COMMAND_ACK`. DISARM is the
   operator's stop (S4.6.3): the client always sends it with param2 = 21196 (MAVLink's force magic), also
   while the robot moves. The robot must DISARM on it at any speed (outputs to neutral at once) and must not
   reject the command because of that param2.
4. Sends `SYS_STATUS` (battery voltage) and at least one of `ATTITUDE` / `SCALED_IMU` / `RAW_IMU` /
   `HIGHRES_IMU`.
5. Stops (motors neutral) when `MANUAL_CONTROL` has not arrived for longer than its timeout (0.5–1 s),
   **without disarming and without changing mode**, for as long as the loss lasts; obeys `MANUAL_CONTROL`
   again as soon as it arrives (S5, user decisions 1–3). Losing the GCS `HEARTBEAT` changes nothing.
   The client does nothing special: teleop keeps sending the current sticks through the loss (whatever gets
   through when the link is back is obeyed at once), so keeping the sticks centred while the link is down is
   the operator's responsibility (until S5.5 this line wrongly said that nothing is sent).
   ArduPilot Rover: `RC_FS_TIMEOUT` / `RC_OVERRIDE_TIME` 0.7, `FS_THR_ENABLE` 1, `FS_ACTION` 0,
   `FS_GCS_ENABLE` 0; with an RC receiver the override falls back to its sticks (docs/robot_params.md).
   Measured (S5.4, `tools/sim/failsafe_probe.py`; docs/robot_sim.md "Link loss: stop only"): SITL neutral
   1.4 s and stopped 2.0 s after the last command, ARMED MANUAL through 300 s, moving again 0.14–0.23 s
   after the link is back; fake_robot neutral 0.73 s.
6. Battery: warnings only, no automatic action (no HOLD, RTL or DISARM on a low or critical battery). The
   client journals and shows the warning (S5.3); the robot's own battery `STATUSTEXT` is journaled as is.

MAVLink 2 framing. The client is system 255, component 25 (`MAV_COMP_ID_USER1`), both configurable
(`--gcs-sysid`, `--gcs-compid` in the tools): ArduPilot accepts manual control only from its GCS
system id (`MAV_GCS_SYSID` in Rover 4.7, `SYSID_MYGCS` before; default 255), whatever the component.
Component 25 rather than Mission Planner's 190, so that two GCS on one robot tell each other's
packets apart (docs/robot_sim.md, "Two GCS on one autopilot").

## Robots outside the contract: RC_CHANNELS_OVERRIDE (S6.7)

A robot "as it is" may not meet items 2 and 5: an ArduPilot board whose motor outputs are RC pass-through
(`SERVOn_FUNCTION` RCIN1..16 = 51..66, RCIN1Scaled..16Scaled = 140..155, RCPassThru = 1) ignores the throttle and
steering that MANUAL_CONTROL sets. After CONNECTED the client reads the robot's parameters
(`robot/vehicle_config.py`, PARAM_REQUEST_READ, never blocking control) and picks the method
(`--control auto`, default):

| Motor outputs found | Method | ARM |
|---|---|---|
| rover functions (ThrottleLeft/Right 73/74, Throttle 70 + GroundSteering 26) | MANUAL_CONTROL (this contract) | the autopilot's |
| RC pass-through channels | RC_CHANNELS_OVERRIDE on those channels only, mapping per robot (`rc_mapping.json`) | a software gate: the autopilot is not armed, unless a safety switch can block the outputs while disarmed (`BRD_SAFETY_DEFLT` 1 or `BRD_SAFETYOPTION` bit 3) |
| none | blocked until the stand test (`pixi run robot_setup`) or `--control` | – |
| parameters not readable (PX4, Generic, custom firmware) | MANUAL_CONTROL (this contract); link-loss audit «невідомо» | the autopilot's |

RC_CHANNELS_OVERRIDE semantics (ArduPilot 4.7.3 `GCS_MAVLINK::handle_rc_channels_override`): channels 1–8:
`UINT16_MAX` (65535) = leave the channel alone, `0` = release it to the receiver; channels 9–18: `0` and
`UINT16_MAX` = leave alone, `UINT16_MAX - 1` = release. The client sets only its own channels and sends 65535 / 0
for every other one, so the mode switch, an arm switch or a camera channel are never touched. It never sends a
release: with no receiver a released channel keeps its last value (measured, docs/robot_sim.md, "RC override on
any robot"). DISARM, Space and quit send the channels' trim and keep sending it. Only the GCS sysid
(`MAV_GCS_SYSID`, 255) is accepted; the override expires after `RC_OVERRIDE_TIME` (stock 3 s, -1 never, 0 overrides
disabled).

The link-loss behaviour of such a robot is whatever its parameters say. The client journals it at connect
(«При обриві зв'язку робот триматиме останню команду ≈ N с, потім …»), marks more than 1.5 s, a mode change or
"without limit" КРИТИЧНО, and offers the minimal parameter fix on `P` (written only after the operator types «так»;
docs/robot_params.md).

## Recommended for custom firmware: apply only fresh MANUAL_CONTROL (S6.2)

MANUAL_CONTROL has no timestamp. On a link that reorders packets an older one, applied after a newer one, sets the
sticks back for one period (measured: docs/robot_sim.md, "Stale and reordered MANUAL_CONTROL"). Recommended, not
required: keep per sender (sysid, compid) the MAVLink `seq` (0–255, wraps) and the time of the last MANUAL_CONTROL
applied; reject one whose `seq` is the same or behind (`(seq - last) mod 256` is 0 or ≥ 128) unless the sender has
been silent longer than the control timeout (then it may have restarted: take it). `fake_robot --fresh-only` does
exactly this. Do not use the time of arrival or a field of the message: there is none.

## Generic axis convention (custom firmware only)

| MANUAL_CONTROL field | meaning  | range                                   |
|----------------------|----------|-----------------------------------------|
| `x`                  | throttle | -1000 full reverse … 0 stop … +1000 full forward |
| `y`                  | steering | -1000 full left … 0 straight … +1000 full right  |
| `z`, `r`             | unused   | send 0                                  |
| `buttons`            | unused   | send 0                                  |

Steering +1000 at zero throttle turns the robot in place to the right (clockwise seen from above;
NED yaw grows). ArduPilot and PX4 use their own conventions: see `docs/robot_sim.md`.

## What fake_robot adds (reference behaviour, not required of other robots)

| Item | fake_robot |
|------|-----------|
| Identity | sysid 1, compid 1, `MAV_TYPE_GROUND_ROVER`, `MAV_AUTOPILOT_GENERIC` |
| Modes (`HEARTBEAT.custom_mode`) | 0 = MANUAL, 1 = HOLD, 2 = GUIDED (only with `--initial-speed`: starts armed, driving straight on); `MAV_CMD_DO_SET_MODE` (param2) or `SET_MODE` switches |
| Armed flag | `MAV_MODE_FLAG_SAFETY_ARMED` in `base_mode` |
| ARM prerequisite | last `MANUAL_CONTROL.x` within the control timeout is in -50..50; else `MAV_RESULT_DENIED` and `STATUSTEXT` "Arm denied: throttle not neutral" |
| Pre-arm delay | `--prearm-seconds N`: ARM denied with "PreArm: initialising (N s left)" for N s after start (default 0), like an autopilot whose checks are not ready |
| Unknown command | `MAV_RESULT_UNSUPPORTED` |
| Telemetry, default rates | `HEARTBEAT` 1 Hz, `SYS_STATUS` 1 Hz (3S battery), `ATTITUDE` 10 Hz, the IMU message 5 Hz (`--imu scaled` = `SCALED_IMU` mG/mrad/s, `highres` = `HIGHRES_IMU` SI, `raw` = `RAW_IMU` mG/mrad/s), `LOCAL_POSITION_NED` 5 Hz |
| On request only | `BATTERY_STATUS` (id 0, `--cells` per-cell voltages, default 3; `--battery-pack-only`: voltages[0] = pack as ArduPilot; `--no-battery-status`: none), `VFR_HUD`, `SYSTEM_TIME`; `--rate NAME=HZ` sets any initial rate |
| Test options | `--battery-unknown` (UINT16_MAX / -1 battery values), `--stop-message NAME:S` (one message stops after S s), `--reboot-at S` (boot clock restarts, rates back to the defaults), `--reject-message-interval` (SET_MESSAGE_INTERVAL → UNSUPPORTED) |
| Rate control | `MAV_CMD_SET_MESSAGE_INTERVAL` (param2 µs, 0 = default, -1 = off; a message the robot does not have → DENIED), `REQUEST_DATA_STREAM` (RAW_SENSORS → the IMU message, EXTENDED_STATUS → SYS_STATUS, BATTERY_STATUS, SYSTEM_TIME, POSITION → LOCAL_POSITION_NED, EXTRA1 → ATTITUDE, EXTRA2 → VFR_HUD, ALL), `MAV_CMD_REQUEST_MESSAGE` |
| Control timeout (item 5) | armed in MANUAL and no `MANUAL_CONTROL` for `--control-timeout` (0.7 s) → outputs 0, still ARMED in MANUAL however long it lasts, HEARTBEAT `system_status` CRITICAL, one `STATUSTEXT` (WARNING) "Control timeout: motors neutral" per loss; the next `MANUAL_CONTROL` is obeyed at once |
| GCS `HEARTBEAT` lost | nothing (no GCS failsafe, as ArduPilot with `FS_GCS_ENABLE` 0); `--gcs-timeout` removed in S5.2 |
| `--hold-after-arm S` | test option: HOLD by itself S s after each ARM, `STATUSTEXT` "Test: HOLD S s after ARM" (a mode-changing autopilot failsafe or another GCS, for the client's "змінено не нами") |
| TIMESYNC | a request (`tc1` = 0) is answered with the robot's clock and the request's `ts1`, through the link impairment (the client's RTT probe); `--no-timesync` turns it off |
| Leaving HOLD | only by an explicit mode change to MANUAL; the robot stays armed |
| `--outputs passthrough\|rover` (S6.7.7) | an ArduPilot-like robot: HEARTBEAT `MAV_AUTOPILOT_ARDUPILOTMEGA` (modes MANUAL 0, HOLD 4, GUIDED 15; MANUAL_CONTROL z = throttle), AUTOPILOT_VERSION 4.7.3, stock ArduRover values of the parameters the client reads (PARAM_REQUEST_READ / PARAM_SET with the echo, unknown names PARAM_ERROR), no receiver. `passthrough`: RCIN1 on output 1 (left), RCIN3 on output 3 (right); RC_CHANNELS_OVERRIDE drives them also disarmed and in any mode; on a loss the last value is held without limit (stock); RCINnScaled with its `SERVO_RC_FS_MSK` bit goes to trim `RC_FS_TIMEOUT` after the last override. `rover`: ThrottleLeft/Right, MANUAL_CONTROL needs ARM; on a loss after `RC_FS_TIMEOUT` → HOLD ("Radio Failsafe", stock `FS_ACTION` 2) or neutral (`FS_ACTION` 0). `--param NAME=VALUE` changes one value |
| `--prearm-fail "A;B"` (S6.7.7) | ARM refused (`MAV_RESULT_FAILED`) with `STATUSTEXT` "PreArm: A", "PreArm: B"; a forced ARM (param2 21196) is accepted |
| Battery | 3S, resting voltage from `--battery-start-v` (12.6 V) down at `--battery-drain` V/s (floor 10.5 V), sag 0.8 V at full throttle; remaining % from the resting voltage (S5.3; it followed the sag before); no battery action |
