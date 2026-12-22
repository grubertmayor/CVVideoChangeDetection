"""RC override probe (S6.7.3 / S6.7.4): what pass-through outputs do with our RC_CHANNELS_OVERRIDE on SITL.

    python -m tools.sim.rc_override_probe --scenario all --channels 1,3            # SITL running
    python -m tools.sim.rc_override_probe --set SIM_RC_FAIL=1 --reboot             # then: no receiver from boot
    python -m tools.sim.rc_override_probe --scenario loss --receiver lost --out run.json

The sender (255/25 on --sender, as teleop) sends RC_CHANNELS_OVERRIDE at 25 Hz: --pwm on --channels, every other
field untouched (UINT16_MAX on 1-8, 0 on 9-18). The observer (255/190 on --observer, a Mission Planner stand-in)
reads SERVO_OUTPUT_RAW, RC_CHANNELS, VFR_HUD, HEARTBEAT and STATUSTEXT at 25 Hz. A receiver is simulated with
UDP packets to SITL's RC input (127.0.0.1:5501, 16 x uint16 PWM, all 1500), "lost" = SIM_RC_FAIL 1 at the cut.

Scenarios:
  disarmed   DISARMED, drive --pwm for 2 s: do the outputs follow (ARMING_REQUIRE as set)? mode / arm unchanged?
  untouched  RC7 / RC8 and the other channels before and during our override (RC_CHANNELS), arm and mode
  release    RC2 = 1700 by override, then RC2 = 0 (the 1-8 "release" value): what RC2 does afterwards
  loss       drive --pwm 3 s, then nothing (a link cut / teleop killed): the outputs, mode and texts for --loss-s
  gap        drive --pwm 3 s, silent --gap-s (2 s), then --pwm - 100: the run-on in the gap, the time to obey again
  all        disarmed, untouched, release, loss
Times are from the last override sent.
"""
import argparse
import json
import socket
import struct
import sys
import threading
import time

if __name__ == '__main__':      # before numpy / pymavlink are imported (pixi MKL, one clear line if missing)
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from robot.mavlink_v2 import mavlink, mavlink_connection
from robot.rc_override import override_fields

RATE_HZ = 25.0
RC_INPUT = ('127.0.0.1', 5501)
MODES = {0: 'MANUAL', 4: 'HOLD', 16: 'INITIALISING'}
SCENARIOS = ('disarmed', 'untouched', 'release', 'loss', 'gap', 'all')


def clock():
    return time.perf_counter()


class Observer:
    def __init__(self, device):
        self.m = mavlink_connection(device, source_system=255, source_component=190)
        if self.m.wait_heartbeat(timeout=60) is None:
            raise RuntimeError('no HEARTBEAT on {}'.format(device))
        self.lock = threading.Lock()
        self.servo, self.rc, self.speed, self.state, self.texts, self.params = [], [], [], [], [], {}
        self._stop = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._beat, daemon=True).start()
        self.rates()

    def rates(self):
        for mid in (mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW, mavlink.MAVLINK_MSG_ID_RC_CHANNELS,
                    mavlink.MAVLINK_MSG_ID_VFR_HUD):
            self.m.mav.command_long_send(1, 1, mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mid, 1e6 / 25, 0, 0, 0, 0, 0)

    def _beat(self):
        while not self._stop.wait(1.0):
            self.m.mav.heartbeat_send(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)

    def _read(self):
        while not self._stop.is_set():
            try:
                msg = self.m.recv_match(blocking=True, timeout=0.5)
            except (OSError, ValueError) as exc:
                print('observer: receive failed: {}'.format(exc), file=sys.stderr)
                time.sleep(0.1)
                continue
            if msg is None:
                continue
            t, kind = clock(), msg.get_type()
            with self.lock:
                if kind == 'SERVO_OUTPUT_RAW':
                    self.servo.append((t, [getattr(msg, 'servo{}_raw'.format(i)) for i in range(1, 9)]))
                elif kind == 'RC_CHANNELS':
                    self.rc.append((t, [getattr(msg, 'chan{}_raw'.format(i)) for i in range(1, 9)]))
                elif kind == 'VFR_HUD':
                    self.speed.append((t, msg.groundspeed))
                elif kind == 'HEARTBEAT' and msg.get_srcSystem() == 1 and msg.get_srcComponent() == 1:
                    self.state.append((t, bool(msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED),
                                       MODES.get(msg.custom_mode, str(msg.custom_mode))))
                elif kind == 'STATUSTEXT':
                    self.texts.append((t, msg.text))
                elif kind == 'PARAM_VALUE':
                    self.params[msg.param_id] = msg.param_value

    def last(self, name):
        with self.lock:
            items = getattr(self, name)
            return items[-1] if items else None

    def since(self, name, t0):
        with self.lock:
            return [x for x in getattr(self, name) if x[0] >= t0]

    def set_param(self, name, value):
        self.m.mav.param_set_send(1, 1, name.encode(), float(value), mavlink.MAV_PARAM_TYPE_REAL32)
        deadline = clock() + 3
        while clock() < deadline:
            with self.lock:
                if name in self.params and abs(self.params[name] - float(value)) < 1e-6:
                    return True
            time.sleep(0.05)
        return False

    def close(self):
        self._stop.set()


