"""Failsafe probe (S5.4): drive, lose our control link, measure the robot's stop, restore with the stick held.

    python -m tools.sim.failsafe_probe --robot fake --scenario cut
    python -m tools.sim.failsafe_probe --robot sitl --scenario kill        # SITL running (run_ardupilot_rover.bat)
    python -m tools.sim.failsafe_probe --robot sitl --scenario long --loss-s 300 --out run.json

Path of our commands: a sender (MANUAL_CONTROL 25 Hz + HEARTBEAT 1 Hz, as teleop) -> an in-process
lossy_relay -> the robot. The robot's state is read on a separate observer link (SITL: SERVO_OUTPUT_RAW,
VFR_HUD, HEARTBEAT, STATUSTEXT on --observer, a Mission Planner stand-in sending GCS heartbeats; fake_robot:
its in-process state), so a cut on our link never hides what the robot does.

Scenarios (the loss lasts --loss-s, default 6 s; the stick stays forward through the loss and the resume):
  kill       the sending process is killed (taskkill /F); resume = a new sending process
  cut        the relay drops everything both ways (a network cut); resume = the relay passes again
  bad-burst  the relay runs the `bad` profile (400+-150 ms, 10 % loss) and cuts for 2 s
  unplug     the TX12 is unplugged: teleop sends neutral for neutral_on_loss_s (0.5 s), then nothing;
             resume = sending the held stick again (teleop itself first waits for the sticks to pass the centre
             after a joystick connects: covered by tests/test_teleop_e2e.py, not by this probe)
  mp-off     cut, and the observer (Mission Planner stand-in) stops its GCS heartbeats as well
  long       cut for --loss-s (use 300 for 5 minutes)

Times are measured from the last MANUAL_CONTROL the relay passed to the robot (the robot's own control
timeout starts there); for unplug also from the unplug. Resume times are from the first MANUAL_CONTROL
passed after the link is back.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
import types

if __name__ == '__main__':      # before numpy / pymavlink are imported (pixi MKL, one clear line if missing)
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from robot import profiles
from robot.mavlink_v2 import mavlink, mavlink_connection
from tools.sim.lossy_relay import PROFILES, LossyRelay

SCENARIOS = ('kill', 'cut', 'bad-burst', 'unplug', 'mp-off', 'long')
RATE_HZ = 25.0
NEUTRAL_ON_LOSS_S = 0.5            # TeleopSettings.neutral_on_loss_s default
BURST_S = 2.0
DEFAULT_LOSS_S = 6.0
STOPPED_MPS = 0.1
MOVING_MPS = 0.1
SITL_MODES = {0: 'MANUAL', 3: 'STEERING', 4: 'HOLD', 10: 'AUTO', 11: 'RTL', 12: 'SMART_RTL', 15: 'GUIDED',
              16: 'INITIALISING'}
SERVO_NEUTRAL_US = 10              # SERVO_OUTPUT_RAW within 1500 +- this (or 0 = no output) is neutral
FAKE_MAX_SPEED = 4.0               # fake_robot --max-speed: z 750 drives at 3 m/s
MSG_MANUAL_CONTROL = 69


def clock():
    return time.perf_counter()


def packet_msgid(packet):
    if packet[:1] == b'\xfd' and len(packet) >= 10:
        return packet[7] | packet[8] << 8 | packet[9] << 16
    if packet[:1] == b'\xfe' and len(packet) >= 6:
        return packet[5]
    return None


class TimedRelay(LossyRelay):
    """lossy_relay that notes when each MANUAL_CONTROL leaves for the robot."""

    def __init__(self, args):
        super().__init__(args)
        self.manual_out = []

    def _send_target(self, packet):
        before = self.stats['up_out']
        super()._send_target(packet)
        if self.stats['up_out'] > before and packet_msgid(packet) == MSG_MANUAL_CONTROL:   # sent, not failed
            self.manual_out.append(clock())

    def set_cut(self, cut):
        self.up.blackout = self.down.blackout = cut


class Sender:
    """Our side: MANUAL_CONTROL at 25 Hz and a GCS HEARTBEAT at 1 Hz, as teleop sends them."""

    def __init__(self, device, throttle_field):
        self.m = mavlink_connection(device, source_system=255, source_component=25)     # as teleop (contract)
        self.throttle_field = throttle_field       # the profile's: ArduPilot Rover z, fake_robot (Generic) x
        self.z = 0
        self.y = 0
        self.silent = False
        self._stop = threading.Event()
        self.errors = 0
        self._thread = threading.Thread(target=self._run, name='probe-sender', daemon=True)
        self._thread.start()

    def _run(self):
        period = 1.0 / RATE_HZ
        next_t = clock()
        last_hb = 0.0
        while not self._stop.is_set():
            now = clock()
            if not self.silent:
                try:
                    f = {'x': 0, 'y': int(self.y), 'z': 0, 'r': 0, self.throttle_field: int(self.z)}
                    self.m.mav.manual_control_send(1, f['x'], f['y'], f['z'], f['r'], 0)
                    if now - last_hb >= 1.0:
                        self.m.mav.heartbeat_send(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
                        last_hb = now
                except OSError as exc:
                    self.errors += 1
                    if self.errors in (1, 10, 100):
                        print('probe: send failed ({} so far): {}'.format(self.errors, exc), file=sys.stderr)
            try:
                while self.m.recv_match(blocking=False) is not None:
                    pass
            except (OSError, ValueError) as exc:          # a broken packet from the relay: keep sending
                self.errors += 1
                if self.errors in (1, 10, 100):
                    print('probe: receive failed: {}'.format(exc), file=sys.stderr)
            next_t += period
            self._stop.wait(max(0.0, next_t - clock()))
            if clock() - next_t > period:
                next_t = clock()

    def command(self, command, *params):
        p = list(params) + [0] * (7 - len(params))
        self.m.mav.command_long_send(1, 1, command, 0, *p)

    def close(self):
        self._stop.set()
        self._thread.join(2)
        self.m.close()


class SitlObserver:
    """A Mission Planner stand-in on its own link: reads the robot's outputs, speed, state and texts."""

    def __init__(self, device):
        self.m = mavlink_connection(device, source_system=255, source_component=190)     # as Mission Planner
        self.lock = threading.Lock()
        self.out, self.speed, self.state, self.texts = [], [], [], []
        self.heartbeats = True
        self._stop = threading.Event()
        if self.m.wait_heartbeat(timeout=30) is None:
            raise RuntimeError('no HEARTBEAT from the simulator on {}'.format(device))
        self.errors = 0
        self._threads = [threading.Thread(target=getattr(self, name), name='probe-observer', daemon=True)
                         for name in ('_read', '_beat')]
        for thread in self._threads:
            thread.start()
        for mid in (mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW, mavlink.MAVLINK_MSG_ID_VFR_HUD):
            self.m.mav.command_long_send(1, 1, mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mid, 1e6 / 25,
                                         0, 0, 0, 0, 0)

    def _beat(self):
        while not self._stop.wait(1.0):
            if self.heartbeats:
                self.m.mav.heartbeat_send(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)

    def _read(self):
        while not self._stop.is_set():
            try:
                msg = self.m.recv_match(blocking=True, timeout=0.5)
            except (OSError, ValueError) as exc:
                if self._stop.is_set():
                    return
                self.errors += 1
                if self.errors in (1, 10, 100):
                    print('probe: observer receive failed ({} so far): {}'.format(self.errors, exc),
                          file=sys.stderr)
                time.sleep(0.05)
                continue
            if msg is None:
                continue
            t, kind = clock(), msg.get_type()
            with self.lock:
                if kind == 'SERVO_OUTPUT_RAW':
                    out = (msg.servo1_raw, msg.servo3_raw)
                    self.out.append((t, out, all(v == 0 or abs(v - 1500) <= SERVO_NEUTRAL_US for v in out)))
                elif kind == 'VFR_HUD':
                    self.speed.append((t, msg.groundspeed))
                elif kind == 'HEARTBEAT' and msg.get_srcSystem() == 1 and msg.get_srcComponent() == 1:
                    armed = bool(msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                    self.state.append((t, armed, SITL_MODES.get(msg.custom_mode, str(msg.custom_mode))))
                elif kind == 'STATUSTEXT':
                    self.texts.append((t, msg.text))

    def armed(self):
        with self.lock:
            return bool(self.state) and self.state[-1][1]

    def close(self):
        self._stop.set()
        for thread in self._threads:
            thread.join(2)
        self.m.close()


class FakeObserver:
    """fake_robot in this process: its outputs, speed, state and texts, sampled at 50 Hz."""

    def __init__(self, robot):
        from tools import fake_robot
        self.robot = robot
        self.modes = fake_robot.MODE_NAMES
        self.lock = threading.Lock()
        self.out, self.speed, self.state, self.texts = [], [], [], []
        self.heartbeats = True             # fake_robot ignores GCS heartbeats; kept for the same interface
        send_text = robot._statustext

        def note_text(text, severity):
            with self.lock:
                self.texts.append((clock(), text))
            send_text(text, severity)
        robot._statustext = note_text
        self._stop = threading.Event()
        threading.Thread(target=self._sample, name='probe-observer', daemon=True).start()

    def _sample(self):
        r = self.robot
        while not self._stop.wait(0.02):
            t = clock()
            out = (round(r.throttle_out, 3), round(r.steer_out, 3))
            with self.lock:
                self.out.append((t, out, out == (0.0, 0.0)))
                self.speed.append((t, abs(r.speed)))
                self.state.append((t, r.armed, self.modes.get(r.mode, str(r.mode))))

    def armed(self):
        return self.robot.armed

    def close(self):
        self._stop.set()


def start_child_sender(port, z, y, robot):
    """The sending process the `kill` scenario kills."""
    cmd = [sys.executable, '-m', 'tools.sim.failsafe_probe', '--child-sender', str(port), '--z', str(z),
           '--y', str(y), '--robot', robot]
    return subprocess.Popen(cmd, cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def kill_process(proc, log=print):
    """Hard kill, as the operator's taskkill /F (no neutral, no goodbye)."""
    if proc.poll() is not None:
        log('sending process {} had already exited ({})'.format(proc.pid, proc.returncode))
        return
    if os.name == 'nt':
        done = subprocess.run(['taskkill', '/F', '/PID', str(proc.pid)], capture_output=True, text=True,
                              check=False)
        if done.returncode != 0:
            log('taskkill /F /PID {} failed ({}): {}'.format(proc.pid, done.returncode,
                                                            (done.stderr or done.stdout).strip()))
    else:
        os.kill(proc.pid, signal.SIGKILL)
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        log('sending process {} still running 5 s after the kill'.format(proc.pid))
        raise


def first(items, pred):
    return next((item for item in items if pred(item)), None)


def rel(t, ref):
    return None if t is None or ref is None else round(t - ref, 3)


def analyse(obs, relay, marks, resume_s):
    """The measurement row from the observer's samples and the relay's MANUAL_CONTROL times."""
    with obs.lock:
        out, speed, state, texts = list(obs.out), list(obs.speed), list(obs.state), list(obs.texts)
    sent = list(relay.manual_out)
    t_loss, t_resume = marks['loss'], marks['resume']
    t_last = max((t for t in sent if t <= t_resume), default=None)
    if t_last is None:
        raise RuntimeError('no MANUAL_CONTROL reached the robot before the link came back')
    t_back = first(sent, lambda t: t > t_resume)
    t_ref = marks.get('unplug', t_last)            # unplug: neutral is our own command, counted from the unplug
    loss_out = [o for o in out if t_ref <= o[0] <= (t_back or t_resume)]
    neutral_at = None
    for t, _o, neutral in loss_out:                # the first neutral sample that stays neutral to the resume
        if not neutral:
            neutral_at = None
        elif neutral_at is None:
            neutral_at = t
    stopped = first(speed, lambda s: s[0] >= t_ref and s[1] < STOPPED_MPS)
    driving = [o for o in out if o[0] <= t_ref]
    drop = None
    if driving:                                    # the first output off the driving value (2 % of the range)
        ref_out = driving[-1][1]
        span = 0.02 * (1000 if obs.__class__ is SitlObserver else 1.0)
        drop = first(out, lambda o: o[0] > t_ref and max(abs(a - b) for a, b in zip(o[1], ref_out)) > span)
    during = [s for s in state if t_last <= s[0] <= (t_back or t_resume)]
    states = sorted({(armed, mode) for _t, armed, mode in during})
    moved_out = first(out, lambda o: t_back is not None and o[0] >= t_back and not o[2])
    moved = first(speed, lambda s: t_back is not None and s[0] >= t_back and s[1] > MOVING_MPS)
    before = [v for t, v in speed if t_loss - 1.0 <= t <= t_loss]
    row = {
        'speed_before_mps': round(sum(before) / len(before), 2) if before else None,
        'last_command_to_loss_start_s': rel(t_last, t_loss),
        'outputs_drop_s': rel(drop and drop[0], t_last),
        'outputs_neutral_s': rel(neutral_at, t_last),
        'speed_below_0.1_s': rel(stopped and stopped[0], t_last),
        'states_during_loss': ['{} {}'.format('ARMED' if a else 'DISARMED', m) for a, m in states],
        'loss_s': rel(t_back or t_resume, t_last),
        'texts': [(rel(t, t_last), text) for t, text in texts if t_last - 0.5 <= t <= t_resume + resume_s],
        'resume_outputs_s': rel(moved_out and moved_out[0], t_back),
        'resume_speed_above_0.1_s': rel(moved and moved[0], t_back),
        'samples_during_loss': len(during),
    }
    if 'unplug' in marks:
        row['unplug_to_last_command_s'] = rel(t_last, marks['unplug'])
        row['outputs_neutral_from_unplug_s'] = rel(neutral_at, marks['unplug'])
        row['speed_below_0.1_from_unplug_s'] = rel(stopped and stopped[0], marks['unplug'])
        # our own neutral commands stop it before t_last: 0 then; None stays None (never reached)
        row['outputs_neutral_s'] = None if neutral_at is None else max(0.0, rel(neutral_at, t_last))
        row['speed_below_0.1_s'] = None if stopped is None else max(0.0, rel(stopped[0], t_last))
    return row


def relay_args(target, profile):
    delay_ms, jitter_ms, loss = PROFILES[profile]
    return types.SimpleNamespace(listen='udp:127.0.0.1:0', target=target, delay_ms=delay_ms, jitter_ms=jitter_ms,
                                 loss=loss, seed=1, quiet=True, outage=[])


def wait_until(pred, timeout_s, step=0.05):
    end = clock() + timeout_s
    while clock() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def run(a, log=print):
    """One scenario; returns its measurement row (a dict). Whatever happens, the link is restored and the
    robot is put to neutral and DISARMed before it returns."""
    robot = obs = relay = sender = child = None
    try:
        if a.robot == 'fake':
            from tools import fake_robot
            robot = fake_robot.FakeRobot(fake_robot.parse_args(['--quiet', '--listen', 'udp:127.0.0.1:0',
                                                                '--prearm-seconds', '0',
                                                                '--max-speed', str(FAKE_MAX_SPEED)]))
            robot.start()
            target, obs = 'udp:127.0.0.1:{}'.format(robot.port), FakeObserver(robot)
        else:
            target, obs = a.control, SitlObserver(a.observer)
        relay = TimedRelay(relay_args(target, 'bad' if a.scenario == 'bad-burst' else 'good'))
        relay.thread = threading.Thread(target=relay.run, kwargs={'status': lambda line: None},
                                        name='probe-relay', daemon=True)
        relay.thread.start()
        sender = Sender('udpout:127.0.0.1:{}'.format(relay.port), throttle_field(a.robot))
        row = scenario(a, log, obs, relay, sender)
    finally:
        cleanup(sender, relay, obs, robot, log)
    row.update(robot=a.robot, scenario=a.scenario, z=a.z, y=a.y)
    return row


def scenario(a, log, obs, relay, sender):
    marks, child = {}, None
    try:
        sender.command(mavlink.MAV_CMD_DO_SET_MODE, mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 0)
        if not wait_until(lambda: (sender.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1), obs.armed())[1],
                          a.arm_timeout_s, step=1.0):
            raise RuntimeError('the robot did not ARM in {} s'.format(a.arm_timeout_s))
        log('armed; driving z {} y {} for {} s'.format(a.z, a.y, a.drive_s))
        if a.scenario == 'kill':
            started = clock()
            child = start_child_sender(relay.port, a.z, a.y, a.robot)
            sender.silent = True                    # the child process drives now
            if not wait_until(lambda: any(t > started + 0.1 for t in relay.manual_out), 30):
                raise RuntimeError('the sending process sent nothing in 30 s')
        sender.z, sender.y = a.z, a.y
        time.sleep(a.drive_s)
        if a.loss_s is not None:
            loss_s = a.loss_s
        else:
            loss_s = BURST_S if a.scenario == 'bad-burst' else DEFAULT_LOSS_S
        marks['loss'] = clock()
        if a.scenario == 'kill':
            kill_process(child, log)
            child = None
        elif a.scenario == 'unplug':
            marks['unplug'] = clock()
            sender.z = sender.y = 0
            time.sleep(NEUTRAL_ON_LOSS_S)
            sender.silent = True
        else:
            relay.set_cut(True)
            if a.scenario == 'mp-off':
                obs.heartbeats = False
        log('loss ({}) for {} s'.format(a.scenario, loss_s))
        time.sleep(max(0.0, marks['loss'] + loss_s - clock()))
        marks['resume'] = clock()
        if a.scenario == 'kill':
            child = start_child_sender(relay.port, a.z, a.y, a.robot)
        elif a.scenario == 'unplug':
            sender.z, sender.y, sender.silent = a.z, a.y, False
        else:
            relay.set_cut(False)
            obs.heartbeats = True
        if not wait_until(lambda: any(t > marks['resume'] for t in relay.manual_out), 30):
            raise RuntimeError('no MANUAL_CONTROL reached the robot in 30 s after the link came back')
        time.sleep(a.resume_s)
        return analyse(obs, relay, marks, a.resume_s)
    finally:
        if child is not None:
            kill_process(child, log)


def cleanup(sender, relay, obs, robot, log):
    """Link back, neutral, DISARM, then close everything (also after an error or Ctrl+C mid-cut)."""
    if relay is not None:
        relay.set_cut(False)
    if obs is not None:
        obs.heartbeats = True
    if sender is not None:
        try:
            sender.silent, sender.z, sender.y = False, 0, 0
            time.sleep(1.0)
            sender.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0)
            time.sleep(0.5)
        except OSError as exc:
            log('cleanup: DISARM not sent: {}'.format(exc))
        sender.close()
    if relay is not None:
        relay.stop()
        relay.thread.join(2)                       # its loop wakes every 50 ms at most
        relay.close()
    if obs is not None:
        obs.close()
    if robot is not None:
        robot.stop()


