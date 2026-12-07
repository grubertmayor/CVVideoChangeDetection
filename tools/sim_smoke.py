"""Automated check of a MAVLink robot or simulator against docs/robot_contract.md.

    python -m tools.sim_smoke tcp:127.0.0.1:5762             # ArduPilot Rover SITL (SERIAL1)
    python -m tools.sim_smoke udpout:127.0.0.1:14560         # tools/fake_robot.py (UDP server)
    python -m tools.sim_smoke udpin:0.0.0.0:14550            # a robot that pushes to us

Steps (a GCS HEARTBEAT goes out at 1 Hz throughout):
 1. waits for the vehicle HEARTBEAT; prints autopilot, type, sysid/compid, mode, armed;
 2. requests SYS_STATUS 1 Hz, ATTITUDE 10 Hz, an IMU message 5 Hz and a position message 5 Hz
    (SET_MESSAGE_INTERVAL, fallback REQUEST_DATA_STREAM) and measures the rate of every message
    type for --seconds;
 3. switches to the autopilot's manual mode and ARMs (retrying while pre-arm checks fail), with
    neutral MANUAL_CONTROL streamed at 25 Hz from here on;
 4. finds the MANUAL_CONTROL axis mapping by experiment: each field (x, y, z, r) is pushed up
    and down from neutral and the motion and turn are measured;
 5. drives forward, reverse, left, right (--step-seconds each, neutral between) with that
    mapping and records speed / heading / position changes;
 6. stops sending MANUAL_CONTROL while driving forward and measures how long the vehicle takes
    to stop by itself (contract item 5), then DISARMs.
The mapping (4) is found before the drive (5), because the drive needs it.

Exit codes: 0 ok, 2 no heartbeat, 3 ARM failed, 4 no axis mapping, 5 no motion in the drive,
6 bad arguments or connection.
"""
import argparse
import logging
import math
import sys
import time

if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from tools.gcs_link import GCS_COMPID, GCS_SYSID, AckTimeout, GcsLink
from tools.mavlink_v2 import mavlink

EXIT_OK, EXIT_NO_HEARTBEAT, EXIT_ARM, EXIT_MAPPING, EXIT_NO_MOTION, EXIT_SETUP = 0, 2, 3, 4, 5, 6

AXES = ('x', 'y', 'z', 'r')
PROBE_AMPLITUDE = 500
MOVE_M = 0.1             # a probe that moves less than this did not move the vehicle
TURN_DEG = 5.0           # a probe that turns less than this did not turn it
STOPPED_MPS = 0.05

IMU_MESSAGES = ('SCALED_IMU', 'RAW_IMU', 'HIGHRES_IMU', 'SCALED_IMU2')
POSITION_MESSAGES = ('LOCAL_POSITION_NED', 'GLOBAL_POSITION_INT')
# REQUEST_DATA_STREAM fallback: message -> stream (ArduPilot grouping)
DATA_STREAM_OF = {
    'SYS_STATUS': mavlink.MAV_DATA_STREAM_EXTENDED_STATUS,
    'ATTITUDE': mavlink.MAV_DATA_STREAM_EXTRA1,
    'SCALED_IMU': mavlink.MAV_DATA_STREAM_RAW_SENSORS,
    'RAW_IMU': mavlink.MAV_DATA_STREAM_RAW_SENSORS,
    'SCALED_IMU2': mavlink.MAV_DATA_STREAM_RAW_SENSORS,
    'HIGHRES_IMU': mavlink.MAV_DATA_STREAM_RAW_SENSORS,
    'LOCAL_POSITION_NED': mavlink.MAV_DATA_STREAM_POSITION,
    'GLOBAL_POSITION_INT': mavlink.MAV_DATA_STREAM_POSITION,
    'SERVO_OUTPUT_RAW': mavlink.MAV_DATA_STREAM_RC_CHANNELS,
}

