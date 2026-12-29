"""S17 T1: long random runs of the link against many virtual robots (tools.sim.robot_net), all with one sysid.

    python -m tools.sim.robot_soak soak --count 1000 --first 1 --jobs 4     # random sequences; every seed can be repeated
    python -m tools.sim.robot_soak soak --count 1 --first 417 --verbose     # one seed again, with its events
    python -m tools.sim.robot_soak switch --count 200                       # two profiles in turn, both robots keep sending
    python -m tools.sim.robot_soak fuzz --seconds 600                       # broken packets on the port while driving
    python -m tools.sim.robot_soak load --others 20 --rate-hz 50            # the period of the sticks and our CPU time

What has to hold in every run, and what the exit code says:
- no other robot receives anything from us; a robot that was driven before receives nothing once its link is closed. The
  one exception is the question of the open list for the board uid: twice per robot at most, never to one that is armed;
- the chosen robot gets the sticks again after every event (within BACK_S).
"""
import argparse
import collections
import ctypes
import gc
import json
import logging
import os
import random
import socket
import statistics
import sys
import threading
import time
import traceback

if __name__ == '__main__':      # before numpy / pymavlink are imported (pixi MKL, one clear line if missing)
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from tools.sim.robot_net import CONTROL, PC, CrowdProcess, Drive, Net  # noqa: E402

# kinds behind which there is one robot (several behind one address are refused: the matrix has them)
DRIVEN = ('udp_wait', 'udp_server', 'udp_other', 'udp_push', 'udp_push_follow', 'tcp_server', 'tcp_server_many',
          'tcp_dial', 'ports', 'no_timesync', 'companion')
BACK_S = 20.0               # a dialling robot waits up to 5 s, the search up to 4 s for the method of last time
UID = 'uid request'
UID_MAX = 2                 # per robot and opened list


def sticks(robot):
    return len(robot.sticks)


class Broken(AssertionError):
    pass