class Sender:
    """RC_CHANNELS_OVERRIDE at 25 Hz from 255/25; pwms None = silent."""

    def __init__(self, device):
        self.m = mavlink_connection(device, source_system=255, source_component=25)
        self.lock = threading.Lock()
        self.pwms = None
        self.last_sent = None
        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def set(self, pwms):
        with self.lock:
            self.pwms = pwms

    def once(self, fields):
        self.m.mav.rc_channels_override_send(1, 1, *fields)

    def _run(self):
        n = 0
        while not self._stop.wait(1.0 / RATE_HZ):
            n += 1
            if n % int(RATE_HZ) == 0:
                self.m.mav.heartbeat_send(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
            with self.lock:
                pwms = self.pwms
            if pwms is None:
                continue
            self.once(override_fields(pwms))
            with self.lock:
                self.last_sent = clock()
            try:
                while self.m.recv_match(blocking=False) is not None:
                    pass
            except (OSError, ValueError):
                pass

    def stop_sending(self):
        """Silence, as a cut: returns the time of the last override sent."""
        with self.lock:
            self.pwms = None
            return self.last_sent

    def close(self):
        self._stop.set()


class Receiver:
    """A simulated RC receiver (SITL RC input), all channels 1500, 50 Hz."""

    def __init__(self, values=None):
        self.values = values or [1500] * 16
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self._stop.wait(0.02):
            try:
                self.sock.sendto(struct.pack('<16H', *self.values), RC_INPUT)
            except OSError as exc:
                print('receiver: send failed: {}'.format(exc), file=sys.stderr)

    def close(self):
        self._stop.set()


def fmt_state(obs):
    s = obs.last('state')
    return '{} {}'.format('ARMED' if s[1] else 'DISARMED', s[2]) if s else '?'


def wait_ready(obs, log, timeout_s=90):
    """The first EKF / GPS messages after a SITL start (outputs work before; speed is only valid after)."""
    deadline = clock() + timeout_s
    while clock() < deadline:
        if obs.last('servo') and obs.last('state'):
            return True
        time.sleep(0.2)
    log('observer: no SERVO_OUTPUT_RAW / HEARTBEAT within {} s'.format(timeout_s))
    return False


def drive_outputs(obs, outs, since):
    return [(round(t - since, 2), [v[o - 1] for o in outs]) for t, v in obs.since('servo', since - 1.0)]


def scenario_disarmed(a, obs, sender, log):
    sender.set(None)
    time.sleep(0.5)
    before = obs.last('servo')[1]
    state0 = fmt_state(obs)
    pwms = {ch: a.pwm for ch in a.channels}
    t0 = clock()
    sender.set(pwms)
    time.sleep(2.0)
    after = obs.last('servo')[1]
    rc = obs.last('rc')[1]
    sender.set({ch: 1500 for ch in a.channels})
    time.sleep(0.5)
    texts = [x[1] for x in obs.since('texts', t0)]
    row = {'scenario': 'disarmed', 'state_before': state0, 'state_after': fmt_state(obs),
           'servo_before': before, 'servo_driving': after, 'rc_driving': rc, 'texts': texts}
    log('disarmed: {} -> {}; SERVO1..8 before {} driving {}; RC1..8 {}; texts {}'.format(
        state0, row['state_after'], before, after, rc, texts))
    return row


def scenario_untouched(a, obs, sender, log):
    sender.set(None)
    time.sleep(1.0)
    rc_before = obs.last('rc')[1]
    state0 = fmt_state(obs)
    t0 = clock()
    sender.set({ch: a.pwm for ch in a.channels})
    time.sleep(3.0)
    rcs = [v for _t, v in obs.since('rc', t0 + 0.5)]
    others = sorted({i + 1 for v in rcs for i in range(8) if i + 1 not in a.channels and v[i] != rc_before[i]})
    states = sorted({(s[1], s[2]) for s in obs.since('state', t0)})
    sender.set({ch: 1500 for ch in a.channels})
    time.sleep(0.5)
    row = {'scenario': 'untouched', 'rc_before': rc_before, 'rc_during': rcs[-1] if rcs else None,
           'other_channels_changed': others, 'state_before': state0, 'states_during': states,
           'texts': [x[1] for x in obs.since('texts', t0)]}
    log('untouched: RC1..8 before {} during {}; other channels changed: {}; states {}'.format(
        rc_before, row['rc_during'], others or 'none', states))
    return row


def scenario_release(a, obs, sender, log):
    sender.set(None)
    time.sleep(0.5)
    before = obs.last('rc')[1][1]
    fields = override_fields({2: 1700})
    for _ in range(25):
        sender.once(fields)
        time.sleep(0.04)
    during = obs.last('rc')[1][1]
    fields[1] = 0                                    # chan2_raw = 0: "release" on channels 1-8
    t0 = clock()
    for _ in range(25):
        sender.once(fields)
        time.sleep(0.04)
    time.sleep(1.0)
    after = [v[1] for _t, v in obs.since('rc', t0 + 0.3)]
    row = {'scenario': 'release', 'rc2_before': before, 'rc2_override_1700': during,
           'rc2_after_release_0': sorted(set(after))}
    log('release: RC2 before {} override 1700 -> {}; after chan2_raw 0: {}'.format(before, during, sorted(set(after))))
    return row


def scenario_loss(a, obs, sender, receiver, log):
    outs = a.outputs
    sender.set({ch: a.pwm for ch in a.channels})
    time.sleep(3.0)
    if a.receiver == 'lost':
        obs.set_param('SIM_RC_FAIL', 1)
    t_last = sender.stop_sending()
    time.sleep(a.loss_s)
    servo = drive_outputs(obs, outs, t_last)
    driving = [v for t, v in servo if t <= 0]
    ref = driving[-1] if driving else None
    left = next((t for t, v in servo if t > 0 and ref and any(abs(x - r) > 10 for x, r in zip(v, ref))), None)
    trim = next((t for t, v in servo if t > 0 and all(abs(x - 1500) <= 10 or x == 0 for x in v)), None)
    marks = {}
    for sec in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 5.0, a.loss_s - 0.1):
        marks['{:.1f}'.format(sec)] = next((v for t, v in servo if t >= sec), None)
    states = []
    for t, armed, mode in obs.since('state', t_last - 0.5):
        label = '{} {}'.format('ARMED' if armed else 'DISARMED', mode)
        if not states or states[-1][1] != label:
            states.append((round(t - t_last, 2), label))
    texts = [(round(t - t_last, 2), x) for t, x in obs.since('texts', t_last)]
    speed = obs.last('speed')
    speeds = obs.since('speed', t_last)
    moving_end = next((round(t - t_last, 2) for t, v in reversed(speeds) if v >= 0.1), None)
    row = {'scenario': 'loss', 'receiver': a.receiver, 'channels': a.channels, 'outputs': outs, 'pwm': a.pwm,
           'driving': ref, 'outputs_left_drive_s': left, 'outputs_trim_s': trim, 'at': marks,
           'states': states, 'texts': texts, 'speed_end': speed[1] if speed else None,
           'speed_max_during_loss': max((v for _t, v in speeds), default=None), 'last_moving_s': moving_end}
    log('loss ({} receiver): driving {}; left the drive value at {} s, trim at {} s; outputs at {}; states {}; '
        'texts {}; speed at the end {:.2f}, max {:.2f}, last >= 0.1 m/s at {} s'.format(
            a.receiver, ref, left, trim, marks, states, texts, row['speed_end'] or 0,
            row['speed_max_during_loss'] or 0, moving_end))
    if a.receiver == 'lost':
        obs.set_param('SIM_RC_FAIL', 0)
    return row