ROVER_MODES = {0: 'MANUAL', 1: 'ACRO', 3: 'STEERING', 4: 'HOLD', 5: 'LOITER', 6: 'FOLLOW', 7: 'SIMPLE',
               8: 'DOCK', 9: 'CIRCLE', 10: 'AUTO', 11: 'RTL', 12: 'SMART_RTL', 15: 'GUIDED',
               16: 'INITIALISING'}
PX4_MAIN = {1: 'MANUAL', 2: 'ALTCTL', 3: 'POSCTL', 4: 'AUTO', 5: 'ACRO', 6: 'OFFBOARD', 7: 'STABILIZED'}
PX4_AUTO_SUB = {2: 'TAKEOFF', 3: 'LOITER', 4: 'MISSION', 5: 'RTL', 6: 'LAND'}


def px4_mode(main, sub=0):
    return (main << 16) | (sub << 24)


class Profile:
    """Per-autopilot mode numbers and how to set them."""

    def __init__(self, name, manual, hold, mode_names):
        self.name, self.manual, self.hold, self._names = name, manual, hold, mode_names

    def mode_name(self, custom_mode):
        return self._names(custom_mode)

    def set_mode_params(self, custom_mode):
        """param1.. of MAV_CMD_DO_SET_MODE."""
        if self.name == 'PX4':
            return (mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, (custom_mode >> 16) & 0xFF,
                    (custom_mode >> 24) & 0xFF)
        return (mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, custom_mode)


def _px4_name(custom_mode):
    main, sub = (custom_mode >> 16) & 0xFF, (custom_mode >> 24) & 0xFF
    name = PX4_MAIN.get(main, 'main{}'.format(main))
    return name + ('.' + PX4_AUTO_SUB.get(sub, str(sub)) if main == 4 else '')


PROFILES = {
    mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA: Profile('ArduPilot', 0, 4, lambda m: ROVER_MODES.get(m, str(m))),
    mavlink.MAV_AUTOPILOT_PX4: Profile('PX4', px4_mode(1), px4_mode(4, 3), _px4_name),
    mavlink.MAV_AUTOPILOT_GENERIC: Profile('Generic', 0, 1, lambda m: {0: 'MANUAL', 1: 'HOLD'}.get(m, str(m))),
}


def servo_values(msg):
    return [getattr(msg, 'servo{}_raw'.format(i)) for i in range(1, 9)]


def enum_name(enum, value):
    entry = mavlink.enums[enum].get(value)
    return entry.name if entry else str(value)