class Sequence:
    """One random life: two robots of ours in turn, strangers come, go and arm, things break."""

    def __init__(self, seed, verbose=False):
        self.seed, self.rng, self.verbose = seed, random.Random(seed), verbose
        self.events, self.back_s = [], []
        self.lists = 0
        self.left = {}                    # a robot we no longer drive -> what it had received when we left it
        self.drive = self.robot = None

    def say(self, text):
        self.events.append(text)
        if self.verbose:
            print('  {:6.2f}  {}'.format(time.perf_counter() - self.t0, text), flush=True)

    def run(self):
        self.t0 = time.perf_counter()
        rng = self.rng
        with Net(self.seed) as net:
            self.net = net
            self.ours = [net.robot(kind) for kind in rng.choices(DRIVEN, k=2)]
            self.crowd = []
            for _i in range(rng.randrange(0, 6)):
                self.stranger()
            if rng.random() < 0.3:
                net.noise(rng.choice(('gcs', 'random', 'rtsp', 'http')))
            try:
                self.connect(rng.choice(self.ours))
                for _i in range(rng.randrange(3, 7)):
                    rng.choice((self.cut, self.restart, self.drop, self.move, self.stranger, self.stranger, self.leave,
                                self.arm, self.other_profile, self.reconnect, self.list))()
                    time.sleep(rng.uniform(0.05, 0.4))
                    self.check()
                self.flowing('the end')
                self.close()
                time.sleep(0.3)
                self.check()
            except Broken as error:
                return self.result(str(error))
            finally:
                if self.drive is not None:
                    self.drive.close()
        return self.result('')

    def result(self, error):
        return dict(seed=self.seed, error=error, events=self.events, back_s=self.back_s, took=time.perf_counter() - self.t0)

    # -- our side ------------------------------------------------------------------------------------------------
    def connect(self, robot):
        self.robot = robot
        self.left.pop(robot, None)
        kind = self.rng.choice(robot.types)
        self.say('connect {} {} as {}'.format(robot.transport.name, robot.typed[0], kind))
        self.drive = Drive(self.net.settings(kind, robot.typed)).start()
        self.flowing('connecting')

    def close(self):
        self.drive.close()
        self.drive = None
        time.sleep(0.05)                                # what was on its way arrives
        self.left[self.robot] = self.robot.received()

    def other_profile(self):
        self.close()
        self.connect(self.ours[1 - self.ours.index(self.robot)])

    def reconnect(self):
        robot = self.robot
        self.close()
        self.connect(robot)

    def list(self):
        """«Показати роботів» between two connections."""
        from robot.robot_list import RobotList
        robot = self.robot
        self.close()
        self.say('the list')
        self.lists += 1
        found = RobotList(self.net.port, 'auto', bind_host=PC)
        time.sleep(self.rng.uniform(0.2, 1.8))
        if not found.close(2.0):
            raise Broken('the thread of the list is alive')
        self.connect(robot)

    def flowing(self, why):
        """The sticks arrive at the chosen robot again."""
        start, before = time.perf_counter(), sticks(self.robot)
        while sticks(self.robot) < before + 3:
            if time.perf_counter() - start > BACK_S:
                status = self.drive.link.status()
                raise Broken('no sticks {:.0f} s after {}: {} {} {}'.format(
                    BACK_S, why, status.state.value, status.method, status.hint))
            self.check()
            time.sleep(0.02)
        self.back_s.append((why.split()[0], round(time.perf_counter() - start, 2)))

    # -- what happens to the robot ---------------------------------------------------------------------------------
    def cut(self):
        seconds = self.rng.choice((0.3, 1.0, 2.0, 4.0))
        self.say('cut {} s'.format(seconds))
        self.robot.outage(seconds)
        time.sleep(seconds)
        self.flowing('cut')

    def restart(self):
        self.say('restart of the board')
        self.robot.restart(self.rng.uniform(0.3, 1.2))
        time.sleep(1.3)
        self.flowing('restart')

    def drop(self):
        if hasattr(self.robot.transport, 'drop'):
            self.say('the TCP connection is cut')
            self.robot.transport.drop(self.rng.random() < 0.5)
            self.flowing('drop')

    def move(self):
        if getattr(self.robot.transport, 'back', None) is not None:
            self.say('the second address changes')
            self.robot.transport.move(self.net.address())
            self.flowing('move')

    # -- strangers ---------------------------------------------------------------------------------------------------
    def stranger(self):
        mode = self.rng.choice(('push', 'push', 'dial', 'wait'))
        armed = self.rng.random() < 0.3
        self.crowd += self.net.others(1, mode=mode, armed=armed)
        self.say('a stranger comes ({}{})'.format(mode, ', ARM' if armed else ''))

    def leave(self):
        if self.crowd:
            robot = self.crowd.pop(self.rng.randrange(len(self.crowd)))
            self.say('a stranger leaves')
            self.of_stranger(robot)
            self.net.crowd.remove(robot)

    def arm(self):
        if self.crowd:
            robot = self.rng.choice(self.crowd)
            if not robot.received[UID]:                 # one that was asked in DISARM may arm later
                robot.armed = True
                self.say('a stranger arms')

    # -- the invariant -------------------------------------------------------------------------------------------------
    def of_stranger(self, robot):
        got = +robot.received
        asked = got.pop(UID, 0)
        if got or asked > UID_MAX * self.lists or asked and robot.armed and robot.mode == 'wait':
            raise Broken('ANOTHER ROBOT received {} (questions {}, lists {})'.format(dict(got), asked, self.lists))

    def check(self):
        for robot in list(self.net.crowd.robots):
            self.of_stranger(robot)
        for noise in self.net.noises:
            if noise.received:
                raise Broken('the noise received {} datagrams'.format(noise.received))
        for robot in self.ours:
            if robot is self.robot and self.drive is not None:
                continue
            before, got = self.left.get(robot, {}), robot.received()
            more = {k: n - before.get(k, 0) for k, n in got.items() if n != before.get(k, 0)}
            if more.pop(UID, 0) > UID_MAX * self.lists or more:
                raise Broken('A ROBOT WE LEFT received {}'.format(more))