def scenario_gap(a, obs, sender, log):
    outs = a.outputs
    sender.set({ch: a.pwm for ch in a.channels})
    time.sleep(3.0)
    t_last = sender.stop_sending()
    time.sleep(a.gap_s)
    resume_pwm = a.pwm - 100
    t_back = clock()
    sender.set({ch: resume_pwm for ch in a.channels})
    time.sleep(2.0)
    servo = drive_outputs(obs, outs, t_last)
    in_gap = sorted({tuple(v) for t, v in servo if 0 < t < a.gap_s})
    obeyed = next((round(t - (t_back - t_last), 2) for t, v in servo
                   if t > t_back - t_last and abs(v[0] - (servo[0][1][0] - 100)) <= 10), None)
    speeds = [v for t, v in obs.since('speed', t_last) if t < t_back]
    sender.set({ch: 1500 for ch in a.channels})
    time.sleep(0.5)
    row = {'scenario': 'gap', 'gap_s': a.gap_s, 'outputs_in_gap': in_gap, 'obeyed_after_s': obeyed,
           'speed_min_in_gap': min(speeds) if speeds else None}
    log('gap {:.1f} s: outputs during the gap {}; min speed in the gap {}; new value obeyed {} s after the '
        'first resumed packet'.format(a.gap_s, in_gap, row['speed_min_in_gap'], obeyed))
    return row