class SmokeFailure(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Telemetry:
    """Vehicle pose from the newest messages: yaw (ATTITUDE), position and velocity
    (LOCAL_POSITION_NED, else GLOBAL_POSITION_INT converted to metres around the first fix)."""

    def __init__(self, link, src):
        self.link, self.src = link, src
        self._origin = None

    def pose(self):
        """(north_m, east_m, yaw_rad, vn, ve) or None while the telemetry is missing."""
        att = self._latest('ATTITUDE')
        if att is None:
            return None
        local = self._latest('LOCAL_POSITION_NED')
        if local is not None:
            return local.x, local.y, att.yaw, local.vx, local.vy
        glob = self._latest('GLOBAL_POSITION_INT')
        if glob is None:
            return None
        lat, lon = glob.lat * 1e-7, glob.lon * 1e-7
        if self._origin is None:
            self._origin = (lat, lon)
        north = math.radians(lat - self._origin[0]) * 6371000.0
        east = math.radians(lon - self._origin[1]) * 6371000.0 * math.cos(math.radians(lat))
        return north, east, att.yaw, glob.vx / 100.0, glob.vy / 100.0

    def speed(self):
        pose = self.pose()
        return math.hypot(pose[3], pose[4]) if pose else None

    def _latest(self, mtype):
        return self.link.latest(mtype, src=self.src)


class Smoke:
    def __init__(self, args, out=print):
        self.args = args
        self.out = out
        self.link = None
        self.vehicle = None
        self.profile = None
        self.telemetry = None
        self.neutral = None
        self.mapping = None
        self.result = {}
        self.armed = False
        self.started = 0.0

    # -- helpers ------------------------------------------------------------------------------
    def control(self, values):
        self.link.manual_stream = tuple(int(v) for v in values) if values is not None else None

    def statustexts_since(self, t0):
        return [m.text for _t, m in self.link.since(t0, 'STATUSTEXT', src=self.vehicle)]

    def heartbeats(self, since=0):
        return [(t, m) for t, m in self.link.since(since, 'HEARTBEAT', src=self.vehicle)]

    def current_heartbeat(self):
        beats = self.heartbeats()
        return beats[-1][1] if beats else None

    def is_armed(self):
        hb = self.current_heartbeat()
        return bool(hb and hb.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)

    def wait_pose(self, timeout=3.0):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            pose = self.telemetry.pose()
            if pose is not None:
                return pose
            time.sleep(0.02)
        raise SmokeFailure(EXIT_NO_MOTION, 'no ATTITUDE + position telemetry to measure motion')

    def wait_stopped(self, timeout):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            speed = self.telemetry.speed()
            if speed is not None and speed < STOPPED_MPS:
                return True
            time.sleep(0.05)
        return False

    def measure(self, values, seconds):
        """Hold `values` for `seconds`, then neutral until stopped; (forward displacement m, heading change
        deg, displacement / seconds m/s, (dN, dE) m)."""
        start = self.wait_pose()
        t0 = self.link.now()
        self.control(values)
        time.sleep(seconds)
        self.control(self.neutral)
        # all the motion this command caused: on a slow link it starts and ends one round trip
        # late, so wait that long, then for the stop, before reading the end pose
        time.sleep(self.link.max_round_trip)
        self.wait_stopped(self.args.settle_timeout)
        end = self.wait_pose()
        self.check_still_driving()
        dn, de = end[0] - start[0], end[1] - start[1]
        forward = dn * math.cos(start[2]) + de * math.sin(start[2])
        return forward, self.turn_since(t0, start[2]), math.hypot(dn, de) / seconds, (dn, de)

    def check_still_driving(self):
        """A failsafe (mode change or disarm) during a measurement makes it meaningless: say so."""
        # only heartbeats sent after the ARM: on a slow link older ones still arrive for a round trip
        beats = self.heartbeats(since=self.started + self.link.max_round_trip)
        if not beats:
            return
        hb = beats[-1][1]
        armed = bool(hb.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
        if hb.custom_mode != self.profile.manual or not armed:
            texts = self.statustexts_since(self.started)
            raise SmokeFailure(EXIT_NO_MOTION, 'the vehicle left manual control during the test: mode {}, {}; '
                               'STATUSTEXT: {}'.format(self.profile.mode_name(hb.custom_mode),
                                                       'armed' if armed else 'DISARMED',
                                                       '; '.join(texts[-3:]) or 'none'))

    def turn_since(self, t0, yaw0):
        """Heading change in degrees from yaw0, summed over every ATTITUDE since t0, so a turn
        beyond 180 degrees is not folded back."""
        total, prev = 0.0, yaw0
        for _t, att in self.link.since(t0, 'ATTITUDE', src=self.vehicle):
            total += math.remainder(att.yaw - prev, 2 * math.pi)
            prev = att.yaw
        return math.degrees(total)

    def settle(self):
        self.control(self.neutral)
        time.sleep(0.2)
        self.wait_stopped(self.args.settle_timeout)

    # -- steps --------------------------------------------------------------------------------
    def step_heartbeat(self):
        self.out('== 1. HEARTBEAT')
        t0 = self.link.now()
        try:
            hb = self.link.wait('HEARTBEAT', lambda m: m.type != mavlink.MAV_TYPE_GCS
                                and m.autopilot != mavlink.MAV_AUTOPILOT_INVALID,
                                timeout=self.args.heartbeat_timeout, since=0)
        except AckTimeout:
            raise SmokeFailure(EXIT_NO_HEARTBEAT, 'no vehicle HEARTBEAT within {} s on {}'.format(
                self.args.heartbeat_timeout, self.args.connection))
        self.vehicle = (hb.get_srcSystem(), hb.get_srcComponent())
        self.link.target_system, self.link.target_component = self.vehicle
        self.profile = PROFILES.get(hb.autopilot, PROFILES[mavlink.MAV_AUTOPILOT_GENERIC])
        self.telemetry = Telemetry(self.link, self.vehicle)
        armed = bool(hb.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
        self.result.update(autopilot=enum_name('MAV_AUTOPILOT', hb.autopilot), type=enum_name('MAV_TYPE', hb.type),
                           sysid=self.vehicle[0], compid=self.vehicle[1], profile=self.profile.name)
        rows = [('autopilot', '{} (profile {})'.format(self.result['autopilot'], self.profile.name)),
                ('vehicle type', self.result['type']),
                ('sysid/compid', '{}/{}'.format(*self.vehicle)),
                ('mode', '{} ({})'.format(self.profile.mode_name(hb.custom_mode), hb.custom_mode)),
                ('armed', 'yes' if armed else 'no'),
                ('MAVLink', '2' if hb.get_msgbuf()[0] == mavlink.PROTOCOL_MARKER_V2 else '1'),
                ('first heartbeat after', '{:.2f} s'.format(self.link.now() - t0))]
        self.table(('item', 'value'), rows)

    def request_rate(self, name, hz):
        msg_id = getattr(mavlink, 'MAVLINK_MSG_ID_' + name)
        try:
            ack, _dt, _n = self.link.command_retry(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, 1e6 / hz,
                                                   timeout=self.args.ack_timeout)
            if ack.result == mavlink.MAV_RESULT_ACCEPTED:
                return 'SET_MESSAGE_INTERVAL'
            how = 'SET_MESSAGE_INTERVAL {}'.format(enum_name('MAV_RESULT', ack.result))
        except AckTimeout:
            how = 'SET_MESSAGE_INTERVAL no ACK'
        self.link.send(mavlink.MAVLink_request_data_stream_message(
            self.vehicle[0], self.vehicle[1], DATA_STREAM_OF[name], int(round(hz)), 1))
        return how + ', REQUEST_DATA_STREAM'

    def step_rates(self):
        self.out('== 2. Telemetry rates')
        time.sleep(1.5)                   # see which IMU / position messages the vehicle has
        seen = {m.get_type() for _t, m in self.link.since(0, src=self.vehicle)}
        imu = next((n for n in IMU_MESSAGES if n in seen), 'SCALED_IMU')
        position = next((n for n in POSITION_MESSAGES if n in seen), 'LOCAL_POSITION_NED')
        requests = [('SYS_STATUS', 1.0), ('ATTITUDE', 10.0), (imu, 5.0), (position, 5.0)]
        if position == 'LOCAL_POSITION_NED' and 'GLOBAL_POSITION_INT' in seen:
            requests.append(('GLOBAL_POSITION_INT', 5.0))
        how = {name: self.request_rate(name, hz) for name, hz in requests}
        requested = dict(requests)
        time.sleep(0.5)
        t0 = self.link.now()
        lost0, recv0 = self.link.seq_lost, self.link.seq_received
        time.sleep(self.args.seconds)
        counts = {}
        for _t, m in self.link.since(t0, src=self.vehicle):
            counts[m.get_type()] = counts.get(m.get_type(), 0) + 1
        rates = {name: n / self.args.seconds for name, n in counts.items()}
        lost, recv = self.link.seq_lost - lost0, self.link.seq_received - recv0
        self.result.update(rates=rates, imu=imu, position=position,
                           rate_window_loss=lost / (lost + recv) if lost + recv else 0.0)
        rows = []
        for name in sorted(rates, key=lambda n: (n not in requested, n)):
            want = requested.get(name)
            rows.append((name, '{:.1f}'.format(rates[name]), '{:.0f}'.format(want) if want else '',
                         how.get(name, '')))
        for name in requested:
            if name not in rates:
                rows.append((name, '0.0', '{:.0f}'.format(requested[name]), how[name]))
        self.table(('message', 'Hz', 'requested', 'how'), rows)
        missing = [n for n in ('HEARTBEAT', 'SYS_STATUS', 'ATTITUDE') if n not in rates]
        if missing:
            self.out('WARNING: contract messages not received: ' + ', '.join(missing))

    def step_arm(self):
        self.out('== 3. Manual mode and ARM')
        self.neutral = (0, 0, 0, 0)
        self.control(self.neutral)
        t0 = self.link.now()
        mode_params = self.profile.set_mode_params(self.profile.manual)
        try:
            ack, dt, _n = self.link.command_retry(mavlink.MAV_CMD_DO_SET_MODE, *mode_params,
                                                  timeout=self.args.ack_timeout)
            self.out('set mode {} ({}): {} in {:.2f} s'.format(
                self.profile.mode_name(self.profile.manual), self.profile.manual,
                enum_name('MAV_RESULT', ack.result), dt))
        except AckTimeout as exc:
            self.out('set mode: {}'.format(exc))
        deadline = self.link.now() + self.args.arm_timeout
        attempts = 0
        last_ack = None
        while self.link.now() < deadline:
            attempts += 1
            try:
                ack, dt, _n = self.link.command_retry(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1,
                                                      timeout=self.args.ack_timeout, attempts=1)
            except AckTimeout:
                continue
            last_ack = ack
            if ack.result == mavlink.MAV_RESULT_ACCEPTED:
                self.armed = True
                self.result.update(arm_result='ACCEPTED', arm_ack_s=dt, arm_attempts=attempts,
                                   arm_after_s=self.link.now() - t0)
                break
            time.sleep(self.args.arm_retry)
        texts = self.statustexts_since(t0)
        for text in dict.fromkeys(texts):
            self.out('  STATUSTEXT: ' + text)
        if not self.armed:
            result = enum_name('MAV_RESULT', last_ack.result) if last_ack else 'no COMMAND_ACK'
            self.result.update(arm_result=result, arm_attempts=attempts)
            raise SmokeFailure(EXIT_ARM, 'ARM failed after {} attempts in {} s: {}; {}'.format(
                attempts, self.args.arm_timeout, result, texts[-1] if texts else 'no STATUSTEXT'))
        self.out('ARM: ACCEPTED, ACK after {:.3f} s, attempt {}, {:.1f} s after the first'.format(
            self.result['arm_ack_s'], attempts, self.result['arm_after_s']))
        hb = self.current_heartbeat()
        self.result['manual_mode'] = hb.custom_mode if hb else None
        self.started = self.link.now()

    def probe(self, field, delta):
        values = list(self.neutral)
        i = AXES.index(field)
        values[i] = max(-1000, min(1000, values[i] + delta))
        forward, turn, _speed, _d = self.measure(values, self.args.probe_seconds)
        self.settle()
        return values[i], forward, turn

    def step_mapping(self):
        self.out('== 4. MANUAL_CONTROL axis mapping (experiment)')
        self.wait_pose()
        for candidate in ((0, 0, 0, 0), (0, 0, 500, 0)):
            self.neutral = candidate
            forward, turn, _s, _d = self.measure(candidate, self.args.probe_seconds)
            still = abs(forward) < MOVE_M and abs(turn) < TURN_DEG
            self.out('neutral candidate x,y,z,r={}: moved {:+.2f} m, turned {:+.1f} deg -> {}'.format(
                candidate, forward, turn, 'still' if still else 'moves'))
            self.settle()
            if still:
                break
        else:
            raise SmokeFailure(EXIT_MAPPING, 'no neutral MANUAL_CONTROL found (all zeros and z=500 both move)')
        rows = []
        response = {}
        for field in AXES:
            up = self.probe(field, PROBE_AMPLITUDE)
            down = self.probe(field, -PROBE_AMPLITUDE)
            response[field] = (up, down)
            rows.append((field, '{:+d}'.format(up[0]), '{:+.2f}'.format(up[1]), '{:+.1f}'.format(up[2]),
                         '{:+d}'.format(down[0]), '{:+.2f}'.format(down[1]), '{:+.1f}'.format(down[2])))
        self.table(('field', '+value', 'fwd m', 'turn deg', '-value', 'fwd m', 'turn deg'), rows)

        def move(f):
            return (response[f][0][1] - response[f][1][1]) / 2

        def turn_of(f):
            return (response[f][0][2] - response[f][1][2]) / 2

        throttle = max(AXES, key=lambda f: abs(move(f)))
        steering = max((f for f in AXES if f != throttle), key=lambda f: abs(turn_of(f)))
        if abs(move(throttle)) < MOVE_M:
            raise SmokeFailure(EXIT_MAPPING, 'no MANUAL_CONTROL field moves the vehicle')
        if abs(turn_of(steering)) < TURN_DEG:
            raise SmokeFailure(EXIT_MAPPING, 'no MANUAL_CONTROL field turns the vehicle')
        up, down = response[throttle]
        forward_sign = 1 if up[1] > 0 else -1
        reverse = (down[1] * forward_sign < -MOVE_M) if forward_sign > 0 else (up[1] < -MOVE_M)
        right_sign = 1 if response[steering][0][2] > 0 else -1
        neutral_value = self.neutral[AXES.index(throttle)]
        value_range = '0..1000 (neutral 500)' if neutral_value == 500 else '-1000..1000 (neutral 0)'
        self.mapping = dict(throttle=throttle, forward_sign=forward_sign, reverse=reverse, steering=steering,
                            right_sign=right_sign, throttle_range=value_range, neutral=self.neutral)
        self.result['mapping'] = self.mapping
        self.table(('role', 'field', 'direction', 'range'), [
            ('throttle', throttle, '{} = forward; reverse {}'.format('+' if forward_sign > 0 else '-',
                                                                     'yes' if reverse else 'NO'), value_range),
            ('steering', steering, '{} = right'.format('+' if right_sign > 0 else '-'),
             '-1000..1000 (neutral {})'.format(self.neutral[AXES.index(steering)])),
            ('unused', ', '.join(f for f in AXES if f not in (throttle, steering)), '', '')])

    def command_values(self, throttle=0.0, steering=0.0):
        """Controls for throttle/steering in -1..1 with the found mapping."""
        values = list(self.neutral)
        m = self.mapping
        values[AXES.index(m['throttle'])] += int(throttle * PROBE_AMPLITUDE * m['forward_sign'])
        values[AXES.index(m['steering'])] += int(steering * PROBE_AMPLITUDE * m['right_sign'])
        return [max(-1000, min(1000, v)) for v in values]

    def step_drive(self):
        self.out('== 5. Drive sequence ({} s each, neutral between)'.format(self.args.step_seconds))
        steps = [('forward', 1, 0), ('reverse', -1, 0), ('left turn', 0, -1), ('right turn', 0, 1)]
        rows = []
        drive = {}
        for name, thr, steer in steps:
            forward, turn, speed, (dn, de) = self.measure(self.command_values(thr, steer), self.args.step_seconds)
            self.settle()
            drive[name] = dict(forward_m=forward, turn_deg=turn, mean_speed=speed)
            rows.append((name, '{:+.2f}'.format(forward), '{:.2f}'.format(speed), '{:+.1f}'.format(turn),
                         '{:+.2f}/{:+.2f}'.format(dn, de)))
        self.table(('step', 'fwd m', 'mean m/s', 'heading deg', 'dN/dE m'), rows)
        self.result['drive'] = drive
        checks = {'forward': drive['forward']['forward_m'] > MOVE_M,
                  'reverse': drive['reverse']['forward_m'] < -MOVE_M or not self.mapping['reverse'],
                  'left turn': drive['left turn']['turn_deg'] < -TURN_DEG,
                  'right turn': drive['right turn']['turn_deg'] > TURN_DEG}
        self.result['drive_ok'] = all(checks.values())
        failed = [k for k, ok in checks.items() if not ok]
        if failed:
            raise SmokeFailure(EXIT_NO_MOTION, 'no expected motion in: ' + ', '.join(failed))

    def step_control_loss(self):
        self.out('== 6. Control loss: MANUAL_CONTROL stops while driving forward')
        # the motor outputs at neutral, when the vehicle reports them (ArduPilot SERVO_OUTPUT_RAW):
        # they tell "outputs back to neutral" apart from "rolled to a stop"
        servo_neutral = None
        if self.link.latest('SERVO_OUTPUT_RAW', src=self.vehicle) is not None:
            self.request_rate('SERVO_OUTPUT_RAW', 20.0)
            time.sleep(0.5)
            servo_neutral = servo_values(self.link.latest('SERVO_OUTPUT_RAW', src=self.vehicle))
        self.control(self.command_values(1, 0))
        time.sleep(self.args.step_seconds)
        moving = self.telemetry.speed() or 0.0
        t0 = self.link.now()
        self.control(None)
        stopped = self.wait_stopped(self.args.control_loss_timeout)
        dt = self.link.now() - t0
        outputs_s = None
        if servo_neutral is not None:
            for t, msg in self.link.since(t0, 'SERVO_OUTPUT_RAW', src=self.vehicle):
                if all(abs(a - b) <= 10 for a, b in zip(servo_values(msg), servo_neutral)):
                    outputs_s = t - t0
                    break
            self.out('motor outputs (SERVO_OUTPUT_RAW) back to neutral after {}'.format(
                '{:.2f} s'.format(outputs_s) if outputs_s is not None else 'NEVER'))
        self.result['control_loss_outputs_s'] = outputs_s
        try:                               # a heartbeat sent after the stop shows the mode
            hb = self.link.wait('HEARTBEAT', timeout=2.5, since=self.link.now(),
                                cond=lambda m: (m.get_srcSystem(), m.get_srcComponent()) == self.vehicle)
        except AckTimeout:
            hb = self.current_heartbeat()
        texts = self.statustexts_since(t0)
        mode = self.profile.mode_name(hb.custom_mode) if hb else '?'
        self.result.update(control_loss_stop_s=dt if stopped else None, control_loss_mode=mode)
        self.out('speed before {:.2f} m/s; {} after {:.2f} s; mode now {}; STATUSTEXT: {}'.format(
            moving, 'stopped' if stopped else 'STILL MOVING', dt, mode, '; '.join(texts) or 'none'))
        # back to manual for the disarm and the next run
        self.control(self.neutral)
        if hb and hb.custom_mode != self.profile.manual:
            try:
                self.link.command_retry(mavlink.MAV_CMD_DO_SET_MODE, *self.profile.set_mode_params(self.profile.manual),
                                        timeout=self.args.ack_timeout)
            except AckTimeout as exc:
                self.out('set mode back: {}'.format(exc))

    def disarm(self):
        self.control(self.neutral)
        try:
            ack, dt, _n = self.link.command_retry(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0,
                                                  timeout=self.args.ack_timeout)
            self.out('DISARM: {} in {:.3f} s'.format(enum_name('MAV_RESULT', ack.result), dt))
            self.result['disarm_result'] = enum_name('MAV_RESULT', ack.result)
        except AckTimeout as exc:
            self.out('DISARM: {}'.format(exc))
            self.result['disarm_result'] = 'no ACK'

    def link_summary(self):
        beats = [t for t, _m in self.heartbeats()]
        gaps = [b - a for a, b in zip(beats, beats[1:])]
        age = self.link.now() - beats[-1] if beats else None
        received, lost, bad_data, bad_ids = self.link.counters()
        loss = lost / (lost + received) if lost + received else 0.0
        self.result.update(heartbeat_max_gap_s=max(gaps) if gaps else None, heartbeat_age_s=age,
                           downlink_loss=loss)
        self.out('== Link')
        self.table(('item', 'value'), [
            ('vehicle heartbeats', str(len(beats))),
            ('heartbeat interval max', '{:.2f} s'.format(max(gaps)) if gaps else '-'),
            ('heartbeat age at end', '{:.2f} s'.format(age) if age is not None else '-'),
            ('vehicle downlink loss (seq gaps)', '{:.1%} of {}'.format(loss, lost + received)),
            ('BAD_DATA', '{}{}'.format(bad_data, ' (msg ids {})'.format(
                ', '.join('{}: {}'.format(k, v) for k, v in sorted(bad_ids.items()))) if bad_ids else '')),
        ])
        others = self.link.other_sources()
        self.result['other_sources'] = {key: stats.received for key, stats in others.items()}
        if others:
            self.out('Other sources on the link (not the vehicle; their sequence gaps are packets the autopilot '
                     'did not forward, not loss):')
            self.table(('sysid/compid', 'packets', 'seq gaps', 'type'), [
                ('{}/{}'.format(*key), s.received, s.lost, s.describe()) for key, s in sorted(others.items())])

    def table(self, header, rows):
        rows = [tuple(str(c) for c in r) for r in rows]
        widths = [max(len(str(h)), *(len(r[i]) for r in rows)) if rows else len(str(h))
                  for i, h in enumerate(header)]
        self.out('  '.join(str(h).ljust(w) for h, w in zip(header, widths)).rstrip())
        self.out('  '.join('-' * w for w in widths))
        for r in rows:
            self.out('  '.join(c.ljust(w) for c, w in zip(r, widths)).rstrip())

    def run(self):
        try:
            self.link = GcsLink(self.args.connection, sysid=self.args.gcs_sysid, compid=self.args.gcs_compid)
        except (OSError, ValueError) as exc:
            raise SmokeFailure(EXIT_SETUP, 'cannot open {}: {}'.format(self.args.connection, exc))
        try:
            self.step_heartbeat()
            self.step_rates()
            self.step_arm()
            self.step_mapping()
            self.step_drive()
            if not self.args.skip_control_loss:
                self.step_control_loss()
        finally:
            if self.armed:
                self.disarm()
            self.control(None)
            if self.vehicle:
                self.link_summary()
            self.link.close()
        return self.result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog='python -m tools.sim_smoke',
                                     description=__doc__.split('\n\n')[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('connection', help='tcp:HOST:PORT, udpout:HOST:PORT or udpin:HOST:PORT')
    parser.add_argument('--seconds', type=float, default=5.0, help='rate measurement window, s (default 5)')
    parser.add_argument('--step-seconds', type=float, default=2.0, help='each drive step, s (default 2)')
    parser.add_argument('--probe-seconds', type=float, default=1.5, help='each axis probe, s (default 1.5)')
    parser.add_argument('--heartbeat-timeout', type=float, default=15.0, help='s (default 15)')
    parser.add_argument('--arm-timeout', type=float, default=90.0,
                        help='keep retrying ARM while pre-arm checks fail, s (default 90)')
    parser.add_argument('--arm-retry', type=float, default=2.0, help='s between ARM attempts (default 2)')
    parser.add_argument('--ack-timeout', type=float, default=1.5, help='s per command attempt (default 1.5)')
    parser.add_argument('--settle-timeout', type=float, default=4.0,
                        help='max wait for the vehicle to stop between steps, s (default 4)')
    parser.add_argument('--control-loss-timeout', type=float, default=6.0,
                        help='max wait for the stop after MANUAL_CONTROL ends, s (default 6)')
    parser.add_argument('--skip-control-loss', action='store_true', help='skip step 6')
    parser.add_argument('--gcs-sysid', type=int, default=GCS_SYSID,
                        help='our system id (default {}: ArduPilot takes MANUAL_CONTROL only from its MAV_GCS_SYSID)'
                        .format(GCS_SYSID))
    parser.add_argument('--gcs-compid', type=int, default=GCS_COMPID,
                        help='our component id (default {}; Mission Planner uses 190)'.format(GCS_COMPID))
    return parser.parse_args(argv)


def main(argv=None, out=print):
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(name)s: %(message)s')
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    smoke = Smoke(args, out=out)
    try:
        smoke.run()
    except SmokeFailure as exc:
        out('FAIL: {}'.format(exc))
        return exc.code
    except KeyboardInterrupt:
        out('interrupted')
        return EXIT_SETUP
    out('OK: {} {} passed the smoke test'.format(smoke.result.get('autopilot'), smoke.result.get('type')))
    return EXIT_OK


if __name__ == '__main__':
    sys.exit(main())
