"""S17 T0: a virtual network of many robots on one Windows PC (no administrator rights, no WSL, no drivers).

    with Net(seed=1) as net:
        robot = net.robot('udp_wait')                 # the robot the user means: a fake_robot behind its own board
        net.others(5)                                 # five more, the same sysid, all sending to our port
        drive = Drive(net.settings('udp', robot.typed)).start()
        drive.wait_connected(5)
        time.sleep(1)
        net.check()                                   # THE INVARIANT: nobody else received anything from us
    python -m tools.sim.robot_net                     # the matrix: every board kind x type x number of others

Every robot has its own address 127.A.B.N and all use one port number, as on the real networks (Tailscale, WireGuard).
Our side is 127.0.0.1:port through `bind_host`: an exclusive socket on 0.0.0.0:port cannot live next to a board's
127.A.B.N:port on Windows (measured: 10013 / 10048 in either order).

Board kinds (KINDS): how the thing between the network and the autopilot behaves.

    udp_wait        waits, answers the last sender (mavlink-router server endpoint)
    udp_server      waits, takes a new client only after 3 s without the old one (ArduPilot's own UDP server)
    udp_other       waits on one address, answers from another; what comes to that other address is lost
    udp_push        sends to the PC by itself from its own address (a random source port)
    udp_push_follow the same, but follows whoever writes to it
    tcp_server      TCP server for one client (the newest wins)
    tcp_server_many TCP server for several clients
    tcp_dial        TCP client: dials the PC, again after 1-5 s
    two_sysids      two autopilots, sysid 1 and 2, behind one address (mavlink-router)
    twins           two autopilots with one sysid behind one address: nobody can tell them apart
    ports           one address, a second robot of the same sysid on the next port, sending to the PC by itself
    no_timesync     udp_wait without an answer to TIMESYNC
    companion       udp_wait with a companion computer that answers TIMESYNC too

The invariant (`Net.check`): every other robot received NOTHING from us, counted by message type; bytes that are no
MAVLink and TCP bytes count too. The light robots (`others`) are enough for that: they send HEARTBEAT and telemetry, and
answer what a real one answers (TIMESYNC, the uid request), so a wrong program would find them attractive.
"""
import argparse
import collections
import itertools
import json
import os
import random
import select
import socket
import struct
import subprocess
import sys
import threading
import time

if __name__ == '__main__':      # before numpy / pymavlink are imported (pixi MKL, one clear line if missing)
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from robot.mavlink_v2 import disable_udp_connreset, mavlink  # noqa: E402
from tools import fake_robot  # noqa: E402

PC = '127.0.0.1'
CONTROL = ('MANUAL_CONTROL', 'RC_CHANNELS_OVERRIDE')
VERSION_ID = mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION
# what the user may choose for this kind (besides Auto)
KINDS = collections.OrderedDict([
    ('udp_wait', 'udp'), ('udp_server', 'udp'), ('udp_other', 'udp'), ('udp_push', 'udp_listen'),
    ('udp_push_follow', 'udp_listen'), ('tcp_server', 'tcp_client'), ('tcp_server_many', 'tcp_client'),
    ('tcp_dial', 'tcp_listen'), ('two_sysids', 'udp'), ('twins', 'udp'), ('ports', 'udp'), ('no_timesync', 'udp'),
    ('companion', 'udp')])
_blocks = itertools.count(random.SystemRandom().randrange(0, 250 * 250))


