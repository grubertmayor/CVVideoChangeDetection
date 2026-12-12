"""SITL: jerky control on a weak link, measured (S6.8.4). teleop drives smooth throttle ramps through lossy_relay;
an observer straight on SITL (not through the relay) sees the true RC inputs / outputs; every output dropout is
classified.

    python -m tools.sim.jerk_probe --profile bad --seconds 120 --out .sim/jerk/bad.json
    python -m tools.sim.jerk_probe --relay-args "--outage-every 12 --outage-min 0.7 --outage-max 3" ...

SITL runs the robot1 replica after P (RCIN1/3/5/6Scaled, SERVO_RC_FS_MSK 53, no receiver; .sim/r1_fixed.parm).
The relay is started here (tools.sim.lossy_relay, UDP 14570 -> SITL SERIAL2 tcp 5763); teleop is TeleopTool with
a fake TX12 (as tools.sim.teleop_drive) and the user's mapping: direct, throttle RC3, steering RC1. The throttle
stick goes smoothly between --low and --high (triangle, --period s): it never stands still and is never 0, so
- an RC3 input that stops changing for GAP_MIN_S or more is a gap in what reached the robot (the uplink),
- an output at trim (|SERVO2 - 1500| <= 3) is a dropout: the robot drove trim while the stick was not centred.
Each dropout's cause: the uplink gap before it (>= RC_FS_TIMEOUT x 0.9: RC failsafe), our own send stall (teleop's
record, sent_age > 0.2 s), trim sent by teleop itself, RC3_DZ (sent within it), else other. Also: teleop's own journal lines about it.
--param NAME=VALUE (repeatable) is set on SITL before the run (and restored after) to try a fix.
"""
import argparse
import csv
import json
import os
import subprocess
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
from robot.rc_override import ChannelMap, RcMapping, RcMappingStore  # noqa: E402
from tests.test_control_input import ARM, GUID, STR, THR, TX12, mapping  # noqa: E402
from tools import teleop  # noqa: E402
from tools.sim.rc_override_probe import Observer, wait_ready  # noqa: E402

GAP_MIN_S = 0.2
SAME_US = 3
THROTTLE_RC, THROTTLE_OUT = 3, 2           # robot1 replica after P: SERVO2 = RCIN3Scaled
LOOP_STALL_S = 0.2
LEAD_IN_S = 3.0


def triangle(t, low, high, period):
    phase = (t % period) / period
    return low + (high - low) * (2 * phase if phase < 0.5 else 2 - 2 * phase)


def intervals(samples, pred, min_len=0.0):
    """[(start, end)] where pred(value) holds for consecutive samples [(t, value)]."""
    out, start, last = [], None, None
    for t, v in samples:
        if pred(v):
            if start is None:
                start = t
            last = t
        elif start is not None:
            out.append((start, t))
            start = None
    if start is not None:
        out.append((start, last))
    return [(a, b) for a, b in out if b - a >= min_len]


def input_gaps(rc_samples, rc_index, min_len):
    """[(start, end)] where the RC input stood still (no override arrived): consecutive equal values."""
    gaps, start, prev = [], None, None
    for t, values in rc_samples:
        v = values[rc_index - 1]
        if prev is not None and v == prev[1]:
            if start is None:
                start = prev[0]
        else:
            if start is not None and t - start >= min_len:
                gaps.append((start, t))
            start = None
        prev = (t, v) if (prev is None or v != prev[1]) else prev
    return gaps


def classify(drop, gaps, record, fs_timeout, dz, t0):
    """The cause of a dropout (start, end) from the uplink gaps before it and teleop's record."""
    start, _end = drop
    before = [g for g in gaps if g[0] <= start + 0.05 and g[1] >= start - 0.3]
    longest = max((g[1] - g[0] for g in before), default=0.0)
    if longest >= fs_timeout * 0.9:
        return 'link_gap_failsafe', longest
    rows = [r for r in record if abs(r['t'] + t0 - start) <= 0.15]
    if any(r['sent_age'] is not None and r['sent_age'] > LOOP_STALL_S for r in rows):
        return 'loop_stall', longest
    sent = [r['rc3'] for r in rows if r['rc3'] is not None]
    if sent and all(abs(s - 1500) <= SAME_US for s in sent):
        return 'teleop_trim', longest              # we sent trim ourselves (e.g. confirming the robot)
    if sent and all(abs(s - 1500) <= dz for s in sent):
        return 'rc_dz', longest
    return 'other', longest


