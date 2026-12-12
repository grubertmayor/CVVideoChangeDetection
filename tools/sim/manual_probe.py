"""SITL: a manual channel mapping on the robot1 replica (S6.8.7): robot_setup --manual ... --check, then teleop drives
with it. The answers to «що робили колеса?» come from the outputs SITL shows during each pulse.

    python -m tools.sim.manual_probe --mixing tank --left 1,3 --right 5,6 --out .sim/manual/tank.json
    python -m tools.sim.manual_probe --mixing direct --throttle 3 --steering 1 --out .sim/manual/direct.json

The wheels are modelled from the robot1 replica's outputs (after P: output 1 = RC1, 2 = RC3, 3 = RC5, 4 = RC6):
tank — left wheels follow outputs 1, 2 and right wheels outputs 3, 4 (as on robot1); direct — a mixing ESC:
throttle on output 2 (RC3), steering on output 1 (RC1), left = throttle + steering, right = throttle - steering.
teleop then ARMs (SF), throttle 0.5 for 4 s, steering 0.5 for 3 s, DISARM; outputs and ground speed from an
observer on TCP 5763 (teleop and robot_setup on 5762).
"""
import argparse
import json
import os
import sys
import tempfile
import threading
import time

if __name__ == '__main__':      # before numpy / pymavlink are imported (pixi MKL, one clear line if missing)
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from robot.control_input import MappingStore  # noqa: E402
from robot.joystick import FakeJoystickSource  # noqa: E402
from tests.test_control_input import ARM, GUID, STR, THR, TX12, mapping  # noqa: E402
from tools import robot_setup, teleop  # noqa: E402
from tools.sim.rc_override_probe import Observer, wait_ready  # noqa: E402

MOVED_US = 20
TANK_SIDES = {'left': (1, 2), 'right': (3, 4)}
DIRECT_OUT = {'throttle': 2, 'steering': 1}


def letter(value):
    return 'в' if value >= MOVED_US else 'н' if value <= -MOVED_US else 'с'


def wheels(mixing, moved):
    """The answer «ліві, праві» from {output: deviation from 1500} (see the module doc)."""
    if mixing == 'tank':
        sides = []
        for side in ('left', 'right'):
            values = [moved.get(o, 0) for o in TANK_SIDES[side]]
            sides.append(max(values, key=abs))
        return letter(sides[0]) + letter(sides[1])
    thr, st = moved.get(DIRECT_OUT['throttle'], 0), moved.get(DIRECT_OUT['steering'], 0)
    return letter(thr + st) + letter(thr - st)


