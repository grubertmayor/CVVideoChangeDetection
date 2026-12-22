"""User functions on link loss (S8.5 / S8.6): what each output type does on SITL when our link goes silent.

    python -m tools.sim.aux_link_loss_probe                       # SITL with robot1_replica + robot1_aux.parm
    python -m tools.sim.aux_link_loss_probe --receiver present    # a simulated receiver (all 1500) all along
    python -m tools.sim.aux_link_loss_probe --out run.json

The sender (255/25, as teleop) sends HEARTBEAT 1 Hz and RC_CHANNELS_OVERRIDE 25 Hz with only RC9 = --on (the lamp,
output 9 = RCIN9) and RC10 = --on (an RCn_OPTION 28 Relay1 switch), every other channel «ignore»; then
MAV_CMD_DO_SET_SERVO 10 --servo-pwm and MAV_CMD_DO_SET_RELAY 0 1 (relay 0 = RELAY1) with their ACK, then, after
--hold-s, nothing at all (the cut). The observer (254/190 on --observer, no HEARTBEAT: not a GCS for the failsafe) reads
SERVO_OUTPUT_RAW (outputs 9, 10), RC_CHANNELS (9, 10), RELAY_STATUS and STATUSTEXT for --loss-s. --receiver: none
(SIM_RC_FAIL 1 set at the start) or present (UDP RC input, all 1500, as a receiver whose switches are off).
Times are from the last override sent.
"""
import argparse
import json
import sys
import threading
import time

if __name__ == '__main__':      # before numpy / pymavlink are imported (pixi MKL, one clear line if missing)
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from robot.mavlink_v2 import mavlink, mavlink_connection
from robot.rc_override import override_fields
from tools.sim.rc_override_probe import Receiver

RATE_HZ = 25.0


def clock():
    return time.perf_counter()


