"""S6.9.4: drive through a network outage and a stuck robot server, as robot1 on 2026-12-12 (TCP to the companion's
MAVLink bridge, Wi-Fi off / on).

    python -m tools.sim.reconnect_drive --target tcp:127.0.0.1:5762 --link tcp --case outage --out .sim/rc/x.json
    python -m tools.sim.reconnect_drive --target fake --link udp --case outage

TeleopTool runs as in the console (fake TX12) and connects to a relay in this script; the relay forwards to the
robot (SITL on --target, or `fake`: tools.fake_robot started here with robot1's outputs RCIN1/3/5/6). Session 1 only
learns the robot's key: the verified direct mapping of robot1 (RC3 throttle, RC1 steering, dead band 40 %) and the
operator's link-loss «так» are saved for it, as after robot1's stand test. Session 2: ARM, throttle 0.6 for 5 s,
then the case:

- outage: --outage-s of nothing in either direction; on TCP the relay neither reads nor accepts (what teleop sends
  waits in the TCP buffers), on UDP it drops every datagram. The operator lets the stick go 2 s into it.
- stuck: the robot's bridge stops serving its connection for --outage-s and serves only new connections after
  (robot1's second loss: the old socket stayed open, nothing came back).

Then the stick goes forward again (throttle 0.6, --after-s): the relay counts the RC overrides that reach the robot
after the outage with the stick still at the centre (stale forward commands), when teleop's commands follow the stick
again, the mapping and ARM state from the journal and teleop status.
"""
import argparse
import json
import os
import select
import socket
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
from tests.test_control_input import ARM, GUID, STR, THR, TX12, mapping  # noqa: E402
from tools import teleop  # noqa: E402
from tools.mavlink_v2 import mavlink  # noqa: E402

FORWARD_US = 1550        # RC3 above this: a forward command
ROBOT1_OUTPUTS = ['SERVO1_FUNCTION=51', 'SERVO2_FUNCTION=53', 'SERVO3_FUNCTION=55', 'SERVO4_FUNCTION=56',
                  'RC1_DZ=30', 'RC3_DZ=30', 'RC_OVERRIDE_TIME=3', 'RC_FS_TIMEOUT=1']


def clock():
    return time.perf_counter()


class Relay:
    """teleop <-> robot (TCP to the robot). mode 'pass' | 'outage' | 'stuck'. Logs every RC override it hands to the
    robot (t, chan1, chan3) and every SERVO_OUTPUT_RAW it hands to teleop (t, servo1..4)."""

    def __init__(self, target, link):
        self.link = link
        host, port = target
        self.up = socket.create_connection((host, port), timeout=5)
        self.up.settimeout(5.0)            # select says when to read; a send waits for room, never cuts a frame
        if link == 'tcp':
            self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server.bind(('127.0.0.1', 0))
            self.server.listen(4)
        else:
            self.server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.server.bind(('127.0.0.1', 0))
        self.server.setblocking(False)
        self.port = self.server.getsockname()[1]
        self.client, self.client_addr = None, None
        self.dead = []                    # 'stuck': connections never served again (kept open: half-open)
        self.mode = 'pass'
        self.failed = None                # the robot's connection closed or failed: the run is invalid
        self.accepted = 0
        self.overrides, self.servo = [], []
        self.lock = threading.Lock()
        self._to_robot = mavlink.MAVLink(None)
        self._to_teleop = mavlink.MAVLink(None)
        self._to_robot.robust_parsing = self._to_teleop.robust_parsing = True
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def set_mode(self, mode):
        with self.lock:
            if mode == 'stuck' and self.client is not None and self.link == 'tcp':
                self.dead.append(self.client)     # this connection is never served again
                self.client = None
            self.mode = mode

    def _parse(self, mav, data, now):
        try:
            msgs = mav.parse_buffer(data) or []
        except mavlink.MAVError:
            return
        for m in msgs:
            kind = m.get_type()
            if kind == 'RC_CHANNELS_OVERRIDE':
                self.overrides.append((now, m.chan1_raw, m.chan3_raw))
            elif kind == 'SERVO_OUTPUT_RAW':
                self.servo.append((now, (m.servo1_raw, m.servo2_raw, m.servo3_raw, m.servo4_raw)))

    def _run(self):
        while not self._stop.is_set() and self.failed is None:
            with self.lock:
                mode, client = self.mode, self.client
            socks = [self.up]
            if mode != 'outage' or self.link == 'udp':
                socks.append(self.server)
            if client is not None and mode == 'pass':
                socks.append(client)
            try:
                ready, _, _ = select.select(socks, [], [], 0.05)
            except OSError as exc:
                print('relay: select failed: {}'.format(exc), file=sys.stderr)
                time.sleep(0.05)
                continue
            now = clock()
            for s in ready:
                if s is client and self.client is not client:
                    continue                                # replaced by a new connection this round
                try:
                    self._ready(s, mode, now)
                except OSError as exc:
                    if s is self.up:
                        self.failed = 'robot connection: {}'.format(exc)
                        print('relay: {}'.format(self.failed), file=sys.stderr)
                        break
                    if s is not self.server:
                        with self.lock:
                            if self.client is s:       # the accept above may have replaced it already
                                self.client = None
                        s.close()
                    else:
                        print('relay: {}'.format(exc), file=sys.stderr)

    def _ready(self, s, mode, now):
        if s is self.up:
            data = self.up.recv(65536)
            if not data:
                raise OSError('robot closed')
            if mode != 'pass':
                return                                      # the network is down / the bridge sends nothing
            with self.lock:
                client, addr = self.client, self.client_addr
            if client is not None:
                self._parse(self._to_teleop, data, now)
                client.sendall(data)
            elif self.link == 'udp' and addr is not None:
                self._parse(self._to_teleop, data, now)
                self.server.sendto(data, addr)
        elif s is self.server and self.link == 'tcp':
            conn, _addr = self.server.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                if self.client is not None:
                    self.client.close()                     # one client: the newest wins
                self.client, self.accepted = conn, self.accepted + 1
                if mode == 'stuck':
                    self.client = None
                    self.dead.append(conn)                  # the kernel accepted it; the bridge never serves it
        elif s is self.server:
            data, addr = self.server.recvfrom(65536)
            if mode != 'pass':
                return
            with self.lock:
                self.client_addr = addr
            self._parse(self._to_robot, data, now)
            self.up.sendall(data)
        else:
            data = s.recv(65536)
            if not data:
                raise OSError('teleop closed')
            self._parse(self._to_robot, data, now)
            self.up.sendall(data)

    def close(self):
        self._stop.set()
        self.thread.join(2)
        for s in [self.up, self.server, self.client] + self.dead:
            if s is not None:
                try:
                    s.close()
                except OSError as exc:
                    print('relay: close: {}'.format(exc), file=sys.stderr)