def run(a, log=print):
    obs = Observer(a.observer)
    rows = []
    try:
        for item in a.set:
            name, value = item.split('=', 1)
            log('set {} = {}: {}'.format(name, value, 'ok' if obs.set_param(name, float(value)) else 'NO ECHO'))
        if a.reboot:
            obs.m.mav.command_long_send(1, 1, mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN, 0, 1, 0, 0, 0, 0, 0, 0)
            log('reboot sent; reconnect and run the scenarios')
            return rows
        if a.scenario is None:
            return rows
        receiver = Receiver() if a.receiver == 'present' or a.receiver == 'lost' else None
        sender = Sender(a.sender)
        try:
            wait_ready(obs, log)
            time.sleep(1.0)
            log('state {}'.format(fmt_state(obs)))
            names = ('disarmed', 'untouched', 'release', 'loss') if a.scenario == 'all' else (a.scenario,)
            for name in names:
                if name == 'loss':
                    rows.append(scenario_loss(a, obs, sender, receiver, log))
                else:
                    rows.append(globals()['scenario_' + name](a, obs, sender, log))
        finally:
            sender.close()
            if receiver is not None:
                receiver.close()
    finally:
        obs.close()
        if a.out:
            with open(a.out, 'w', encoding='utf-8') as f:
                json.dump(rows, f, indent=1)
    return rows


def int_list(text):
    return [int(x) for x in text.split(',') if x.strip()]


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog='python -m tools.sim.rc_override_probe', description=__doc__.split('\n\n')[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--sender', default='tcp:127.0.0.1:5762')
    p.add_argument('--observer', default='tcp:127.0.0.1:5763')
    p.add_argument('--scenario', choices=SCENARIOS, default=None)
    p.add_argument('--channels', type=int_list, default=[1, 3], help='RC channels we drive (default 1,3)')
    p.add_argument('--outputs', type=int_list, default=[1, 2, 3, 4], help='SERVO outputs reported (default 1..4)')
    p.add_argument('--pwm', type=int, default=1700)
    p.add_argument('--receiver', choices=('none', 'present', 'lost'), default='none',
                   help='none: SITL started with SIM_RC_FAIL 1 (no input since boot); present: a simulated receiver '
                        'sends 1500 on all; lost: present, SIM_RC_FAIL 1 at the cut')
    p.add_argument('--loss-s', type=float, default=8.0)
    p.add_argument('--gap-s', type=float, default=2.0)
    p.add_argument('--set', action='append', default=[], metavar='NAME=VALUE')
    p.add_argument('--reboot', action='store_true')
    p.add_argument('--out', default='')
    return p.parse_args(argv)


if __name__ == '__main__':
    sys.exit(0 if run(parse_args()) is not None else 1)