class Probe:
    def __init__(self, a, log):
        self.a, self.log = a, log
        self.obs = Observer(a.observer)
        self.out = []
        folder = tempfile.mkdtemp()
        self.folder = folder
        MappingStore(folder).save(mapping())
        self.fake = FakeJoystickSource()
        self.fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
            self.fake.set_axis(GUID, index, value)
        self.record = os.path.join(folder, 'run.csv')
        self.journal = os.path.join(folder, 'journal.jsonl')
        args = teleop.parse_args(['udp_client', '127.0.0.1', str(a.relay_port), '--mapping-dir', folder,
                                  '--no-tailscale', '--record', self.record, '--journal', self.journal])
        self.tool = teleop.TeleopTool(args, write=self.out.append, keys=lambda: None,
                                      joystick_factory=lambda: self.fake, in_place=False)
        self.relay = None
        self.saved_params = {}

    def start_relay(self):
        cmd = [sys.executable, '-m', 'tools.sim.lossy_relay', '--listen', 'udp:{}'.format(self.a.relay_port),
               '--target', self.a.target, '--quiet', '--seed', str(self.a.seed)]
        if self.a.profile:
            cmd += ['--profile', self.a.profile]
        cmd += self.a.relay_args.split()
        self.log('relay: ' + ' '.join(cmd[2:]))
        self.relay = subprocess.Popen(cmd, cwd=os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))))

    def set_params(self):
        for spec in self.a.param:
            name, value = spec.split('=')
            self.obs.m.mav.param_request_read_send(1, 1, name.encode(), -1)
            time.sleep(0.3)
            with self.obs.lock:
                self.saved_params[name] = self.obs.params.get(name)
            got = self.obs.set_param(name, float(value))
            self.log('param {} {} -> {} ({})'.format(name, self.saved_params[name], value, got))

    def restore_params(self):
        for name, value in self.saved_params.items():
            if value is not None:
                self.obs.set_param(name, value)

    def run(self):
        a = self.a
        if not wait_ready(self.obs, self.log):
            return None
        self.set_params()
        self.start_relay()
        thread = threading.Thread(target=self.tool.run, daemon=True)
        thread.start()
        try:
            t_wait = time.perf_counter()
            deadline = t_wait + 150
            while time.perf_counter() < deadline and (self.tool._config is None or
                                                       'повторю' in self.tool._config.outputs.reason):
                time.sleep(0.1)
            config = self.tool._config
            if config is None:
                self.log('no configuration read through the relay: ' + ''.join(self.out)[-1500:])
                return None
            self.log('configuration read in {:.1f} s'.format(time.perf_counter() - t_wait))
            RcMappingStore(self.folder).save(config.key, RcMapping('direct', (
                ChannelMap(THROTTLE_RC, 'throttle', 1100, 1500, 1900), ChannelMap(1, 'steering', 1100, 1500, 1900)),
                verified=True, source='user'))
            self.tool.ack_store.ack(config.key)
            self.tool._replan()
            time.sleep(1.0)
            self.fake.set_axis(GUID, ARM, 1.0)
            time.sleep(1.0)
            t_ramp = time.perf_counter()
            t_start = t_ramp + LEAD_IN_S         # measured after the first round trip on the weak link
            while time.perf_counter() - t_start < a.seconds:
                self.fake.set_axis(GUID, THR, triangle(time.perf_counter() - t_ramp, a.low, a.high, a.period))
                time.sleep(0.02)
            t_end = time.perf_counter()
            self.fake.set_axis(GUID, THR, 0.0)
            time.sleep(0.5)
            self.fake.set_axis(GUID, ARM, -1.0)
            time.sleep(0.5)
        finally:
            self.tool._quit.set()
            thread.join(10)
            if self.relay is not None:
                self.relay.terminate()
                self.relay.wait(5)
            self.restore_params()
        result = self.analyse(t_start, t_end, config)
        if self.a.out:                                   # the teleop record and journal next to the result
            import shutil
            base = os.path.splitext(self.a.out)[0]
            shutil.copy(self.record, base + '.record.csv')
            shutil.copy(self.journal, base + '.journal.jsonl')
        return result

    def analyse(self, t_start, t_end, config):
        params = config.params
        fs = float(params.get('RC_FS_TIMEOUT', 1.0))
        for spec in self.a.param:
            name, value = spec.split('=')
            if name == 'RC_FS_TIMEOUT':
                fs = float(value)
        dz = int(params.get('RC{}_DZ'.format(THROTTLE_RC), 0) or 0)
        t0 = self.tool.t0
        with open(self.record, encoding='utf-8') as f:
            record = []
            for r in csv.DictReader(f):
                sent = dict(p.split(':') for p in r['rc_sent'].split()) if r['rc_sent'] else {}
                record.append({'t': float(r['t']), 'rc3': int(sent[str(THROTTLE_RC)]) if str(THROTTLE_RC) in sent
                               else None, 'sent_age': float(r['sent_age']) if r['sent_age'] else None,
                               'silence_ms': float(r['silence_ms']) if r['silence_ms'] else None,
                               'link': r['link'], 'thr_in': float(r['thr_in']), 'sending': r['sending'],
                               'blocked': r['blocked']})
        servo = [(t, v[THROTTLE_OUT - 1]) for t, v in self.obs.since('servo', t_start) if t <= t_end]
        rc = [(t, v) for t, v in self.obs.since('rc', t_start) if t <= t_end]
        drops = intervals(servo, lambda v: abs(v - 1500) <= SAME_US)
        gaps = input_gaps(rc, THROTTLE_RC, GAP_MIN_S)
        rows = []
        for d in drops:
            cause, gap = classify(d, gaps, record, fs, dz, t0)
            after = [v for t, v in servo if t > d[1]][:1]
            inside = [r for r in record if d[0] <= r['t'] + t0 <= d[1]]
            ours_trim = [r for r in inside if r['rc3'] is not None and abs(r['rc3'] - 1500) <= SAME_US]
            rows.append({'start_s': round(d[0] - t_start, 2), 'length_ms': round((d[1] - d[0]) * 1000),
                         'cause': cause, 'uplink_gap_ms': round(gap * 1000),
                         'jump_back_us': (after[0] - 1500) if after else None,
                         'we_sent_trim_ms': round(len(ours_trim) * 1000 / 20),
                         'link_states': sorted({r['link'] for r in inside}),
                         'blocked': sorted({r['blocked'] for r in inside if r['blocked']})})
        lengths = [g[1] - g[0] for g in gaps]
        bins = [(0.2, 0.5), (0.5, 1.0), (1.0, 1.5), (1.5, 3.0), (3.0, 99.0)]
        with open(self.journal, encoding='utf-8') as f:
            journal = [json.loads(line) for line in f if line.strip()]
        texts = [j.get('text', '') for j in journal]
        result = {
            'args': vars(self.a), 'rc_fs_timeout_s': fs, 'rc3_dz': dz, 'seconds': round(t_end - t_start, 1),
            'servo_samples': len(servo), 'rc_samples': len(rc),
            'uplink_gaps': {'{}-{} s'.format(lo, hi): sum(1 for x in lengths if lo <= x < hi) for lo, hi in bins},
            'uplink_gap_max_s': round(max(lengths, default=0.0), 2),
            'dropouts': rows,
            'dropouts_by_cause': {c: sum(1 for r in rows if r['cause'] == c) for c in sorted({r['cause'] for r in rows})},
            'dropout_time_s': round(sum(r['length_ms'] for r in rows) / 1000.0, 2),
            'teleop_journal': [t for t in texts if 'упав у нейтраль' in t or 'обрив' in t and 'RC_FS_TIMEOUT' in t],
            'record_max_sent_age_s': max((r['sent_age'] or 0 for r in record), default=0),
        }
        return result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('--observer', default='tcp:127.0.0.1:5762', help='SITL port straight (not through the relay)')
    p.add_argument('--target', default='tcp:127.0.0.1:5763', help='SITL port behind the relay')
    p.add_argument('--relay-port', type=int, default=14570)
    p.add_argument('--profile', default='', help='lossy_relay --profile (bad, lte_weak, ...)')
    p.add_argument('--relay-args', default='', help='more lossy_relay options, e.g. "--outage-every 12"')
    p.add_argument('--seed', type=int, default=1)
    p.add_argument('--seconds', type=float, default=120.0)
    p.add_argument('--low', type=float, default=0.25)
    p.add_argument('--high', type=float, default=0.8)
    p.add_argument('--period', type=float, default=8.0)
    p.add_argument('--param', action='append', default=[], metavar='NAME=VALUE')
    p.add_argument('--out', default='')
    a = p.parse_args(argv)

    def log(text):
        print('{:.1f} {}'.format(time.perf_counter(), text), flush=True)
    result = Probe(a, log).run()
    if result is None:
        return 1
    text = json.dumps(result, indent=1, ensure_ascii=False)
    if a.out:
        os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
        with open(a.out, 'w', encoding='utf-8') as f:
            f.write(text)
    print(json.dumps(result, indent=1))                  # ASCII: a Windows console cannot print every letter
    return 0


if __name__ == '__main__':
    sys.exit(main())