class Probe:
    def __init__(self, a, log):
        self.a, self.log = a, log
        self.obs = Observer(a.observer)
        self.folder = tempfile.mkdtemp()
        self.since = time.perf_counter()
        self.qa = []

    def moved(self, since):
        moved = {}
        for _t, values in self.obs.since('servo', since):
            for i, v in enumerate(values, 1):
                if v and abs(v - 1500) > abs(moved.get(i, 0)):
                    moved[i] = v - 1500
        return moved

    def ask(self, question):
        if 'що робили колеса' in question:
            moved = self.moved(self.since)
            answer = wheels(self.a.mixing, moved)
        elif 'сильніший' in question:
            answer = 'так'
        elif 'мертвої зони' in question:
            answer = 'ні'
        else:
            answer = 'так'
        self.qa.append((question.strip(), answer))
        self.log('Q: {} -> {}'.format(question.strip(), answer))
        self.since = time.perf_counter()
        return answer

    def say(self, text):
        self.log('  ' + text)
        self.said.append(text)
        if ' %): ' in text:                 # «газ уперед (30 %): RC3 1620 ...» comes right before the pulse
            self.since = time.perf_counter()

    def check(self):
        a = self.a
        self.said = []
        roles = (['--throttle', a.throttle, '--steering', a.steering] if a.mixing == 'direct'
                 else ['--left', a.left, '--right', a.right])
        argv = ['tcp:127.0.0.1:5762', '--mapping-dir', self.folder, '--manual', a.mixing, *roles, '--check',
                '--pulse', str(a.pulse)]
        self.log('robot_setup ' + ' '.join(argv))
        t0 = time.perf_counter()
        code = robot_setup.main(argv, ask=self.ask, say=self.say)
        return {'argv': argv, 'exit': code, 'seconds': round(time.perf_counter() - t0, 1), 'qa': self.qa,
                'said': self.said}

    def drive(self):
        MappingStore(self.folder).save(mapping())
        fake = FakeJoystickSource()
        fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
            fake.set_axis(GUID, index, value)
        journal = os.path.join(self.folder, 'journal.jsonl')
        out = []
        args = teleop.parse_args(['tcp_client', '127.0.0.1', '5762', '--mapping-dir', self.folder, '--no-tailscale',
                                  '--journal', journal])
        tool = teleop.TeleopTool(args, write=out.append, keys=lambda: None, joystick_factory=lambda: fake,
                                 in_place=False)
        thread = threading.Thread(target=tool.run, daemon=True)
        thread.start()
        result = {}
        try:
            deadline = time.perf_counter() + 60
            while time.perf_counter() < deadline and (tool._config is None or
                                                       tool.teleop._plan_now() is None or
                                                       tool.teleop._plan_now().method != 'rc_override'):
                time.sleep(0.1)
            plan = tool.teleop._plan_now()
            result['plan'] = None if plan is None else {'method': plan.method, 'arm': plan.arm,
                                                        'ack_needed': plan.ack_needed}
            if plan is not None and plan.ack_needed:
                tool.ack_store.ack(tool._config.key)        # the link-loss risk, if the audit asks
                tool._replan()
            time.sleep(1.0)
            fake.set_axis(GUID, ARM, 1.0)
            time.sleep(1.0)
            for name, axis, seconds in (('throttle', THR, 4.0), ('steering', STR, 3.0)):
                t0 = time.perf_counter()
                fake.set_axis(GUID, axis, 0.5)
                time.sleep(seconds)
                fake.set_axis(GUID, axis, 0.0)
                result[name] = {'outputs': self.moved(t0 + 0.5),
                                'speed_max': round(max((s for _t, s in self.obs.since('speed', t0)), default=0.0), 2)}
                time.sleep(1.5)
            fake.set_axis(GUID, ARM, -1.0)
            time.sleep(1.0)
        finally:
            tool._quit.set()
            thread.join(10)
        texts = []
        try:
            with open(journal, encoding='utf-8') as f:
                texts = [json.loads(line)['text'] for line in f if line.strip()]
        except (OSError, ValueError) as exc:
            self.log('journal unreadable: {}'.format(exc))
        result['journal'] = [t for t in texts if 'мапінг каналів RC' in t or 'ARM' in t or 'нейтраль' in t]
        return result

    def run(self):
        if not wait_ready(self.obs, self.log):
            return None
        return {'mixing': self.a.mixing, 'check': self.check(), 'drive': self.drive()}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('--observer', default='tcp:127.0.0.1:5763')
    p.add_argument('--mixing', choices=('direct', 'tank'), required=True)
    p.add_argument('--throttle', default='3')
    p.add_argument('--steering', default='1')
    p.add_argument('--left', default='1,3')
    p.add_argument('--right', default='5,6')
    p.add_argument('--pulse', type=float, default=1.0)
    p.add_argument('--out', default='')
    a = p.parse_args(argv)

    def log(text):
        print('{:.1f} {}'.format(time.perf_counter(), text).encode('ascii', 'backslashreplace').decode(), flush=True)
    result = Probe(a, log).run()
    if result is None:
        return 1
    if a.out:
        os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
        with open(a.out, 'w', encoding='utf-8') as f:
            json.dump(result, f, indent=1, ensure_ascii=False)
    return 0 if result['check']['exit'] == 0 else 2


if __name__ == '__main__':
    sys.exit(main())
