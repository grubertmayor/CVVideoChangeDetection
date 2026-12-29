"""S17 T1.8: three ArduPilot Rover SITL, all with sysid 1, each behind its own address; one is driven, two must not notice.

    python -m tools.sim.sitl_net --out .sim/sitl_net.json          # needs ArduRover.elf (tools/sim/run_ardupilot_rover.bat)

The real autopilot code answers here: TIMESYNC has to return our number, ARM and the wheels have to work. Each rover sits
behind a board of tools.sim.robot_net (127.A.B.N); the program under test is tools.teleop.TeleopTool with a scripted TX12
(tools.sim.teleop_drive). One after the other each rover is the chosen one, by the type Auto; the other two and five
virtual robots with the same sysid stay on the air. An observer on the second serial port of every rover sees its outputs
and its ARM state, so a command that reached a wrong rover shows twice: in the count of its board and at its wheels.
"""
import argparse
import collections
import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
import types

if __name__ == '__main__':      # before numpy / pymavlink are imported (pixi MKL, one clear line if missing)
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from robot.mavlink_v2 import mavlink  # noqa: E402
from tools.sim import teleop_drive  # noqa: E402
from tools.sim.rc_override_probe import Observer, wait_ready  # noqa: E402
from tools.sim.robot_net import Net, TcpMany, UdpBoard  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SITL_DIR = os.environ.get('SITL_DIR') or os.path.join(os.path.expanduser('~'), 'Documents', 'Mission Planner', 'sitl')
FIRST_INSTANCE = 5               # ports 5810.. : an SITL of the user on 5760 is left alone
KINDS = ('udp_wait', 'udp_push_follow', 'tcp_server')


class Rover:
    """One SITL process and the board in front of its first serial port."""

    def __init__(self, net, number, kind):
        self.instance, self.kind = FIRST_INSTANCE + number, kind
        self.base = 5760 + 10 * self.instance
        self.received = collections.Counter()
        folder = os.path.join(ROOT, '.sim', 'robot-net-{}'.format(self.instance))
        os.makedirs(folder, exist_ok=True)
        parms = [os.path.join(SITL_DIR, name) for name in ('rover.parm', 'rover-skid.parm')]
        parms.append(os.path.join(ROOT, 'tools', 'sim', 'ardupilot_rover_contract.parm'))
        self.log = open(os.path.join(folder, 'sitl.log'), 'wb')
        self.process = subprocess.Popen(
            [os.path.join(SITL_DIR, 'ArduRover.elf'), '-Mrover-skid', '-s1', '--home', '-35.363261,149.165230,584,353',
             '--instance', str(self.instance), '--serial0', 'tcp:0', '--defaults', ','.join(parms), '--wipe'], cwd=folder,
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.serial = self._settled()
        self.ip = net.address()
        self.typed = (self.ip, net.port)
        self.board = (TcpMany(self.ip, net.port) if kind == 'tcp_server' else
                      UdpBoard(self.ip, net.port, push_to=net.pc if kind == 'udp_push_follow' else None,
                               source_port=0 if kind == 'udp_push_follow' else None))
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='sitl-board', daemon=True)
        self.thread.start()
        self.observer = Observer('tcp:127.0.0.1:{}'.format(self.base + 2))

    def _settled(self):
        """A wiped rover starts itself anew once and drops its connections: the one that lives for 6 s."""
        while True:
            sock, end = self._connect(self.base), time.perf_counter() + 6
            try:
                while time.perf_counter() < end:
                    if select.select([sock], [], [], 0.2)[0] and not sock.recv(65535):
                        raise ConnectionResetError
                return sock
            except OSError:
                sock.close()
                time.sleep(1.0)

    def _end(self):
        """The rover replaced its first process by another one: the whole tree of the process started here."""
        if sys.platform == 'win32':
            subprocess.run(['taskkill', '/PID', str(self.process.pid), '/T', '/F'], capture_output=True)
        else:
            self.process.terminate()
        self.process.wait(10)

    def _connect(self, port):
        end = time.perf_counter() + 40
        while True:
            try:
                sock = socket.create_connection(('127.0.0.1', port), 1.0)
                sock.setblocking(False)
                return sock
            except OSError:
                if time.perf_counter() > end or self.process.poll() is not None:
                    raise
                time.sleep(0.3)

    def _run(self):
        down, up = mavlink.MAVLink(None), mavlink.MAVLink(None)
        down.robust_parsing = up.robust_parsing = True
        while not self._stop.is_set():
            select.select([self.serial, *self.board.fileno_list()], [], [], 0.05)
            for data in self.board.receive(self.board.fileno_list()):
                for msg in up.parse_buffer(data) or []:
                    self.received[msg.get_type()] += 1
                self.serial.sendall(data)
            try:
                data = self.serial.recv(65535)
                if not data:
                    raise ConnectionResetError
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:                                  # the rover started itself anew
                self.serial.close()
                self.serial = self._connect(self.base)
                continue
            for msg in down.parse_buffer(data) or []:        # one datagram per message, as a radio or a router sends them
                self.board.send(bytes(msg.get_msgbuf()))

    def moved(self, since):
        values = [abs(v - 1500) for _t, row in self.observer.since('servo', since) for v in (row[0], row[2]) if v]
        return max(values, default=0)

    def armed(self, since):
        return any(state[1] for state in self.observer.since('state', since))

    def close(self):
        self._stop.set()
        self.thread.join(2)
        self.observer.close()
        self.board.close()
        self.serial.close()
        self._end()
        self.log.close()