def soak_one(job):
    seed, verbose = job
    logging.disable(logging.CRITICAL)
    try:
        return Sequence(seed, verbose).run()
    except Exception as error:                       # a fault of the program or of the bench: it counts as a failure
        where = ' < '.join('{}:{}'.format(os.path.basename(frame.filename), frame.lineno)
                           for frame in reversed(traceback.extract_tb(error.__traceback__)))
        return dict(seed=seed, error='{}: {} ({})'.format(type(error).__name__, error, where), events=[], back_s=[],
                    took=0.0)


def soak(args):
    from concurrent.futures import ProcessPoolExecutor
    seeds = range(args.first, args.first + args.count)
    print('seeds {}..{}'.format(seeds[0], seeds[-1]), flush=True)
    rows, start = [], time.perf_counter()
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for row in pool.map(soak_one, [(s, args.verbose) for s in seeds]):
            rows.append(row)
            if row['error']:
                print('seed {}: {}\n    {}'.format(row['seed'], row['error'], ' | '.join(row['events'])), flush=True)
            if len(rows) % 50 == 0:
                print('{} done, {} failed, {:.0f} s'.format(len(rows), sum(bool(r['error']) for r in rows),
                                                            time.perf_counter() - start), flush=True)
    times = collections.defaultdict(list)
    for row in rows:
        for why, seconds in row['back_s']:
            times[why].append(seconds)
    for why, values in sorted(times.items()):
        values.sort()
        print('sticks after {:<11} n {:>4}  median {:5.2f} s  p95 {:5.2f} s  max {:5.2f} s'.format(
            why, len(values), statistics.median(values), values[int(0.95 * (len(values) - 1))], values[-1]))
    failed = [r['seed'] for r in rows if r['error']]
    print('{} sequences, {} events, failed: {} {}'.format(len(rows), sum(len(r['events']) for r in rows), len(failed), failed))
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as handle:
            json.dump(rows, handle, indent=1)
    return 1 if failed else 0


# --- the same process again and again ---------------------------------------------------------------------------
def handles():
    """The open handles of this process. Closed connections in reference cycles go first: they only wait for Python."""
    gc.collect()
    if sys.platform != 'win32':
        return len(os.listdir('/proc/self/fd'))
    count = ctypes.c_ulong()
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetProcessHandleCount(ctypes.c_void_p(kernel32.GetCurrentProcess()), ctypes.byref(count))
    return count.value


def port_is_free(port):
    for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
        with socket.socket(socket.AF_INET, kind) as sock:
            try:
                sock.bind((PC, port))
            except OSError:
                return False
    return True


def switch(args):
    """Two profiles in turn, both robots keep sending: no wrong packet, no thread, no handle, the port free after each."""
    kinds = ('udp_push', 'udp_wait', 'tcp_server', 'tcp_dial')
    bad, times, base = 0, [], None
    with Net(args.first) as net:
        robots = [net.robot(kind) for kind in kinds]
        net.others(3)
        time.sleep(0.3)
        threads = None
        left = {}
        for number in range(args.count):
            robot = robots[number % len(robots)]
            drive = Drive(net.settings('auto' if number % 3 else robot.types[1], robot.typed)).start()
            took = drive.wait_connected(15.0)
            before = sticks(robot)
            time.sleep(0.15)
            ok = took is not None and sticks(robot) > before
            drive.close()
            free = port_is_free(net.port)
            time.sleep(0.05)
            left.pop(robot, None)
            wrong = [r for r in left if r.received() != left[r]] + [r for r in net.crowd.robots if +r.received]
            left[robot] = robot.received()
            names = collections.Counter(t.name for t in threading.enumerate())
            if number == 19:
                threads, base = names, handles()
            leak = threads is not None and names != threads
            times.append(took)
            if not ok or wrong or leak or not free:
                bad += 1
                print('switch {} ({}): connected {} sticks {} wrong {} threads {} port free {}'.format(
                    number, kinds[number % len(kinds)], took, ok, len(wrong), dict(names - (threads or names)), free), flush=True)
        end = handles()
    good = sorted(t for t in times if t is not None)
    print('{} switches, bad {}; connect median {:.2f} s, max {:.2f} s; handles after 20: {}, at the end: {}'.format(
        args.count, bad, statistics.median(good), good[-1], base, end))
    return 1 if bad or base is not None and end > base + 10 else 0