class Keys:
    def __init__(self):
        self._lock = threading.Lock()
        self._queue = []

    def type(self, text):
        with self._lock:
            self._queue.extend(text)

    def __call__(self):
        with self._lock:
            return self._queue.pop(0) if self._queue else None


class Session:
    def __init__(self, relay, folder, link):
        self.out, self.keys = [], Keys()
        self.fake = FakeJoystickSource()
        self.fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
            self.fake.set_axis(GUID, index, value)
        kind = 'tcp_client' if link == 'tcp' else 'udp_client'
        args = teleop.parse_args([kind, '127.0.0.1', str(relay.port), '--mapping-dir', folder, '--no-tailscale'])
        self.tool = teleop.TeleopTool(args, write=self.out.append, keys=self.keys,
                                      joystick_factory=lambda: self.fake, in_place=False)
        self.thread = threading.Thread(target=self.tool.run, daemon=True)
        self.thread.start()

    def journal(self):
        return [e.text for e in self.tool.journal.entries()]

    def wait(self, cond, timeout):
        deadline = clock() + timeout
        while clock() < deadline:
            if cond():
                return True
            time.sleep(0.05)
        return False

    def key(self):
        config = getattr(self.tool, '_config', None)
        return config.key if config is not None else None

    def quit(self):
        self.keys.type('q')
        self.thread.join(15)


def start_target(a):
    if a.target != 'fake':
        host, port = a.target.split(':', 2)[1:]
        return (host, int(port)), None
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    cmd = [sys.executable, '-m', 'tools.fake_robot', '--quiet', '--listen', 'tcp:127.0.0.1:{}'.format(port),
           '--outputs', 'passthrough']
    for p in ROBOT1_OUTPUTS:
        cmd += ['--param', p]
    proc = subprocess.Popen(cmd, cwd=a.fake_cwd or None)
    deadline = clock() + 20
    while clock() < deadline:
        try:
            socket.create_connection(('127.0.0.1', port), timeout=0.5).close()
            return ('127.0.0.1', port), proc
        except OSError:
            time.sleep(0.2)
    proc.terminate()
    proc.wait(10)
    raise RuntimeError('fake_robot did not open port {} within 20 s'.format(port))