def throttle_field(robot):
    return (profiles.ARDUPILOT_ROVER_MANUAL if robot == 'sitl' else profiles.GENERIC_MANUAL).throttle_field


def child_sender(port, z, y, robot):
    sender = Sender('udpout:127.0.0.1:{}'.format(port), throttle_field(robot))
    sender.z, sender.y = z, y
    while True:
        time.sleep(1.0)


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog='python -m tools.sim.failsafe_probe', description=__doc__.split('\n\n')[0])
    p.add_argument('--robot', choices=('fake', 'sitl'), default='fake')
    p.add_argument('--scenario', choices=SCENARIOS, default='cut')
    p.add_argument('--control', default='tcp:127.0.0.1:5762', help='SITL link for our commands (default SERIAL1)')
    p.add_argument('--observer', default='tcp:127.0.0.1:5763', help='SITL link for the observer (default SERIAL2)')
    p.add_argument('--z', type=int, default=750, help='throttle while driving, -1000..1000 on the profile '
                                                       'throttle field (ArduPilot z, fake_robot x; default 750)')
    p.add_argument('--y', type=int, default=0, help='steering while driving, MANUAL_CONTROL y (default 0)')
    p.add_argument('--drive-s', type=float, default=6.0, help='driving before the loss, s (default 6)')
    p.add_argument('--loss-s', type=float, default=None, help='loss length, s (default 6; bad-burst 2)')
    p.add_argument('--resume-s', type=float, default=3.0, help='driving after the link is back, s (default 3)')
    p.add_argument('--arm-timeout-s', type=float, default=60.0)
    p.add_argument('--out', default=None, help='also write the row as JSON here')
    p.add_argument('--child-sender', type=int, default=None, help=argparse.SUPPRESS)
    return p.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    if a.child_sender is not None:
        return child_sender(a.child_sender, a.z, a.y, a.robot)
    row = run(a, log=lambda text: print('probe: ' + text, flush=True))
    text = json.dumps(row, indent=1, ensure_ascii=False, default=str)
    print(text)
    if a.out:
        with open(a.out, 'w', encoding='utf-8') as f:
            f.write(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
