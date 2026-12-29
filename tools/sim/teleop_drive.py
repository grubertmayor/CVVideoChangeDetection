"""SITL drive through tools/teleop itself (S6.7.7): connect, audit, optional P fix, stand test, drive, DISARM, cut.

    python -m tools.sim.teleop_drive --out .sim/drive/classic.json                       # SITL running
    python -m tools.sim.teleop_drive --stand --left 1 --right 3 --out .sim/drive/p2.json
    python -m tools.sim.teleop_drive --stand --fix --left 1,2 --right 3,4 --out .sim/drive/r1.json
    python -m tools.sim.teleop_drive --rc-mapping-from DIR --out .sim/drive/s94.json  # S9.4: robot_setup --from-params

TeleopTool runs as in the console, with a fake TX12 (FakeJoystickSource) and keys typed by this script; the
observer (255/190 on --observer, as rc_override_probe) reads SERVO_OUTPUT_RAW, VFR_HUD and HEARTBEAT at 25 Hz.
Steps: wait for the robot summary and the link-loss audit in the journal; --fix: P, then «так»; a risk prompt is
answered «так»; --stand: S, the wizard's questions answered from the outputs seen during each pulse (outputs in
--left are the left side, --right the right side; above trim = forward); ARM (SF up), throttle --throttle for
4 s, DISARM (SF down), ARM again, throttle for 3 s, then the link cut (teleop's link sends nothing, as a dead
modem) for --cut-s; then back, SF down, q. Times in the JSON are from the DISARM / the cut.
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
from tools import teleop  # noqa: E402
from tools.sim.rc_override_probe import Observer, fmt_state, wait_ready  # noqa: E402

MOVED_US = 20          # an output this far from 1500 counts as driven


class Keys:
    """keys() for TeleopTool: the characters typed by this script, one per call."""

    def __init__(self):
        self._lock = threading.Lock()
        self._queue = []

    def type(self, text):
        with self._lock:
            self._queue.extend(text)

    def __call__(self):
        with self._lock:
            return self._queue.pop(0) if self._queue else None


class Drive:
    def __init__(self, a, log):
        self.a, self.log = a, log
        self.obs = Observer(a.observer) if isinstance(a.observer, str) else a.observer
        self.keys = Keys()
        self.out = []
        self.result = {'args': vars(a)}
        folder = tempfile.mkdtemp()
        MappingStore(folder).save(mapping())
        if a.rc_mapping_from:                      # S9.4: the RC mapping saved by robot_setup --from-params
            import shutil
            shutil.copy(os.path.join(a.rc_mapping_from, 'rc_mapping.json'), folder)
        self.fake = FakeJoystickSource()
        self.fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
            self.fake.set_axis(GUID, index, value)
        host, port = a.device.rsplit(':', 1)
        args = teleop.parse_args(['tcp_client', host, port, '--mapping-dir', folder, '--no-tailscale'])
        if getattr(a, 'settings', None) is not None:             # S17: any LinkSettings (tools.sim.sitl_net)
            args.settings, args.rate = a.settings, teleop.rate_for(a.settings.transport)
        self.tool = teleop.TeleopTool(args, write=self.out.append, keys=self.keys,
                                      joystick_factory=lambda: self.fake, in_place=False)

    # -- helpers ------------------------------------------------------------------------------------
    def journal(self):
        return [e.text for e in self.tool.journal.entries()]

    def wait(self, cond, timeout, what):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            if cond():
                return True
            time.sleep(0.05)
        self.log('timeout: ' + what)
        return False

    def prompt(self):
        line = self.tool._line
        return line[0] if line else None

    def answer(self, text):
        self.keys.type(text + '\r')
        self.wait(lambda: self.prompt() is None or self.tool._typed, 2, 'answer taken')
        time.sleep(0.2)

    def outputs_moved(self, since):
        """{output: max deviation from 1500} over the servo samples since `since`."""
        moved = {}
        for _t, values in self.obs.since('servo', since):
            for i, v in enumerate(values, 1):
                if v and abs(v - 1500) >= MOVED_US and abs(v - 1500) > abs(moved.get(i, 0)):
                    moved[i] = v - 1500
        return moved

    def speed_max(self, since):
        return max((s for _t, s in self.obs.since('speed', since)), default=0.0)

    # -- steps --------------------------------------------------------------------------------------
    def connect(self):
        self.thread = threading.Thread(target=self.tool.run, daemon=True)
        self.thread.start()
        self.wait(lambda: any(t.startswith('Робот:') for t in self.journal()), 30, 'robot summary')
        self.wait(lambda: any('обриві' in t or 'Обрив' in t for t in self.journal()), 10, 'audit')
        time.sleep(0.5)
        self.result['summary'] = [t for t in self.journal() if t.startswith('Робот:')]
        self.result['audit'] = [t for t in self.journal() if 'обриві' in t or t.startswith('Обрив')]
        self.result['plan'] = str(self.tool.teleop._plan_now())
        self.log('summary: {}'.format(self.result['summary']))
        self.log('audit: {}'.format(self.result['audit']))

    def accept_risk(self):
        if self.prompt() and 'може їхати далі' in self.prompt():
            self.answer('так')
            self.result['risk_accepted'] = True

    def fix(self):
        self.accept_risk()
        self.keys.type('p')
        if not self.wait(lambda: self.prompt() and 'Введіть «так»' in self.prompt(), 5, 'P prompt'):
            return
        self.result['fix_text'] = [ln for ln in ''.join(self.out).splitlines() if '→' in ln]
        n = len(self.journal())
        self.answer('так')
        self.wait(lambda: any('Параметри обриву записано' in t for t in self.journal()[n:]), 20, 'fix written')
        self.wait(lambda: any(t.startswith('При обриві') for t in self.journal()[n:]), 20, 'new audit')
        time.sleep(1.0)
        self.result['fix_journal'] = self.journal()[n:]
        self.log('fix: {}'.format(self.result['fix_journal']))

    def stand(self):
        self.accept_risk()
        self.keys.type('s')
        left, right = set(self.a.left), set(self.a.right)
        pulse_since = time.perf_counter()
        asked = []
        deadline = time.perf_counter() + 120
        while time.perf_counter() < deadline and (self.tool._stand is not None or not asked):
            q = self.prompt()
            if q is None or (asked and asked[-1] == q and self.tool._line is not None and self.tool._typed):
                time.sleep(0.05)
                continue
            asked.append(q)
            if 'Колеса в повітрі' in q:
                reply = 'так'
            elif 'які колеса крутились' in q:
                moved = self.outputs_moved(pulse_since)
                sides = {'л' if o in left else 'п' if o in right else '?' for o in moved}
                reply = 'н' if not moved else ('о' if sides >= {'л', 'п'} else sides.pop())
                self._moved = moved
            elif 'у який бік' in q:
                reply = 'в' if max(self._moved.values(), key=abs) > 0 else 'н'
            elif 'Обидві сторони крутились уперед' in q:
                moved = self.outputs_moved(pulse_since)
                reply = 'так' if all(moved.get(o, 0) > 0 for o in left | right if o in moved) and moved else 'ні'
            elif 'повернув би вправо' in q:
                moved = self.outputs_moved(pulse_since)
                ok = moved and all(moved.get(o, 0) > 0 for o in left if o in moved) and \
                    all(moved.get(o, 0) < 0 for o in right if o in moved)
                reply = 'так' if ok else 'ні'
            else:
                reply = ''
            self.log('stand: {} -> {}'.format(q.strip()[:70], reply))
            self.answer(reply)
            pulse_since = time.perf_counter()
        self.result['stand'] = [ln for ln in ''.join(self.out).splitlines() if 'Мапінг' in ln or 'мапінг' in ln]
        self.result['plan_after_stand'] = str(self.tool.teleop._plan_now())
        self.log('stand: {}'.format(self.result['stand']))

    def arm(self, on):
        self.fake.set_axis(GUID, ARM, 1.0 if on else -1.0)

    def drive(self):
        a = self.a
        self.accept_risk()
        self.arm(True)
        time.sleep(1.0)
        self.result['after_arm'] = {'state': fmt_state(self.obs), 'teleop': self.tool.teleop.status().last_command}
        t0 = time.perf_counter()
        self.fake.set_axis(GUID, THR, a.throttle)
        time.sleep(4.0)
        self.result['drive'] = {'speed_max': round(self.speed_max(t0), 2), 'state': fmt_state(self.obs),
                                'outputs': self.outputs_moved(time.perf_counter() - 1.0),
                                'sent': self.tool.teleop.status().last_rc or self.tool.teleop.status().last_fields}
        self.log('drive: {}'.format(self.result['drive']))
        # DISARM while driving
        t_dis = time.perf_counter()
        self.arm(False)
        time.sleep(3.0)
        self.result['disarm'] = self.stop_times(t_dis)
        self.fake.set_axis(GUID, THR, 0.0)
        self.log('disarm: {}'.format(self.result['disarm']))
        # drive again, then cut the link
        time.sleep(1.0)
        self.arm(True)
        time.sleep(1.0)
        self.fake.set_axis(GUID, THR, a.throttle)
        time.sleep(3.0)
        link = self.tool.link
        real_send = link.send
        t_cut = time.perf_counter()
        link.send = lambda *args, **kw: False                       # nothing leaves teleop: a dead modem
        time.sleep(a.cut_s)
        self.result['cut'] = self.stop_times(t_cut)
        self.result['cut']['speed_end'] = round(self.obs.last('speed')[1], 2) if self.obs.last('speed') else None
        self.log('cut: {}'.format(self.result['cut']))
        link.send = real_send
        self.fake.set_axis(GUID, THR, 0.0)
        time.sleep(1.5)
        self.arm(False)
        time.sleep(1.0)

    def stop_times(self, t0):
        """When the outputs stopped being driven and the speed fell under 0.1 m/s, after t0; the state now."""
        servo = self.obs.since('servo', t0)
        idle = [t for t, v in servo if all(not x or abs(x - 1500) < MOVED_US for x in v)]
        moving = [t for t, s in self.obs.since('speed', t0) if s >= 0.1]
        stopped = [t for t, s in self.obs.since('speed', t0) if s < 0.1 and (not moving or t > moving[-1])]
        return {'outputs_idle_s': round(idle[0] - t0, 2) if idle else None,
                'stopped_s': round(stopped[0] - t0, 2) if stopped else None,
                'last_moving_s': round(moving[-1] - t0, 2) if moving else None,
                'state': fmt_state(self.obs),
                'texts': [x[1] for x in self.obs.since('texts', t0)]}

    def quit(self):
        self.keys.type('q')
        self.thread.join(10)
        self.result['journal'] = self.journal()
        self.obs.close()


def run(a, log=print):
    d = Drive(a, log)
    if not wait_ready(d.obs, log):
        return 2
    d.connect()
    if a.fix:
        d.fix()
    if a.stand:
        d.stand()
    d.drive()
    d.quit()
    if a.out:
        os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
        with open(a.out, 'w', encoding='utf-8') as f:
            json.dump(d.result, f, ensure_ascii=False, indent=1, default=str)
    return 0


def int_list(text):
    return [int(x) for x in text.split(',') if x.strip()]


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('--device', default='127.0.0.1:5762', help='teleop: SITL TCP HOST:PORT (default 127.0.0.1:5762)')
    p.add_argument('--observer', default='tcp:127.0.0.1:5763', help='observer (default tcp:127.0.0.1:5763)')
    p.add_argument('--stand', action='store_true', help='run the stand test (S) first')
    p.add_argument('--fix', action='store_true', help='press P and type «так» first')
    p.add_argument('--left', type=int_list, default=[1], help='left-side outputs (default 1)')
    p.add_argument('--right', type=int_list, default=[3], help='right-side outputs (default 3)')
    p.add_argument('--throttle', type=float, default=0.5, help='stick throttle while driving (default 0.5)')
    p.add_argument('--cut-s', type=float, default=8.0, help='link cut duration (default 8 s)')
    p.add_argument('--out', default='', help='JSON result file')
    p.add_argument('--rc-mapping-from', default='', metavar='DIR',
                   help='S9.4: copy rc_mapping.json from this robot settings folder (e.g. robot_setup --from-params)')
    return p.parse_args(argv)


if __name__ == '__main__':
    sys.exit(run(parse_args()))