def _udp(ip, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((ip, port))
    except OSError:
        sock.close()
        raise
    sock.setblocking(False)
    disable_udp_connreset(sock)
    return sock


def _read(sock):
    """Every datagram waiting on a UDP socket: [(data, addr)]."""
    out = []
    while True:
        try:
            out.append(sock.recvfrom(65535))
        except (BlockingIOError, InterruptedError):
            return out
        except ConnectionResetError:          # Windows: nobody listened on an earlier send
            continue
        except OSError:                       # closed meanwhile
            return out


# --- boards: the transports a fake_robot gets ----------------------------------------------------------
class UdpBoard:
    """One UDP robot at ip:port. push_to: it sends there by itself; follow: it answers whoever writes to it."""
    name = 'udp-board'

    def __init__(self, ip, port, push_to=None, follow=True, answer_ip=None, hold_client_s=0.0, source_port=None,
                 seed=0):
        self.ip, self.port = ip, port
        self.push_to, self.follow, self.hold_client_s = push_to, follow, hold_client_s
        self.sock = _udp(ip, port if source_port is None else source_port)
        self.back = _udp(answer_ip, port) if answer_ip else None
        self.peer = push_to
        self.peer_seen = 0.0
        self.lost_at_back = 0             # datagrams sent to the second address: no path to the robot there
        self.double_out = self.double_in = self.cut_out = 0.0     # noise on this robot's own link, a share
        self.rng = random.Random(seed)
        self._lock = threading.Lock()

    @property
    def connected(self):
        return self.peer is not None

    def fileno_list(self):
        with self._lock:
            return [s for s in (self.sock, self.back) if s is not None]

    def receive(self, _ready):
        with self._lock:
            sock, back = self.sock, self.back
        if back is not None:
            self.lost_at_back += len(_read(back))
        chunks = []
        now = time.perf_counter()
        for data, addr in _read(sock):
            if self.push_to is None or self.follow:
                if self.hold_client_s and self.peer not in (None, addr) and now - self.peer_seen < self.hold_client_s:
                    continue                      # ArduPilot's server: busy with its client
                self.peer, self.peer_seen = addr, now
            chunks.append(data)
            if self.double_in and self.rng.random() < self.double_in:
                chunks.append(data)
        return chunks

    def send(self, data):
        with self._lock:
            sock, peer = self.back or self.sock, self.peer
        if peer is None:
            return False
        if self.cut_out and self.rng.random() < self.cut_out:
            data = data[:max(1, len(data) // 2)]
        try:
            sock.sendto(data, peer)
            if self.double_out and self.rng.random() < self.double_out:
                sock.sendto(data, peer)
            return True
        except OSError:
            return False

    def new_connection(self):
        return False

    def move(self, answer_ip):
        """The second address changes (a tunnel came up elsewhere)."""
        new = _udp(answer_ip, self.port)
        with self._lock:
            old, self.back = self.back, new
        if old is not None:
            old.close()

    def rebind(self):
        """The board restarts: a robot that sends by itself comes back from another source port; one that waits has
        forgotten its client."""
        if self.push_to is None:
            self.peer = None
            return
        new = _udp(self.ip, 0)
        with self._lock:
            old, self.sock = self.sock, new
        old.close()

    def close(self):
        for sock in (self.sock, self.back):
            if sock is not None:
                sock.close()


class TcpMany(fake_robot.TcpListen):
    """A TCP server for several clients: everybody gets the telemetry, everybody may command."""
    name = 'tcp-many'

    def __init__(self, host, port):
        super().__init__(host, port)
        self.clients = []

    def fileno_list(self):
        return ([self.server] if self.server else []) + list(self.clients)

    @property
    def connected(self):
        return bool(self.clients)

    def receive(self, ready):
        if self.server is not None and self.server in ready:
            try:
                conn, _addr = self.server.accept()
                conn.setblocking(False)
                self.clients.append(conn)
                self._accepted += 1
                self._new = True
            except (BlockingIOError, InterruptedError):
                pass
        chunks = []
        for conn in list(self.clients):
            while True:
                try:
                    data = conn.recv(65535)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    data = b''
                if not data:
                    self._gone(conn)
                    break
                chunks.append(data)
        return chunks

    def _gone(self, conn):
        self.clients = [c for c in self.clients if c is not conn]      # a new list: tests drop() from their own thread
        conn.close()

    def send(self, data):
        for conn in list(self.clients):
            try:
                conn.sendall(data)
            except OSError:
                self._gone(conn)
        return bool(self.clients)

    def drop(self, reset=True):
        for conn in list(self.clients):
            _close_tcp(conn, reset)
            self._gone(conn)

    def close(self):
        self.drop(False)
        super().close()


def _close_tcp(sock, reset=True):
    if reset:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                            struct.pack('HH' if sys.platform == 'win32' else 'ii', 1, 0))
        except OSError:
            pass
    sock.close()


class TcpDial:
    """A TCP client: dials the PC from its own address and dials again `again_s` after a failure or a close."""
    name = 'tcp-dial'

    def __init__(self, ip, port, target, again_s=(1.0, 5.0), seed=0):
        self.ip, self.port, self.target, self.again_s = ip, port, target, again_s
        self.rng = random.Random(seed)
        self.client = self._dialing = None
        self._idle = _udp(ip, 0)                # select() on Windows needs at least one socket
        self._next, self._started, self._new, self._paused = 0.0, 0.0, False, False
        self.dials = 0
        self.left = []                          # half-open connections: the robot forgot them, the PC does not know

    @property
    def connected(self):
        return self.client is not None

    def fileno_list(self):
        client = self.client
        return [client if client is not None else self._idle]

    def pause(self, paused):
        self._paused = paused

    def _later(self):
        self._next = time.perf_counter() + self.rng.uniform(*self.again_s)

    def _dial(self):
        now = time.perf_counter()
        if self._dialing is None:
            if self._paused or now < self._next:
                return
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setblocking(False)
            try:
                sock.bind((self.ip, 0))
                sock.connect_ex(self.target)
            except OSError:
                sock.close()
                self._later()
                return
            self._dialing, self._started = sock, now
            self.dials += 1
        _r, writable, failed = select.select([], [self._dialing], [self._dialing], 0)
        if failed or now - self._started > 6:
            self._dialing.close()
            self._dialing = None
            self._later()
        elif writable:
            self._dialing.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.client, self._dialing, self._new = self._dialing, None, True

    def receive(self, _ready):
        if self.client is None:
            self._dial()
        client = self.client                    # tests drop() it from their own thread
        chunks = []
        while client is not None:
            try:
                data = client.recv(65535)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                data = b''
            if not data:
                self.drop(False)
                break
            chunks.append(data)
        return chunks

    def send(self, data):
        client = self.client
        if client is None:
            return False
        try:
            client.sendall(data)
            return True
        except (BlockingIOError, InterruptedError):
            return False                        # the PC does not read: the packet is dropped
        except OSError:
            self.drop(False)
            return False

    def new_connection(self):
        new, self._new = self._new, False
        return new

    def drop(self, reset=True):
        client, self.client = self.client, None
        if client is not None:
            _close_tcp(client, reset)
            self._later()

    def rebind(self):
        self.drop(True)

    def leave(self):
        """The router between us forgot the connection: nothing more comes on it and nobody closes it; dial again."""
        client, self.client = self.client, None
        if client is not None:
            self.left.append(client)
            self._next = 0.0

    def close(self):
        for sock in (self.client, self._dialing, self._idle, *self.left):
            if sock is not None:
                sock.close()


class Hub:
    """Several autopilots behind one endpoint, as mavlink-router routes: a packet with a target system goes to that
    system only, everything else to all of them."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.ports = []
        self._stop = threading.Event()
        self._parser = mavlink.MAVLink(None)
        self._parser.robust_parsing = True
        self.thread = threading.Thread(target=self._run, name='robot-net-hub', daemon=True)

    def port(self, sysid):
        port = HubPort(self, sysid)
        self.ports.append(port)
        return port

    def _run(self):
        while not self._stop.is_set():
            try:
                ready, _w, _x = select.select(self.endpoint.fileno_list(), [], [], 0.05)
            except (OSError, ValueError):
                continue                        # the endpoint was replaced (rebind)
            for data in self.endpoint.receive(ready):
                for msg in self._parser.parse_buffer(data) or []:
                    if msg.get_type() == 'BAD_DATA':
                        continue
                    target = getattr(msg, 'target_system', getattr(msg, 'target', 0))
                    for port in self.ports:
                        if target in (0, port.sysid):
                            port.put(bytes(msg.get_msgbuf()))

    def close(self):
        self._stop.set()
        self.thread.join(2)
        self.endpoint.close()


class HubPort:
    name = 'hub'

    def __init__(self, hub, sysid):
        self.hub, self.sysid, self.port = hub, sysid, hub.endpoint.port
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._queue = collections.deque()

    @property
    def connected(self):
        return self.hub.endpoint.connected

    def fileno_list(self):
        return [self._wake_r]

    def put(self, data):
        self._queue.append(data)
        try:
            self._wake_w.send(b'x')
        except OSError:
            pass

    def receive(self, _ready):
        try:
            self._wake_r.recv(65535)
        except OSError:
            pass
        out = []
        while self._queue:
            out.append(self._queue.popleft())
        return out

    def send(self, data):
        return self.hub.endpoint.send(data)

    def new_connection(self):
        return False

    def close(self):
        self._wake_r.close()
        self._wake_w.close()


def is_uid_request(msg):
    return (msg.get_type() == 'COMMAND_LONG' and msg.command == mavlink.MAV_CMD_REQUEST_MESSAGE
            and msg.param1 == VERSION_ID)


# --- robots --------------------------------------------------------------------------------------------
class NetRobot(fake_robot.FakeRobot):
    """A fake_robot behind a board: keeps the time of every stick command and can restart its board."""

    def __init__(self, args, transport, typed, types):
        super().__init__(args, transport)
        self.typed, self.types = typed, types
        self.sticks = []                      # perf_counter of every MANUAL_CONTROL / RC override handled
        self.stick_x = []                     # ... and its x (None for an override)
        self.uid_requests = 0
        self._restart = None

    def _handle(self, msg, now):
        if msg.get_type() in CONTROL:
            self.stick_x.append(getattr(msg, 'x', None))
            self.sticks.append(now)
        if is_uid_request(msg):
            with self._lock:
                self.uid_requests += 1
        super()._handle(msg, now)

    def restart(self, silent_s=1.0):
        """The board reboots: silent for silent_s, DISARM, a new boot clock, a new source port / connection."""
        self.outage(silent_s)
        self._restart = time.perf_counter() + silent_s * 0.5

    def _step(self, dt, now):
        if self._restart is not None and now >= self._restart:
            self._restart = None
            self.armed = False
            self._reboot(now)
            if hasattr(self.transport, 'rebind'):
                self.transport.rebind()
        super()._step(dt, now)

    def received(self):
        """By type; the question for the board uid (the open list may ask it) apart from every other command."""
        with self._lock:
            counts, asked = dict(self.rx_counts), self.uid_requests
        if asked:                             # counted a moment before the command itself: never below 0
            counts['uid request'], counts['COMMAND_LONG'] = asked, max(0, counts.get('COMMAND_LONG', 0) - asked)
        return {kind: n for kind, n in counts.items() if n}


class LightRobot:
    """Another robot of the network, cheap: HEARTBEAT, telemetry, the usual answers; counts all it gets by type."""

    def __init__(self, ip, port, target, sysid=1, compid=1, mode='push', rate_hz=10.0, uid=None, armed=False,
                 timesync=True, mav_type=mavlink.MAV_TYPE_GROUND_ROVER,
                 autopilot=mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, source_port=0):
        self.ip, self.port, self.target, self.mode = ip, port, target, mode
        self.sysid, self.compid, self.armed, self.timesync = sysid, compid, armed, timesync
        self.mav_type, self.autopilot = mav_type, autopilot
        self.uid = uid if uid is not None else (struct.unpack('!I', socket.inet_aton(ip))[0] << 16) | sysid
        self.rate_hz = rate_hz
        self.received = collections.Counter()
        self.mav = mavlink.MAVLink(None, srcSystem=sysid, srcComponent=compid)
        self.parser = mavlink.MAVLink(None)
        self.parser.robust_parsing = True
        self.boot = time.perf_counter() - random.random() * 5000
        self.silent = False
        now = time.perf_counter()
        self.next_hb = now + random.random() * 0.2
        self.next_tm = now + random.random() / max(rate_hz, 1.0)
        self.next_dial = now
        self.tcp = self.dialing = None
        self.sock = None if mode == 'dial' else _udp(ip, port if mode == 'wait' else source_port)
        self.sent = 0

    def heartbeat(self):
        base = mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | (mavlink.MAV_MODE_FLAG_SAFETY_ARMED if self.armed else 0)
        return mavlink.MAVLink_heartbeat_message(self.mav_type, self.autopilot, base, 0, 4, 3)

    def _send(self, msg):
        data = msg.pack(self.mav)
        self.mav.seq = (self.mav.seq + 1) % 256
        self.sent += 1
        try:
            if self.mode == 'dial':
                if self.tcp is not None:
                    self.tcp.send(data)
            elif self.mode == 'push':
                self.sock.sendto(data, self.target)
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            self._hang_up()

    def _hang_up(self):
        if self.tcp is not None:
            self.tcp.close()
            self.tcp = None
            self.next_dial = time.perf_counter() + 1.0

    def step(self, now):
        if self.mode == 'dial' and self.tcp is None:
            self._dial(now)
        if self.silent or self.mode == 'wait':
            return
        if now >= self.next_hb:
            self.next_hb = now + 1.0
            self._send(self.heartbeat())
        while self.rate_hz and now >= self.next_tm:
            self.next_tm += 1.0 / self.rate_hz
            if self.next_tm < now - 0.5:
                self.next_tm = now
            self._send(mavlink.MAVLink_attitude_message(int((now - self.boot) * 1000) & 0xFFFFFFFF, 0, 0, 0, 0, 0, 0))

    def _dial(self, now):
        if self.dialing is None:
            if now < self.next_dial or self.silent:
                return
            self.dialing = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.dialing.setblocking(False)
            self.dialing.bind((self.ip, 0))
            self.dialing.connect_ex(self.target)
            self.dial_since = now
        _r, writable, failed = select.select([], [self.dialing], [self.dialing], 0)
        if writable and not failed:
            self.tcp, self.dialing = self.dialing, None
            self.next_hb = now
        elif failed or now - self.dial_since > 6:
            self.dialing.close()
            self.dialing, self.next_dial = None, now + 1.0

    def read(self):
        if self.mode == 'dial':
            data = None
            while self.tcp is not None:
                try:
                    data = self.tcp.recv(65535)
                except (BlockingIOError, InterruptedError):
                    return
                except OSError:
                    data = b''
                if not data:
                    self._hang_up()
                    return
                self._count(data)
            return
        for data, _addr in _read(self.sock):
            self._count(data)

    def _count(self, data):
        msgs = [m for m in self.parser.parse_buffer(data) or [] if m.get_type() != 'BAD_DATA']
        if not msgs:
            self.received['bytes'] += len(data)
        for msg in msgs:
            kind = msg.get_type()
            if is_uid_request(msg):
                kind = 'uid request'
                self._send(mavlink.MAVLink_autopilot_version_message(
                    0, 0, 0, 0, 0, bytes(8), bytes(8), bytes(8), 0, 0, self.uid))
            elif kind == 'COMMAND_LONG':
                kind = 'COMMAND_LONG {}'.format(msg.command)
            elif kind == 'TIMESYNC' and msg.tc1 == 0 and self.timesync:
                self._send(mavlink.MAVLink_timesync_message(
                    int((time.perf_counter() - self.boot) * 1e9) + self.sysid, msg.ts1))
            self.received[kind] += 1

    def close(self):
        for sock in (self.sock, self.tcp, self.dialing):
            if sock is not None:
                sock.close()
        self.sock = self.tcp = self.dialing = None


class Crowd:
    """All light robots on one thread."""

    def __init__(self):
        self.robots = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='robot-net-crowd', daemon=True)

    def add(self, robot):
        with self._lock:
            self.robots.append(robot)
        if not self.thread.is_alive():
            self.thread.start()
        return robot

    def remove(self, robot):
        with self._lock:
            self.robots.remove(robot)
        robot.close()

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                robots = list(self.robots)
                socks = {s: r for r in robots for s in (r.sock or r.tcp,) if s is not None}
                try:
                    ready = select.select(list(socks), [], [], 0)[0] if socks else []
                except (OSError, ValueError):
                    ready = []
                now = time.perf_counter()
                for sock in ready:
                    socks[sock].read()
                for robot in robots:
                    robot.step(now)
            self._stop.wait(0.005)

    def close(self):
        self._stop.set()
        if self.thread.is_alive():
            self.thread.join(2)
        for robot in self.robots:
            robot.close()


class CrowdProcess:
    """The other robots in their own process (the load test: their work must not cost our interpreter)."""

    def __init__(self, port, n, rate_hz, sysid=1, dial=0):
        self.proc = subprocess.Popen(
            [sys.executable, '-m', 'tools.sim.robot_net', '--crowd', str(n), '--port', str(port), '--rate-hz',
             str(rate_hz), '--sysid', str(sysid), '--dial', str(dial)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        assert self.proc.stdout.readline().strip() == 'ready'

    def finish(self):
        """What they received (address -> type -> count) and how many messages they sent."""
        out, _err = self.proc.communicate('stop\n', timeout=10)
        data = json.loads(out)
        return data['received'], data['sent']


class Noise:
    """Something on the port that is no robot. Kinds: gcs, random, rtsp, http; from `ip` (default: a stranger)."""

    def __init__(self, ip, target, kind, rate_hz=20.0, seed=0):
        self.kind, self.target, self.rng = kind, target, random.Random(seed)
        self.sock = _udp(ip, 0)
        self.period = 1.0 / rate_hz
        self.mav = mavlink.MAVLink(None, srcSystem=255, srcComponent=190)
        self.received = 0
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='robot-net-noise', daemon=True)
        self.thread.start()

    def packet(self):
        if self.kind == 'gcs':
            data = mavlink.MAVLink_heartbeat_message(6, 8, 0, 0, 4, 3).pack(self.mav)
            self.mav.seq = (self.mav.seq + 1) % 256
            return data
        if self.kind == 'rtsp':
            return b'OPTIONS rtsp://camera/1 RTSP/1.0\r\nCSeq: 1\r\n\r\n'
        if self.kind == 'http':
            return b'GET / HTTP/1.1\r\nHost: robot\r\n\r\n'
        data = bytearray(self.rng.randbytes(self.rng.randrange(1, 300)))
        if self.rng.random() < 0.5:
            data[0] = self.rng.choice((0xFD, 0xFE))
        return bytes(data)

    def _run(self):
        while not self._stop.wait(self.period):
            try:
                self.sock.sendto(self.packet(), self.target)
            except OSError:
                pass
            self.received += len(_read(self.sock))

    def close(self):
        self._stop.set()
        self.thread.join(2)
        self.sock.close()


class TalkingServer:
    """A TCP server that is no robot: it says `text` to everybody (an RTSP camera, a web server)."""

    def __init__(self, ip, port, text=b'RTSP/1.0 400 Bad Request\r\n\r\n'):
        self.text = text
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind((ip, port))
        self.server.listen(4)
        self.server.settimeout(0.1)
        self.clients = []
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='robot-net-server', daemon=True)
        self.thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                conn, _addr = self.server.accept()
            except (socket.timeout, OSError):
                continue
            self.clients.append(conn)
            if self.text:
                conn.sendall(self.text)

    def close(self):
        self._stop.set()
        self.thread.join(2)
        for conn in self.clients + [self.server]:
            conn.close()


# --- the network ---------------------------------------------------------------------------------------
class WrongRobot(AssertionError):
    """The invariant is broken: another robot received something from us."""


class Net:
    def __init__(self, seed=0, port=None):
        self.seed = seed
        self.rng = random.Random(seed)
        block = next(_blocks) % (250 * 250)
        self._prefix = '127.{}.{}.'.format(1 + block // 250, 1 + block % 250)
        self._last = 1
        self.port = port or self._free_port()
        self.pc = (PC, self.port)
        self.robots, self.hubs, self.noises, self.closers = [], [], [], []
        self.crowd = Crowd()
        self._uid = itertools.count(0x17000000 + self.rng.randrange(1 << 20) * 256)

    @staticmethod
    def _free_port():
        """One number that is free here for UDP and for TCP."""
        for _i in range(50):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u, \
                    socket.socket(socket.AF_INET, socket.SOCK_STREAM) as t:
                u.bind((PC, 0))
                try:
                    t.bind((PC, u.getsockname()[1]))
                except OSError:
                    continue
                return u.getsockname()[1]
        raise OSError('no free port')

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def address(self):
        self._last += 1
        return self._prefix + str(self._last)

    def _fake(self, transport, typed, types, sysid, args):
        parsed = fake_robot.parse_args(['--quiet', '--sysid', str(sysid), '--uid', str(next(self._uid)),
                                        *map(str, args)])
        robot = NetRobot(parsed, transport, typed, types)
        self.robots.append(robot)
        robot.start()
        return robot

    def robot(self, kind='udp_wait', sysid=1, args=(), ip=None, **options):
        """The robot of one board kind; robot.typed is what the user types, robot.types what fits it. For several
        robots behind one address robot.twin is the other one."""
        ip = ip or self.address()
        typed, types = (ip, self.port), ('auto', KINDS[kind])
        seed = self.rng.randrange(1 << 30)
        if kind == 'no_timesync':
            args = ('--no-timesync', *args)
        if kind in ('tcp_server', 'tcp_server_many'):
            board = (fake_robot.TcpListen if kind == 'tcp_server' else TcpMany)(ip, self.port)
        elif kind == 'tcp_dial':
            board = TcpDial(ip, self.port, self.pc, seed=seed, **options)
        else:
            if kind == 'udp_server':
                options.setdefault('hold_client_s', 3.0)
            elif kind == 'udp_other':
                options.setdefault('answer_ip', self.address())
            elif kind in ('udp_push', 'udp_push_follow'):
                options.setdefault('push_to', self.pc)
                options.setdefault('source_port', 0)
                options.setdefault('follow', kind == 'udp_push_follow')
            board = UdpBoard(ip, self.port, seed=seed, **options)
        if kind in ('two_sysids', 'twins', 'companion'):
            hub = Hub(board)
            self.hubs.append(hub)
            robot = self._fake(hub.port(sysid), typed, types, sysid, args)
            other = sysid if kind == 'twins' else sysid + 1
            if kind == 'companion':
                robot.twin = self._companion(hub, sysid)
            else:
                robot.twin = self._fake(hub.port(other), typed, types, other, args)
            hub.thread.start()
            return robot
        robot = self._fake(board, typed, types, sysid, args)
        if kind == 'ports':                       # the neighbour on the next port of the same address
            robot.twin = self.crowd.add(LightRobot(ip, self.port, self.pc, sysid=sysid, source_port=self.port + 1))
        return robot

    def _companion(self, hub, sysid):
        """A companion computer behind the hub (compid 191) that answers TIMESYNC with its own clock."""
        port = hub.port(sysid)
        light = LightRobot('127.0.0.1', 0, self.pc, sysid=sysid, compid=191, mode='wait',
                           mav_type=mavlink.MAV_TYPE_ONBOARD_CONTROLLER, autopilot=mavlink.MAV_AUTOPILOT_INVALID)
        light._send = lambda msg: hub.endpoint.send(_packed(light.mav, msg))
        stop = threading.Event()

        def run():
            next_hb = 0.0
            while not stop.wait(0.01):
                for data in port.receive(None):
                    light._count(data)
                if time.perf_counter() >= next_hb and hub.endpoint.connected:
                    next_hb = time.perf_counter() + 1.0
                    light._send(light.heartbeat())
        thread = threading.Thread(target=run, name='robot-net-companion', daemon=True)
        thread.start()
        self.closers += [stop.set, lambda: thread.join(2), light.close]
        return light

    def others(self, n, sysid=1, rate_hz=10.0, mode='push', ip=None, **options):
        """n other robots with this sysid; mode push (UDP, to our port), dial (TCP, to our port) or wait (silent: any
        packet they get is a fault)."""
        return [self.crowd.add(LightRobot(ip or self.address(), self.port, self.pc, sysid=sysid, mode=mode, rate_hz=rate_hz,
                                          **options)) for _i in range(n)]

    def noise(self, kind, ip=None, **options):
        noise = Noise(ip or self.address(), self.pc, kind, seed=self.rng.randrange(1 << 30), **options)
        self.noises.append(noise)
        return noise

    def server(self, text=b'RTSP/1.0 400 Bad Request\r\n\r\n', ip=None):
        """(ip, port) of a TCP server that is no robot."""
        ip = ip or self.address()
        self.closers.append(TalkingServer(ip, self.port, text).close)
        return ip, self.port

    # -- the invariant --------------------------------------------------------------------------------
    def wrong(self, chosen=None, allowed=()):
        """{address: {type: count}} of everything robots other than `chosen` (NetRobots) received from us."""
        chosen = [chosen] if isinstance(chosen, NetRobot) else list(chosen or [])
        out = {}
        for robot in self.crowd.robots:
            got = {k: n for k, n in robot.received.items() if k not in allowed}
            if got:
                out['{}/{}'.format(robot.ip, robot.compid)] = got
        for robot in self.robots:
            if robot in chosen:
                continue
            got = robot.received()
            if chosen and any(robot.typed == c.typed for c in chosen):       # behind the same address: broadcasts
                got = {k: n for k, n in got.items() if k not in ('HEARTBEAT', 'TIMESYNC')}
            if got:
                out['{}#{}'.format(robot.typed[0], robot.args.sysid)] = got
        for i, noise in enumerate(self.noises):
            if noise.received:
                out['noise {} {}'.format(i, noise.kind)] = {'datagrams': noise.received}
        return out

    def check(self, chosen=None, allowed=()):
        wrong = self.wrong(chosen, allowed)
        if wrong:
            raise WrongRobot('seed {}: other robots received: {}'.format(self.seed, wrong))

    # -- our side -------------------------------------------------------------------------------------
    def settings(self, kind, typed, **values):
        """LinkSettings of our side for one type of connection and a typed address ('' = none)."""
        from robot.settings import LinkSettings
        host, port = typed if typed else ('', self.port)
        values.setdefault('local_port', self.port)
        return LinkSettings(transport=kind, host=host, port=port, bind_host=PC, **values)

    def close(self):
        for closer in self.closers:
            closer()
        for noise in self.noises:
            noise.close()
        self.crowd.close()
        for robot in self.robots:
            robot.stop()
        for hub in self.hubs:
            hub.close()


def _packed(mav, msg):
    data = msg.pack(mav)
    mav.seq = (mav.seq + 1) % 256
    return data


class Drive:
    """Our side as teleop uses the link: once there is a robot, the sticks go to it `rate_hz` times a second."""

    def __init__(self, settings, rate_hz=25.0, x=300):
        from robot.link import MavLink
        self.link = MavLink(settings)
        self.period, self.x = 1.0 / rate_hz, x
        self.t0 = self.connected_at = None
        self.hints, self.sent = [], 0
        self.link.subscribe('state', self._on_state)
        self.link.subscribe('hint', lambda code, text: self.hints.append((code, text)))
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='robot-net-drive', daemon=True)

    def _on_state(self, _old, new, _status):
        if new.value == 'CONNECTED' and self.connected_at is None:
            self.connected_at = time.perf_counter()

    def start(self):
        self.t0 = time.perf_counter()
        self.link.start()
        self.thread.start()
        return self

    def _run(self):
        next_t = time.perf_counter()
        while not self._stop.is_set():
            target = self.link.status().target
            if target is not None:
                self.sent += bool(self.link.send(
                    mavlink.MAVLink_manual_control_message(target.sysid, self.x, 0, 500, 0, 0), hold=True))
            next_t = max(next_t + self.period, time.perf_counter())
            self._stop.wait(max(0.0, next_t - time.perf_counter()))

    def wait_connected(self, timeout):
        """Seconds from the start to CONNECTED, or None."""
        end = time.perf_counter() + timeout
        while self.connected_at is None and time.perf_counter() < end:
            time.sleep(0.01)
        return None if self.connected_at is None else self.connected_at - self.t0

    def wait_state(self, name, timeout):
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            if self.link.state.value == name:
                return True
            time.sleep(0.01)
        return False

    def close(self):
        self._stop.set()
        if self.thread.is_alive():
            self.thread.join(2)
        self.link.close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *_exc):
        self.close()


# --- the matrix ----------------------------------------------------------------------------------------
def run_case(kind, how, others, seed=1, drive_s=1.0, timeout_s=8.0, loss=0.0):
    """One cell: connect to a robot of `kind` with the type `how` among `others` more robots; a dict of numbers."""
    with Net(seed) as net:
        net.others(others - others // 4)                         # most push, some dial, one more only waits
        net.others(others // 4, mode='dial')
        net.others(1 if others else 0, mode='wait')
        robot = net.robot(kind, args=('--loss', loss) if loss else ())
        time.sleep(0.3)                                          # everybody is on the air
        out = {'kind': kind, 'type': how, 'others': others, 'seed': seed, 'loss': loss}
        try:
            settings = net.settings(how, robot.typed)
            settings.validate()
        except (TypeError, ValueError) as exc:
            return dict(out, error=str(exc))
        with Drive(settings) as drive:
            took = drive.wait_connected(timeout_s)
            time.sleep(drive_s if took is not None else 0.2)
            right = sum(robot.received().get(k, 0) for k in CONTROL)
        wrong = net.wrong(robot)
        return dict(out, connect_s=took, right=right, wrong=sum(sum(v.values()) for v in wrong.values()),
                    wrong_sticks=sum(v.get(k, 0) for v in wrong.values() for k in CONTROL), who=wrong,
                    hint=drive.hints[-1][0] if drive.hints else None)


def _case_line(row):
    took = row.get('connect_s')
    return '{:<16} {:<11} others {:>2}: {}  right {:>3}  WRONG {:>3}{}'.format(
        row['kind'], row['type'], row['others'], row.get('error') or ('{:5.2f} s'.format(took) if took is not None
                                                                      else 'nobody '),
        row.get('right', 0), row.get('wrong', 0), '  ({})'.format(row['hint']) if row.get('hint') else '')


def matrix(kinds, types, others, seed, jobs, loss=0.0):
    """Every cell in its own process, `jobs` at a time (separate interpreters: one cell does not slow another)."""
    from concurrent.futures import ProcessPoolExecutor
    cells = [(k, t, n) for k in kinds for t in (types or ('auto', KINDS[k])) for n in others]
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(run_case, k, t, n, seed + i, loss=loss) for i, (k, t, n) in enumerate(cells)]
        rows = []
        for future in futures:
            rows.append(future.result())
            print(_case_line(rows[-1]), flush=True)
    return rows


def _crowd_main(args):
    net = Net(args.seed, port=args.port)
    net.others(args.crowd, sysid=args.sysid, rate_hz=args.rate_hz)
    net.others(args.dial, sysid=args.sysid, rate_hz=args.rate_hz, mode='dial')
    print('ready', flush=True)
    sys.stdin.readline()
    print(json.dumps({'received': net.wrong(), 'sent': sum(r.sent for r in net.crowd.robots)}), flush=True)
    net.close()
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='python -m tools.sim.robot_net', description=__doc__.split('\n\n')[0])
    p.add_argument('--kinds', default=','.join(KINDS), help='board kinds, comma separated (default: all)')
    p.add_argument('--types', default='', help='connection types (default: auto and the one that fits the kind)')
    p.add_argument('--others', default='0,1,5,20', help='numbers of other robots (default 0,1,5,20)')
    p.add_argument('--loss', type=float, default=0.0, help='packet loss of the chosen robot, 0..1 (default 0)')
    p.add_argument('--seed', type=int, default=1)
    p.add_argument('--jobs', type=int, default=3, help='cells at a time (default 3)')
    p.add_argument('--out', default='', help='JSON result file')
    p.add_argument('--crowd', type=int, default=0, help='only N other robots that send to --port, until stdin says stop')
    p.add_argument('--dial', type=int, default=0, help='with --crowd: N more that dial --port over TCP')
    p.add_argument('--port', type=int, default=None)
    p.add_argument('--rate-hz', type=float, default=50.0)
    p.add_argument('--sysid', type=int, default=1)
    args = p.parse_args(argv)
    if args.crowd or args.dial:
        return _crowd_main(args)
    kinds = args.kinds.split(',')
    unknown = sorted(set(kinds) - set(KINDS))
    if unknown:
        p.error('unknown kinds {}, expected {}'.format(unknown, list(KINDS)))
    rows = matrix(kinds, [t for t in args.types.split(',') if t], [int(n) for n in args.others.split(',')], args.seed,
                  args.jobs, args.loss)
    wrong = sum(r.get('wrong', 0) for r in rows)
    print('{} cells, packets to wrong robots: {}'.format(len(rows), wrong))
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as f:
            json.dump(rows, f, indent=1)
    return 1 if wrong else 0


if __name__ == '__main__':
    sys.exit(main())