def run(a, log=print):
    from robot import link_loss_audit as loss_audit
    from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
    target, proc = start_target(a)
    if a.target == 'fake':
        time.sleep(0.5)                       # the probe connection above is gone
    folder = tempfile.mkdtemp()
    MappingStore(folder).save(mapping())
    result = {'args': vars(a), 'code': a.label}
    relay = None
    try:
        relay = Relay(target, a.link)
        # session 1: the robot's key; robot1's verified mapping and the link-loss «так» saved for it
        s1 = Session(relay, folder, a.link)
        if not s1.wait(lambda: s1.key() is not None, 60):
            log('session 1: no robot config: {}'.format(s1.journal()[-5:]))
            return 2
        key = s1.key()
        s1.quit()
        RcMappingStore(folder).save(key, RcMapping('direct', (
            ChannelMap(3, 'throttle', 1100, 1500, 1900, deadband=0.4),
            ChannelMap(1, 'steering', 1100, 1500, 1900, deadband=0.4)), verified=True, source='stand_test'))
        loss_audit.AckStore(folder).ack(key)
        result['key'] = key
        relay.close()
        time.sleep(1.0)
        relay = Relay(target, a.link)
        s = Session(relay, folder, a.link)
        if not s.wait(lambda: 'мапінг каналів RC (перевірка на підставці' in '\n'.join(s.journal()), 60):
            log('session 2: the verified mapping is not in use: {}'.format(s.journal()[-8:]))
            s.quit()
            return 3
        time.sleep(1.0)
        s.fake.set_axis(GUID, ARM, 1.0)
        time.sleep(1.5)
        s.fake.set_axis(GUID, THR, 0.6)
        time.sleep(5.0)
        driving = [x for x in relay.overrides if x[0] > clock() - 3.0]
        result['before'] = {'overrides_per_s': round(len(driving) / 3.0, 1),
                            'rc3_forward': sum(1 for x in driving if x[2] > FORWARD_US)}
        t0 = clock()
        relay.set_mode(a.case)
        time.sleep(2.0)
        s.fake.set_axis(GUID, THR, 0.0)                        # the operator lets go during the outage
        t_released = clock()
        time.sleep(max(0.0, a.outage_s - 2.0))
        relay.set_mode('pass')
        t_end = clock()
        time.sleep(3.0)
        after3 = [x for x in relay.overrides if x[0] >= t_end]
        stale = [x for x in after3 if x[2] > FORWARD_US]
        result['recovery'] = {
            'stale_forward_after': len(stale),
            'stale_forward_last_s': round(stale[-1][0] - t_end, 3) if stale else None,
            'overrides_first_100ms': sum(1 for x in after3 if x[0] < t_end + 0.1),
            'first_override_s': round(after3[0][0] - t_end, 3) if after3 else None,
            'stick_released_s_before_end': round(t_end - t_released, 1),
            'reconnects_accepted': relay.accepted,
        }
        log('recovery: {}'.format(result['recovery']))
        # drive on for --after-s: does control follow the stick?
        mark = len(s.journal())
        t_drive = clock()
        s.fake.set_axis(GUID, THR, 0.6)
        follow_at, rearmed = None, False
        while clock() < t_drive + a.after_s:
            recent = [x for x in relay.overrides if x[0] > clock() - 0.3]
            if follow_at is None and recent and all(x[2] > FORWARD_US for x in recent):
                follow_at = clock()
            if follow_at is None and not rearmed and clock() > t_drive + 10:
                s.fake.set_axis(GUID, ARM, -1.0)           # the operator re-arms (SF down, up)
                time.sleep(0.5)
                s.fake.set_axis(GUID, ARM, 1.0)
                rearmed = True
            time.sleep(0.1)
        window = [x for x in relay.overrides if x[0] >= t_drive + (follow_at - t_drive if follow_at else 0)]
        servo_window = [v for t, v in relay.servo if follow_at and t >= follow_at + 1.0]
        status = s.tool.teleop.status()
        journal = s.journal()[mark:]
        result['after'] = {
            'follows_stick_s': round(follow_at - t_drive, 2) if follow_at else None,
            'operator_rearmed': rearmed,
            'overrides_per_s': round(len(window) / max(0.1, clock() - (follow_at or t_drive)), 1),
            'rc3_forward_share': round(sum(1 for x in window if x[2] > FORWARD_US) / max(1, len(window)), 3),
            'servo2_driven_share': round(sum(1 for v in servo_window if v[1] > FORWARD_US) / max(1, len(servo_window)),
                                         3),
            'link': str(s.tool.link.state),
            'arm_refused': getattr(status, 'arm_refused', None),
            'guess': any('припущення' in t for t in journal),
            'mapping_changed': any('мапінг каналів RC змінився' in t for t in journal),
            'dropouts': sum(1 for t in journal if 'упав у нейтраль' in t),
            'reconnects_accepted': relay.accepted,
        }
        log('after: {}'.format(result['after']))
        s.fake.set_axis(GUID, THR, 0.0)
        s.fake.set_axis(GUID, ARM, -1.0)
        time.sleep(1.0)
        result['journal'] = s.journal()
        result['t0'] = t0
        s.quit()
        if relay.failed:
            log('invalid run: {}'.format(relay.failed))
            return 4
    finally:
        if relay is not None:
            relay.close()
        if proc is not None:
            proc.terminate()
            proc.wait(10)
    if a.out:
        os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
        with open(a.out, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=1, default=str)
    return 0


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('--target', default='tcp:127.0.0.1:5762', help='tcp:HOST:PORT (SITL) or fake (default SITL 5762)')
    p.add_argument('--link', choices=('tcp', 'udp'), default='tcp', help='teleop <-> relay transport (default tcp)')
    p.add_argument('--case', choices=('outage', 'stuck'), default='outage', help='default outage')
    p.add_argument('--outage-s', type=float, default=15.0, help='default 15 s')
    p.add_argument('--after-s', type=float, default=60.0, help='driving after the outage (default 60 s)')
    p.add_argument('--fake-cwd', default='', help='folder to start tools.fake_robot from (default: current)')
    p.add_argument('--label', default='', help='a label stored in the JSON (e.g. the code version)')
    p.add_argument('--out', default='', help='JSON result file')
    return p.parse_args(argv)


if __name__ == '__main__':
    sys.exit(run(parse_args()))