def ride(net, rovers, chosen, log):
    others = [r for r in rovers if r is not chosen]
    before = {r: dict(r.received) for r in others}
    since = time.perf_counter()
    log('--- the chosen one: instance {} ({})'.format(chosen.instance, chosen.kind))
    drive = teleop_drive.Drive(types.SimpleNamespace(observer=chosen.observer, settings=net.settings('auto', chosen.typed),
                                                     device='{}:{}'.format(*chosen.typed), rc_mapping_from='', throttle=0.5), log)
    started = time.perf_counter()
    state = {}
    drive.tool.link.subscribe('state', lambda _old, new, _s: state.setdefault(new.value, time.perf_counter() - started))
    drive.connect()
    status = drive.tool.link.status()
    drive.accept_risk()
    armed = False
    for _i in range(6):                                       # the first try may come before the EKF is ready
        drive.arm(True)
        armed = drive.wait(lambda: chosen.observer.last('state')[1], 5, 'ARM')
        if armed:
            break
        drive.arm(False)
        time.sleep(5.0)
        drive.accept_risk()
    t0 = time.perf_counter()
    drive.fake.set_axis(teleop_drive.GUID, teleop_drive.THR, 0.5)
    time.sleep(4.0)
    moved, speed = chosen.moved(t0), drive.speed_max(t0)
    drive.fake.set_axis(teleop_drive.GUID, teleop_drive.THR, 0.0)
    time.sleep(1.0)
    drive.arm(False)
    disarmed = drive.wait(lambda: not chosen.observer.last('state')[1], 6, 'DISARM')
    drive.keys.type('q')
    drive.thread.join(10)
    time.sleep(0.3)
    row = dict(instance=chosen.instance, board=chosen.kind, method=status.method, connect_s=round(state.get('CONNECTED', -1), 2),
               armed=armed, outputs_us=moved, speed_m_s=round(speed, 2), disarmed=disarmed,
               got={k: chosen.received[k] for k in ('MANUAL_CONTROL', 'TIMESYNC', 'COMMAND_LONG')},
               other_rovers=[dict(instance=r.instance, received={k: n - before[r].get(k, 0) for k, n in r.received.items()
                                                                if n != before[r].get(k, 0)},
                                  outputs_us=r.moved(since), armed=r.armed(since)) for r in others],
               virtual_robots=net.wrong(), journal=drive.journal())
    row['ok'] = bool(armed and moved > 50 and speed > 0.3 and disarmed and not row['virtual_robots'] and
                     not any(o['received'] or o['outputs_us'] > 20 or o['armed'] for o in row['other_rovers']))
    log(json.dumps({k: v for k, v in row.items() if k != 'journal'}, ensure_ascii=False))
    return row


def main(argv=None):
    p = argparse.ArgumentParser(prog='python -m tools.sim.sitl_net', description=__doc__.split('\n\n')[0])
    p.add_argument('--out', default='', help='JSON result file')
    p.add_argument('--seed', type=int, default=1)
    args = p.parse_args(argv)
    if not os.path.isfile(os.path.join(SITL_DIR, 'ArduRover.elf')):
        print('no ArduRover.elf in {}'.format(SITL_DIR))
        return 2
    rovers, rows = [], []
    with Net(args.seed) as net:
        try:
            for number, kind in enumerate(KINDS):
                rovers.append(Rover(net, number, kind))
            net.others(5)
            for rover in rovers:
                if not wait_ready(rover.observer, print):
                    return 2
            print('three rovers are on the air, waiting 25 s for GPS and EKF', flush=True)
            time.sleep(25)
            for rover in rovers:
                rows.append(ride(net, rovers, rover, lambda text: print(text, flush=True)))
        finally:
            for rover in rovers:
                rover.close()
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as handle:
            json.dump(rows, handle, ensure_ascii=False, indent=1, default=str)
    print('rides {}, all right: {}'.format(len(rows), all(r['ok'] for r in rows)))
    return 0 if len(rows) == len(KINDS) and all(r['ok'] for r in rows) else 1


if __name__ == '__main__':
    sys.exit(main())
