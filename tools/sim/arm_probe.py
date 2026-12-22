"""SITL: arming facts for an rc_override robot (S6.8.5), on the robot1 replica after P (RCINnScaled, mask 53, no
receiver, ARMING_REQUIRE 1, BRD_SAFETYOPTION 3, RC7_OPTION 153).

    python -m tools.sim.arm_probe --out .sim/arm/r1_fixed.json          # SITL running (tools/sim/run_ardupilot_rover.bat)

Steps, each journaled with the outputs (SERVO_OUTPUT_RAW 1, 2), HEARTBEAT armed and STATUSTEXT:
1. disarmed, override RC1 / RC3 1700 for 2 s: do the outputs follow without ARM?
2. override stops for 2 s: when do the masked outputs go to trim (RC failsafe)?
3. override again while the RC failsafe is active: do the outputs follow at once?
4. RC7 (RCn_OPTION 153, ARM/DISARM switch) 1100 then 1900 by override: does it arm, and do pre-arm checks apply?
5. MAVLink ARM (param2 0): result and the PreArm texts.
6. MAVLink ARM with param2 2989 (force arm), then DISARM 21196.
7. MAVLink ARM with param2 21196, then DISARM 21196.
"""
import argparse
import json
import os
import sys
import time

if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from pymavlink import mavutil  # noqa: E402
from robot.mavlink_v2 import mavlink  # noqa: E402
from tools.sim.rc_override_probe import Observer, Sender, wait_ready  # noqa: E402

class ArmProbe:
    def __init__(self, a, log):
        self.a, self.log = a, log
        self.obs = Observer(a.observer)
        self.sender = Sender(a.sender)
        self.ack = mavutil.mavlink_connection(a.commands, source_system=255, source_component=191)
        self.result = {}

    def state(self):
        s = self.obs.last('state')
        servo = self.obs.last('servo')
        return {'armed': s[1] if s else None, 'mode': s[2] if s else None,
                'servo1': servo[1][0] if servo else None, 'servo2': servo[1][1] if servo else None}

    def texts_since(self, t0):
        return [t for tt, t in self.obs.since('texts', t0)]

    def command(self, *params):
        self.ack.mav.command_long_send(1, 1, mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, *params, *([0] * (7 - len(params))))
        deadline = time.perf_counter() + 3
        while time.perf_counter() < deadline:
            msg = self.ack.recv_match(type='COMMAND_ACK', blocking=True, timeout=0.5)
            if msg is not None and msg.command == mavlink.MAV_CMD_COMPONENT_ARM_DISARM:
                return mavutil.mavlink.enums['MAV_RESULT'][msg.result].name
        return 'TIMEOUT'

    def step(self, name, fn):
        t0 = time.perf_counter()
        out = fn() or {}
        out.update(self.state())
        out['texts'] = self.texts_since(t0)
        self.result[name] = out
        self.log('{}: {}'.format(name, out))

    def run(self):
        if not wait_ready(self.obs, self.log):
            return None
        trim = {1: 1500, 3: 1500}
        self.sender.set(trim)
        time.sleep(1.5)
        self.step('0_start', lambda: {})

        def follow():
            self.sender.set({1: 1700, 3: 1700})
            time.sleep(2.0)
            return {}
        self.step('1_disarmed_override_1700', follow)

        def silence():
            self.sender.set(None)
            t0 = time.perf_counter()
            trim_at = None
            while time.perf_counter() - t0 < 2.5:
                last = self.obs.last('servo')
                if trim_at is None and last and abs(last[1][1] - 1500) <= 3 and abs(last[1][0] - 1500) <= 3:
                    trim_at = round(time.perf_counter() - t0, 2)
                time.sleep(0.02)
            return {'trim_after_s': trim_at}
        self.step('2_override_stops', silence)

        def resume():
            t0 = time.perf_counter()
            self.sender.set({1: 1700, 3: 1700})
            back = None
            while time.perf_counter() - t0 < 2.0:
                last = self.obs.last('servo')
                if back is None and last and last[1][1] > 1600:
                    back = round(time.perf_counter() - t0, 2)
                time.sleep(0.02)
            return {'follows_after_s': back}
        self.step('3_override_during_rc_failsafe', resume)
        self.sender.set(trim)
        time.sleep(1.0)

        def rc7():
            self.sender.set({**trim, 7: 1100})
            time.sleep(1.5)
            self.sender.set({**trim, 7: 1900})
            time.sleep(2.5)
            armed = self.state()['armed']
            self.sender.set({**trim, 7: 1100})
            time.sleep(1.5)
            return {'armed_with_rc7_high': armed}
        self.step('4_rc7_switch', rc7)
        self.sender.set(trim)
        self.step('5_mavlink_arm', lambda: {'result': self.command(1, 0)})
        time.sleep(1.0)
        self.step('5b_disarm', lambda: {'result': self.command(0, 21196)})
        self.step('6_mavlink_arm_2989', lambda: {'result': self.command(1, 2989)})
        time.sleep(1.0)
        self.step('6b_disarm', lambda: {'result': self.command(0, 21196)})
        time.sleep(1.0)
        self.step('7_mavlink_arm_21196', lambda: {'result': self.command(1, 21196)})
        time.sleep(1.0)
        self.step('7b_disarm', lambda: {'result': self.command(0, 21196)})
        self.sender.set(None)
        return self.result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('--observer', default='tcp:127.0.0.1:5762')
    p.add_argument('--sender', default='tcp:127.0.0.1:5763')
    p.add_argument('--commands', default='tcp:127.0.0.1:5760')
    p.add_argument('--out', default='')
    a = p.parse_args(argv)

    def log(text):
        print('{:.1f} {}'.format(time.perf_counter(), text), flush=True)
    result = ArmProbe(a, log).run()
    if result is None:
        return 1
    if a.out:
        os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
        with open(a.out, 'w', encoding='utf-8') as f:
            json.dump(result, f, indent=1, ensure_ascii=False)
    return 0


if __name__ == '__main__':
    sys.exit(main())