# --- while driving ------------------------------------------------------------------------------------------------
class Errors(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


def intervals(times):
    gaps = sorted(1000 * (b - a) for a, b in zip(times, times[1:]))
    return dict(n=len(times), median=statistics.median(gaps), p95=gaps[int(0.95 * (len(gaps) - 1))],
                p999=gaps[int(0.999 * (len(gaps) - 1))], max=gaps[-1])


def line(name, row):
    return '{:<22} sticks {:>6}  period median {median:5.1f} ms  p95 {p95:5.1f}  p99.9 {p999:5.1f}  max {max:6.1f} ms'.format(
        name, row['n'], **{k: v for k, v in row.items() if k != 'n'})


class Fuzz:
    """Broken packets from strangers and from the robot's own address, faster than the robot itself."""

    def __init__(self, net, robot, rate_hz):
        self.rng, self.target, self.period = random.Random(net.seed), net.pc, 1.0 / rate_hz
        self.socks = []
        for ip in (net.address(), net.address(), robot.typed[0]):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind((ip, 0))
            sock.setblocking(False)
            self.socks.append(sock)
        from robot.mavlink_v2 import mavlink
        self.mav = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
        self.messages = (mavlink.MAVLink_heartbeat_message(10, 3, 0, 0, 4, 3), mavlink.MAVLink_timesync_message(1, 2),
                         mavlink.MAVLink_statustext_message(4, b'x' * 40), mavlink.MAVLink_command_ack_message(400, 0),
                         mavlink.MAVLink_attitude_message(1, 0, 0, 0, 0, 0, 0))
        self.sent, self._stop = 0, threading.Event()
        self.thread = threading.Thread(target=self._run, name='fuzz', daemon=True)
        self.thread.start()

    def packet(self):
        rng, data = self.rng, b''
        for _i in range(rng.randrange(1, 4)):
            part = bytearray(rng.choice(self.messages).pack(self.mav))
            self.mav.seq = rng.randrange(256)
            how = rng.randrange(6)
            if how == 0:
                part = part[:rng.randrange(1, len(part))]               # cut
            elif how == 1:
                part[rng.randrange(len(part))] ^= 1 << rng.randrange(8)  # one bit
            elif how == 2:
                part = part * 2                                         # doubled
            elif how == 3:
                part = bytearray(rng.randbytes(rng.randrange(1, 400)))
            elif how == 4:
                part = part[rng.randrange(len(part)):] + part           # the tail of another one first
            data += bytes(part)
        return data[:1400]

    def _run(self):
        start = time.perf_counter()
        while not self._stop.wait(self.period):
            for _i in range(int((time.perf_counter() - start) / self.period) - self.sent):      # a timer of 16 ms: catch up
                self.sent += 1
                try:
                    self.rng.choice(self.socks[:2] if self.rng.random() < 0.7 else self.socks[2:]).sendto(self.packet(), self.target)
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        self.thread.join(2)
        received = 0
        for sock in self.socks[:2]:
            try:
                while sock.recv(65535):
                    received += 1
            except OSError:
                pass
        for sock in self.socks:
            sock.close()
        return received


def fuzz(args):
    errors, crashed = Errors(), []
    logging.getLogger().addHandler(errors)
    threading.excepthook = lambda info: crashed.append('{}: {}'.format(info.exc_type.__name__, info.exc_value))
    with Net(args.first) as net:
        robot = net.robot('udp_wait')
        net.others(3)
        with Drive(net.settings('auto', robot.typed)) as drive:
            if drive.wait_connected(5) is None:
                print('not connected: {}'.format(drive.hints))
                return 1
            time.sleep(args.quiet_s)
            quiet = intervals(robot.sticks[5:])
            noise, first = Fuzz(net, robot, args.rate_hz), len(robot.sticks)
            states = collections.Counter()
            end = time.perf_counter() + args.seconds
            while time.perf_counter() < end:
                states[drive.link.state.value] += 1
                time.sleep(0.1)
            loud = intervals(robot.sticks[first:])
            received, refusal = noise.close(), drive.link.status().refusal
        wrong = net.wrong(robot)
    print(line('quiet', quiet))
    print(line('{} broken packets'.format(noise.sent), loud))
    print('states {}, refusal {}, wrong robots {}, strangers received {}, exceptions {}, errors in the log {}'.format(
        dict(states), refusal, wrong, received, crashed, sorted(set(errors.records))))
    few = noise.sent < 0.5 * args.rate_hz * args.seconds
    if few:
        print('too few broken packets: this run proves nothing')
    return 1 if few or wrong or received or crashed or errors.records or set(states) != {'CONNECTED'} else 0


def load(args):
    """The robot and the crowd in processes of their own would be fairer; here the robot shares our interpreter, for the
    old and for the new code alike."""
    with Net(args.first) as net:
        robot = net.robot('udp_wait')
        crowd = CrowdProcess(net.port, args.others, args.rate_hz, sysid=args.sysid) if args.others else None
        with Drive(net.settings('udp', robot.typed)) as drive:
            took = drive.wait_connected(8)
            time.sleep(1.0)
            first, cpu, wall = len(robot.sticks), time.process_time(), time.perf_counter()
            time.sleep(args.seconds)
            cpu, wall = time.process_time() - cpu, time.perf_counter() - wall
            row = intervals(robot.sticks[first:]) if len(robot.sticks) > first + 10 else None
        received, sent = crowd.finish() if crowd is not None else ({}, 0)
    print(line('{} others x {:.0f}/s'.format(args.others, args.rate_hz), row) if row else 'NO STICKS at the chosen robot')
    print('connected {} s, CPU {:.1f} %, others sent {}, received {}'.format(
        took and round(took, 2), 100 * cpu / wall, sent, sum(sum(v.values()) for v in received.values())))
    return 1 if received or row is None else 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='python -m tools.sim.robot_soak', description=__doc__.split('\n\n')[0])
    p.add_argument('mode', choices=('soak', 'switch', 'fuzz', 'load'))
    p.add_argument('--count', type=int, default=100, help='sequences or switches')
    p.add_argument('--first', type=int, default=1, help='the first seed')
    p.add_argument('--jobs', type=int, default=4)
    p.add_argument('--seconds', type=float, default=30.0)
    p.add_argument('--quiet-s', type=float, default=10.0, help='fuzz: driving without the noise first')
    p.add_argument('--rate-hz', type=float, default=50.0, help='fuzz: broken packets/s; load: messages/s of each robot')
    p.add_argument('--others', type=int, default=20)
    p.add_argument('--sysid', type=int, default=1, help='load: the number of the other robots')
    p.add_argument('--out', default='', help='soak: JSON result file')
    p.add_argument('--verbose', action='store_true')
    args = p.parse_args(argv)
    return dict(soak=soak, switch=switch, fuzz=fuzz, load=load)[args.mode](args)


if __name__ == '__main__':
    sys.exit(main())