class Observer:
    def __init__(self, device):
        self.m = mavlink_connection(device, source_system=254, source_component=190)
        if self.m.wait_heartbeat(timeout=60) is None:
            raise RuntimeError('no HEARTBEAT on {}'.format(device))
        self.lock = threading.Lock()
        self.rows, self.texts, self.params = [], [], {}
        self.servo = self.rc = self.relay = None
        self._stop = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()
        for mid in (mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW, mavlink.MAVLINK_MSG_ID_RC_CHANNELS,
                    mavlink.MAVLINK_MSG_ID_RELAY_STATUS):
            self.m.mav.command_long_send(1, 1, mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mid, 1e6 / 10, 0, 0, 0, 0, 0)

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
            kind = msg.get_type()
            with self.lock:
                if kind == 'SERVO_OUTPUT_RAW' and getattr(msg, 'port', 0) == 0:
                    self.servo = (getattr(msg, 'servo9_raw', 0), getattr(msg, 'servo10_raw', 0))
                elif kind == 'RC_CHANNELS':
                    self.rc = (msg.chan9_raw, msg.chan10_raw)
                elif kind == 'RELAY_STATUS':
                    self.relay = (msg.on, msg.present)
                elif kind == 'STATUSTEXT':
                    self.texts.append((clock(), msg.text))
                elif kind == 'PARAM_VALUE':
                    self.params[msg.param_id] = msg.param_value
                else:
                    continue
                self.rows.append((clock(), self.servo, self.rc, self.relay))

    def now(self):
        with self.lock:
            return self.servo, self.rc, self.relay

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
    """HEARTBEAT 1 Hz + RC_CHANNELS_OVERRIDE 25 Hz of `pwms` from 255/25; commands with their ACK; silent()."""

    def __init__(self, device, pwms):
        self.m = mavlink_connection(device, source_system=255, source_component=25)
        self.pwms = pwms
        self.lock = threading.Lock()
        self.acks = []
        self.last_sent = None
        self._silent = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        n = 0
        while not self._silent.wait(1.0 / RATE_HZ):
            n += 1
            if n % int(RATE_HZ) == 1:
                self.m.mav.heartbeat_send(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
            self.m.mav.rc_channels_override_send(1, 1, *override_fields(self.pwms))
            with self.lock:
                self.last_sent = clock()
            try:
                while True:
                    msg = self.m.recv_match(blocking=False)
                    if msg is None:
                        break
                    if msg.get_type() == 'COMMAND_ACK':
                        with self.lock:
                            self.acks.append((msg.command, msg.result))
            except (OSError, ValueError) as exc:
                print('sender: receive failed: {}'.format(exc), file=sys.stderr)

    def command(self, cmd, *params, timeout_s=3.0):
        with self.lock:
            self.acks = []
        params = (list(params) + [0] * 7)[:7]
        self.m.mav.command_long_send(1, 1, cmd, 0, *params)
        deadline = clock() + timeout_s
        while clock() < deadline:
            with self.lock:
                for command, result in self.acks:
                    if command == cmd:
                        return mavlink.enums['MAV_RESULT'][result].name.replace('MAV_RESULT_', '')
            time.sleep(0.02)
        return 'TIMEOUT'

    def silent(self):
        self._silent.set()
        time.sleep(0.1)
        with self.lock:
            return self.last_sent


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--sender', default='tcp:127.0.0.1:5762')
    p.add_argument('--observer', default='tcp:127.0.0.1:5763')
    p.add_argument('--receiver', choices=('none', 'present'), default='none')
    p.add_argument('--on', type=int, default=1900, help='RC9 / RC10 PWM by override')
    p.add_argument('--servo-pwm', type=int, default=1800)
    p.add_argument('--hold-s', type=float, default=3.0)
    p.add_argument('--loss-s', type=float, default=10.0)
    p.add_argument('--out', default='')
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    obs = Observer(args.observer)
    receiver = None
    try:
        print('SIM_RC_FAIL {} : {}'.format(1 if args.receiver == 'none' else 0,
                                           obs.set_param('SIM_RC_FAIL', 1 if args.receiver == 'none' else 0)))
        if args.receiver == 'present':
            receiver = Receiver()
        time.sleep(1.5)
        print('before: servo 9/10 {} rc 9/10 {} relay on/present {}'.format(*obs.now()))
        sender = Sender(args.sender, {9: args.on, 10: args.on})
        time.sleep(0.5)
        print('DO_SET_SERVO 10 {}: {}'.format(args.servo_pwm, sender.command(183, 10, args.servo_pwm)))
        print('DO_SET_RELAY 0 1: {}'.format(sender.command(181, 0, 1)))
        time.sleep(args.hold_s)
        print('driven: servo 9/10 {} rc 9/10 {} relay on/present {}'.format(*obs.now()))
        t0 = sender.silent()
        t_cut = clock()
        out = {'receiver': args.receiver, 'samples': []}
        marks = [0.5, 1.0, 2.0, 2.9, 3.2, 4.0, 6.0, args.loss_s]
        changes, last = [], None
        while clock() - t0 < args.loss_s:
            now = obs.now()
            if now != last:
                changes.append((round(clock() - t0, 2), now))
                last = now
            if marks and clock() - t0 >= marks[0]:
                out['samples'].append((marks.pop(0), now))
            time.sleep(0.02)
        print('cut at {:.2f} s after the last override'.format(t_cut - t0))
        for t, (servo, rc, relay) in changes:
            print('  +{:5.2f} s  servo 9/10 {}  rc 9/10 {}  relay on/present {}'.format(t, servo, rc, relay))
        with obs.lock:
            texts = [(round(t - t0, 2), x) for t, x in obs.texts if t >= t0 - 5]
        for t, x in texts:
            print('  text +{:5.2f} s {}'.format(t, x))
        out.update(changes=changes, texts=texts)
        if args.out:
            with open(args.out, 'w', encoding='utf-8') as f:
                json.dump(out, f, indent=1)
        return 0
    finally:
        if receiver is not None:
            receiver.close()
        obs.close()


if __name__ == '__main__':
    sys.exit(main())
