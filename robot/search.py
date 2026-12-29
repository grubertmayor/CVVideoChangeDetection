"""S17: look for the robot behind the typed address on every path of a connection type at once: UDP (both ways, one
socket), TCP client, TCP listen. One thread, one select; robot.chosen_robot.RobotCheck decides on each path who the robot
is, the same rule the link uses while it drives. The link (type Auto, TCP listen) and the form's check share this.

    search = RobotSearch(settings, ['udp_client', 'tcp_client', 'tcp_listen'])
    while not search.done:
        search.step(0.05)
    search.found        # Found: method, transport (open, handed over), check, verdict; or None
    search.refusal      # Verdict 'several' / 'several_same': robots behind the address nobody can tell apart
    search.close()      # every socket that was not handed over

The first proven path wins. TCP waits up to PREFER_UDP_S for UDP: on a bad link TCP piles up old commands. Every number
goes out once, on one path only. Nothing is written to anybody but the typed address and the connections it opened.
search.evidence(now) is what robot.reasons makes the causes of a failure from.
"""
import collections
import dataclasses
import ipaddress
import logging
import select
import socket
import threading
import time

from robot import firewall
from robot.chosen_robot import LISTEN_S, RobotCheck, Verdict, same_autopilot
from robot.mavlink_v2 import UdpParsers, mavlink
from robot.reasons import Evidence
from robot.transports import _Closed, _OpenError, _TcpServer, _TcpSide, _TcpStream, _Udp

log = logging.getLogger(__name__)

PREFER_UDP_S = 1.5           # after a TCP hit: how long UDP may still answer
BOTH_WAYS_S = 0.5            # after a UDP hit: how long a TCP connection that already brought a robot may still decide
FIRST_S = 4.0                # the method that worked last time is tried alone this long
NOT_FOUND_S = 6.0            # then the user is told, with reasons; the search goes on
GIVE_UP_S = 20.0             # a robot that was never reached: the search ends here
TCP_AGAIN_S = 1.0            # a refused or closed TCP connection is tried again after this
RESOLVE_AGAIN_S = 3.0
BEAT_EVERY_S = 0.5           # our HEARTBEAT on a TCP connection that is looked at
MAX_PROBES = 4               # connections of one address looked at together; more: the oldest silent one goes
BOTH_LIVE = 3                # HEARTBEATs of each of two connections: both robots (or both ways of one) are alive
METHODS = ('udp_client', 'udp_listen', 'tcp_client', 'tcp_listen')
AUTO_METHODS = ('udp_client', 'tcp_client', 'tcp_listen')      # 'udp_client' listens on the same socket


def our_heartbeat():
    return mavlink.MAVLink_heartbeat_message(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0,
                                             mavlink.MAV_STATE_ACTIVE, 3)


def packer(settings):
    """msg -> bytes with our own ids and one sequence."""
    tx = mavlink.MAVLink(None, srcSystem=settings.gcs_sysid, srcComponent=settings.gcs_compid)

    def pack(msg):
        data = msg.pack(tx)
        tx.seq = (tx.seq + 1) % 256
        return data
    return pack


def number_request(number):
    return mavlink.MAVLink_timesync_message(0, number)


def live_messages(messages):
    """Valid MAVLink only (random bytes parse as BAD_DATA or as unknown ids whose CRC cannot be checked)."""
    return [m for m in messages if m.get_type() != 'BAD_DATA' and not m.get_type().startswith('UNKNOWN')]


class TcpProbe:
    """A TCP connection that is looked at before it may carry control: its own parser and its own RobotCheck."""

    def __init__(self, stream, address, now, settings):
        self.stream, self.address, self.since = stream, address, now
        self.check = RobotCheck(address, now, stream=True, sysid=settings.target_sysid, expected=settings.expected_sysid)
        self.parser = mavlink.MAVLink(None)
        self.parser.robust_parsing = True
        self.beats = {}               # (sysid, compid) -> [first, last, count, message] of vehicles
        self.stations = set()         # (sysid, compid) of ground stations
        self.received = self.frames = 0
        self._next_beat = now

    @property
    def sock(self):
        return self.stream.sock

    def read(self, now, heard=None):
        """What came; _Closed when the other side closed it."""
        chunks = self.stream.receive()
        closed = bool(chunks) and chunks[-1] is None
        for data in chunks[:-1] if closed else chunks:
            self.received += len(data)
            if heard is not None:
                heard.feed(data, self.address, now, 'tcp')
            try:
                messages = live_messages(self.parser.parse_buffer(data) or [])
            except mavlink.MAVError as exc:
                log.debug('not MAVLink on a TCP connection: %s', exc)
                continue
            self.frames += len(messages)
            for msg in messages:
                self.check.feed(msg, None, now)
                if msg.get_type() == 'HEARTBEAT' and msg.type == mavlink.MAV_TYPE_GCS:
                    self.stations.add((msg.get_srcSystem(), msg.get_srcComponent()))
        source = self.check.sources.get(None)
        for key, (when, msg) in (source.heartbeats.items() if source is not None else ()):
            seen = self.beats.setdefault(key, [when, when - 1, 0, msg])
            if when > seen[1]:
                seen[1:] = [when, seen[2] + 1, msg]
        if closed:
            raise _Closed('closed by peer')

    def speak(self, now, pack):
        """Our HEARTBEAT (a robot may wait for one) and the numbers the check asks for; dropped when the socket is full."""
        try:
            if now >= self._next_beat:
                self._next_beat = now + BEAT_EVERY_S
                self.stream.send(pack(our_heartbeat()), droppable=True)
            for kind, number, _addr in self.check.due(now):
                if kind == 'number':
                    self.stream.send(pack(number_request(number)), droppable=True)
        except OSError as exc:                    # closed meanwhile: the next read says so
            log.debug('a TCP connection does not take our packets: %s', exc)

    def take(self, key=None):
        """The stream for the link: it goes on with this parser; the vehicle's last HEARTBEAT is handled again."""
        beat = self.beats.get(key)
        self.stream.parser = self.parser
        self.stream.messages = [(beat[1], beat[3])] if beat else []
        return self.stream

    def close(self):
        self.stream.close()


@dataclasses.dataclass
class Found:
    method: str                       # 'udp_client', 'udp_listen', 'tcp_client', 'tcp_listen'
    transport: object                 # open, now the caller's; its parser goes on with the stream
    check: RobotCheck
    verdict: Verdict
    server: object = None             # tcp_listen: our listening port, now the caller's
    waiting: list = dataclasses.field(default_factory=list)     # tcp_listen: other connections of the same address


class _UdpPath:
    """One socket: it listens, and (unless the type only listens) writes to the typed address."""
    muted = False

    def __init__(self, search, method):
        self.search, self.kind = search, method
        self.settings = search.settings.for_method(method)
        self.transport = self.check = None
        self.parsers = UdpParsers()
        self._next_beat = 0.0
        self.received = self.frames = 0                      # from behind the typed address
        self.stations = set()

    def open(self, now):
        s = dataclasses.replace(self.settings, host=self.search.address or '')
        self.transport = _Udp(s, holder=False)
        self.check = RobotCheck(self.transport.address or ('', 0), now, write=s.method == 'udp_client',
                                listen_s=LISTEN_S if s.local_port else 0.0, sysid=s.target_sysid,
                                expected=s.expected_sysid)

    def socks(self):
        return ([self.transport.sock], []) if self.transport is not None else ([], [])

    def step(self, ready, _writable, now):
        if self.transport is None:
            return
        check = self.check
        if self.transport.sock in ready:
            for data, addr in self.transport.receive():
                if self.search.heard is not None:
                    self.search.heard.feed(data, addr, now)
                if not check.admits(addr, data, now):
                    continue
                self.received += len(data)
                try:
                    messages = live_messages(self.parsers.feed(addr, data, now))
                except mavlink.MAVError as exc:
                    log.debug('not MAVLink from the typed address: %s', exc)
                    continue
                self.frames += len(messages)
                for msg in messages:
                    check.feed(msg, addr, now)
                    if msg.get_type() == 'HEARTBEAT' and msg.type == mavlink.MAV_TYPE_GCS:
                        self.stations.add((msg.get_srcSystem(), msg.get_srcComponent()))
        if self.transport.unreachable:
            self.transport.unreachable = False
            check.unreachable(now)
        due = check.due(now) if not self.muted else []
        if (not due and self.search.keep and check.write and not self.muted and now >= self._next_beat
                and (verdict := check.verdict(now)) is not None and verdict.kind != 'one'):
            self._next_beat = now + BEAT_EVERY_S         # the list: such a server writes only to who writes to it
            due = [('heartbeat', None, check.address)]
        for kind, number, addr in due:
            try:
                self.transport.send_to(self.search.pack(our_heartbeat() if kind == 'heartbeat' else
                                                        number_request(number)), addr)
                self.search.worked(self.kind)
            except OSError as exc:
                self.search.failed(self.kind, 'socket_error', {'error': exc}, now)

    def verdict(self, now):
        return self.check.verdict(now) if self.check is not None else None

    def checking(self, now):
        return self.check is not None and self.check.checking(now)

    @property
    def silent_for_sure(self):
        """ICMP said that nobody listens on the typed port, and nothing ever came."""
        return self.check is not None and self.check.closed_at is not None and not self.received

    def strangers(self, now):
        return self.check.strangers(now) if self.check is not None else 0

    def hand_over(self, verdict):
        transport, self.transport = self.transport, None
        transport.parser, transport.messages = self.parsers, []
        return Found(self.kind, transport, self.check, verdict)

    def close(self):
        if self.transport is not None:
            self.transport.close()
            self.transport = None


class _TcpClientPath:
    """We dial the robot; refused or closed: again after a second."""

    def __init__(self, search, method):
        self.search, self.kind = search, method
        self.settings = search.settings.for_method(method)
        self.side = self.probe = None
        self._next = 0.0
        self.received = self.frames = 0
        self.stations = set()

    method = 'tcp_client'

    def open(self, now):
        self._next = now

    def socks(self):
        if self.probe is not None:
            return [self.probe.sock], []
        return [], [self.side.sock] if self.side is not None else []

    def _failed(self, code, fmt, now):
        for part in (self.side, self.probe):
            if part is not None:
                part.close()
        self.side = self.probe = None
        self._next = now + TCP_AGAIN_S
        self.search.failed(self.kind, code, fmt, now)

    def step(self, ready, writable, now):
        try:
            if self.side is None and self.probe is None:
                if now < self._next:
                    return
                self.side = _TcpSide(dataclasses.replace(self.settings, host=self.search.address), now)
            if self.side is not None:
                if self.side.connected or self.side.sock in writable and self.side.on_connect_ready():
                    self.probe = TcpProbe(_TcpStream(self.side.sock), (self.search.address, self.settings.port), now,
                                          self.settings)
                    self.side = None
                    self.search.worked(self.kind)
                elif now - self.side.started_at > self.settings.tcp_connect_timeout_s:
                    self._failed('tcp_timeout', {}, now)
            if self.probe is not None:
                if self.probe.sock in ready:
                    self.probe.read(now, self.search.heard)
                    self.received, self.frames = max(self.received, self.probe.received), self.probe.frames
                    self.stations |= self.probe.stations
                self.probe.speak(now, self.search.pack)
        except _OpenError as exc:
            self._failed(exc.code, exc.fmt, now)
        except (_Closed, OSError) as exc:
            self._failed('tcp_reset', {'error': exc}, now)

    def ask(self, data, addr):
        """A question of the list to the robot on this connection."""
        if self.probe is not None and self.probe.address == addr:
            self.probe.stream.send(data, droppable=True)

    def verdict(self, now):
        return self.probe.check.verdict(now) if self.probe is not None else None

    def checking(self, now):
        return self.probe is not None and self.probe.check.checking(now)

    @property
    def check(self):
        return self.probe.check if self.probe is not None else None

    def strangers(self, _now):
        return 0

    def hand_over(self, verdict):
        probe, self.probe = self.probe, None
        return Found(self.method, probe.take(verdict.key), probe.check, verdict)

    def close(self):
        for part in (self.side, self.probe):
            if part is not None:
                part.close()
        self.side = self.probe = None


class _TcpListenPath:
    """The robot dials us: every connection from its address is looked at on its own."""
    method = 'tcp_listen'

    def __init__(self, search, method):
        self.search, self.kind = search, method
        self.settings = search.settings.for_method(method)
        self.server, self.probes, self._best = None, [], None
        self.received = self.frames = 0
        self.stations = set()

    def open(self, now):
        self.server = _TcpServer(self.settings, self.search.address, keep=self.search.heard is not None, holder=False)

    def socks(self):
        if self.server is None:
            return [], []
        return ([self.server.sock] + [p.sock for p in self.probes]
                + [stream.sock for stream, _addr in self.server.guests or ()]), []

    def step(self, ready, _writable, now):
        if self.server is None:
            return
        if self.server.sock in ready:
            accept_probes(self.server, self.probes, self.settings, now)
        serve_probes(self.probes, ready, now, self.search.pack, self.search.heard)
        for guest in list(self.server.guests or ()):
            stream, addr = guest
            if stream.sock in ready:
                chunks = _read_guest(stream)
                for data in chunks:
                    if data is not None:
                        self.search.heard.feed(data, addr, now, 'tcp')
                if not chunks or chunks[-1] is None:
                    self.server.guests.remove(guest)
                    stream.close()
        self.received = max([self.received] + [p.received for p in self.probes])
        self.frames = max([self.frames] + [p.frames for p in self.probes])
        self.stations = self.stations.union(*(p.stations for p in self.probes))

    def ask(self, data, addr):
        """A question of the list to the robot on this connection."""
        for stream, known in [(p.stream, p.address) for p in self.probes] + (self.server.guests or []):
            if known == addr:
                stream.send(data, droppable=True)

    def verdict(self, now):
        """The first decided connection, unless another one of this address is alive with another robot on it."""
        self._best = None
        for probe in self.probes:
            verdict = probe.check.verdict(now)
            if verdict is None:
                continue
            if verdict.kind != 'one':
                return verdict
            for other in self.probes:
                if other is not probe and (two := two_robots(probe, other, verdict.key, now)):
                    return two
            if self._best is None:
                self._best = probe
        return self._best.check.verdict(now) if self._best is not None else None

    def checking(self, now):
        return any(probe.check.checking(now) for probe in self.probes)

    @property
    def check(self):
        return self._best.check if self._best is not None else None

    def strangers(self, now):
        return self.server.others(now) if self.server is not None else 0

    def hand_over(self, verdict):
        self.probes.remove(self._best)
        found = Found(self.method, self._best.take(verdict.key), self._best.check, verdict, self.server, self.probes)
        self.server, self.probes = None, []
        return found

    def close(self):
        for probe in self.probes:
            probe.close()
        self.probes = []
        if self.server is not None:
            self.server.close()
            self.server = None


def accept_probes(server, probes, settings, now):
    """New connections of the robot's address, waiting to be looked at."""
    for stream, addr in server.accept(now):
        while len(probes) >= MAX_PROBES:
            oldest = min(probes, key=lambda p: max([b[1] for b in p.beats.values()] or [p.since]))
            probes.remove(oldest)
            oldest.close()
        probes.append(TcpProbe(stream, addr, now, settings))


def _read_guest(stream):
    try:
        return stream.receive()
    except (_Closed, OSError):
        return []


def serve_probes(probes, ready, now, pack, heard=None):
    """Read and question them; a closed one leaves the list."""
    for probe in list(probes):
        try:
            if probe.sock in ready:
                probe.read(now, heard)
            probe.speak(now, pack)
        except (_Closed, OSError) as exc:
            log.debug('a waiting TCP connection closed: %s', exc)
            probes.remove(probe)
            probe.close()


def two_robots(one, two, key, now):
    """Two connections from one address, both alive: a Verdict that refuses when they lead to two robots, else None.
    Robots with different numbers can be told apart by the number the user picked (key), then nothing is refused."""
    first, second = one.beats.get(key), next((b for b in two.beats.items() if now - b[1][1] < 3.0), None)
    if first is None or second is None or now - first[1] > 3.0:
        return None
    vehicles = tuple(sorted({key: first[3], second[0]: second[1][3]}.items(), key=lambda kv: kv[0]))
    if second[0] != key:
        return None if one.check.sysid or one.check.expected == key[0] else Verdict('several', vehicles=vehicles)
    same = same_autopilot(one.check, two.check, key)
    if same is None and min(first[2], second[1][2]) < BOTH_LIVE:
        return None                                # not known yet; without TIMESYNC it stays unknown: refuse then
    return None if same else Verdict('several_same', vehicles=vehicles)


_PATHS = {'udp_client': _UdpPath, 'udp_listen': _UdpPath, 'tcp_client': _TcpClientPath, 'tcp_listen': _TcpListenPath}


class RobotSearch:
    def __init__(self, settings, methods=AUTO_METHODS, first=None, pack=None, heard=None, asking=False, keep=False):
        """first: the method that worked last time, tried alone for FIRST_S. heard: robot.heard.HeardRobots, gets
        everything that comes from everybody (the list of robots); asking: their boards are asked too. keep: only look:
        nothing is handed over, `verdicts` tells every path that found the robot (a check of the connection)."""
        self.settings, self.heard, self.asking, self.keep = settings, heard, asking, keep
        self.verdicts = {}                             # method -> Verdict (keep)
        self.pack = pack or packer(settings)
        self.opened = time.perf_counter()
        self.found = self.refusal = None
        self.failures = collections.OrderedDict()      # method -> (code, fmt, when): the last failure of each path
        self._holders = {}                             # (proto, port) -> text with the program that holds it, or None
        self.address = None                            # the typed address as an IP
        self._lookup = None
        self._firewall = None                          # FirewallLook, once the search has failed
        self._look_at = self.opened
        self._tcp_since = self._udp_since = None
        if first in ('udp_client', 'udp_listen') and first not in methods and 'udp_client' in methods:
            first = 'udp_client'                       # one socket works both ways
        self.paths = {}
        for method in methods:
            later = FIRST_S if first in methods and method != first else 0.0
            self.paths[method] = [_PATHS[method](self, method), self.opened + later, False]
        self._find_address(self.opened)

    @property
    def done(self):
        return self.found is not None or self.refusal is not None

    def failed(self, method, code, fmt, now):
        fmt = dict(fmt)
        if code == 'listen_busy':
            key = fmt['proto'].lower(), fmt['port']
            if key not in self._holders:               # netstat may take seconds: asked once, aside
                self._holders[key] = None
                threading.Thread(target=self._who_holds, args=key, name='robot-search-holder', daemon=True).start()
            fmt['text'] = self._holders[key] or fmt['text']
        self.failures[method] = (code, fmt, now)

    def _who_holds(self, proto, port):
        from robot.autodetect import busy_text         # lazy: no cycle
        self._holders[(proto, port)] = busy_text(port, proto)

    @property
    def naming(self):
        """The name of the program that holds a busy port is still looked up."""
        return any(text is None for text in self._holders.values())

    def busy_text(self, fmt):
        return self._holders.get((fmt['proto'].lower(), fmt['port'])) or fmt['text']

    def worked(self, method):
        """The path is open again: its earlier failure is no longer the reason."""
        self.failures.pop(method, None)

    def checking(self, now):
        """A robot is heard behind the address, it is not sure yet that it is one only: not found is not said now."""
        return not self.done and any(path.checking(now) for path, _at, opened in self.paths.values() if opened)

    def strangers(self, now):
        """Other robots (or callers) heard on our port."""
        return max([path.strangers(now) for path, _at, opened in self.paths.values() if opened] or [0])

    @property
    def looking(self):
        """The rules of the Windows firewall are still read."""
        return self._firewall is not None and self._firewall.pending

    def evidence(self, now, ended=False):
        """What is known about the silence (robot.reasons.reasons makes sentences of it). ended: the search is over."""
        paths = [path for path, _at, opened in self.paths.values() if opened]
        failures = {}
        for method, (code, fmt, _when) in self.failures.items():
            failures[method] = (code, dict(fmt, text=self.busy_text(fmt)) if code == 'listen_busy' else fmt)
        others = self.strangers(now)
        received = sum(p.received for p in paths)
        anything = bool(received or others or any(getattr(p.check, 'dropped', 0) for p in paths if p.check))
        if self._firewall is None and not anything and (ended or now - self.opened >= NOT_FOUND_S):
            self._firewall = firewall.Look(self.settings, self.paths)
        return Evidence(
            host=self.settings.host, port=self.settings.port, local_port=self.settings.local_port,
            methods=tuple(self.paths), failures=failures, received=received, frames=sum(p.frames for p in paths),
            stations=len(set().union(*(p.stations for p in paths))), others=others,
            closed=any(p.kind.startswith('udp') and p.silent_for_sure for p in paths),
            anything=anything, connected=any(getattr(p, 'probe', None) is not None for p in paths),
            firewall=self._firewall.verdict if self._firewall is not None else '', waited=now - self.opened)

    # -- the address ------------------------------------------------------------------------------------
    def _find_address(self, now):
        host = self.settings.host
        if not host:
            return
        if is_ip(host):
            self.address = str(ipaddress.ip_address(host))
        else:                                          # a name: looked up aside, the search can be cancelled
            self._look_at = now + RESOLVE_AGAIN_S
            self._lookup = {}
            threading.Thread(target=look_up, args=(host, self._lookup), name='robot-search-name', daemon=True).start()

    def _name(self, now):
        if self.address is not None or self._lookup is None:
            return
        if 'ip' in self._lookup:
            self.address = self._lookup['ip']
            self.failures.pop('name', None)
        elif 'error' in self._lookup:
            self.failed('name', 'resolve_failed', {'error': self._lookup['error']}, now)
            if now >= self._look_at:
                self._find_address(now)

    # -- one round --------------------------------------------------------------------------------------
    def step(self, wait):
        now = time.perf_counter()
        self._name(now)
        if self.address is not None or not self.settings.host:
            for method, entry in self.paths.items():
                path, at, opened = entry
                if not opened and now >= at:
                    try:
                        path.open(now)
                        entry[2] = True
                        self.worked(method)
                    except _OpenError as exc:          # e.g. the port is busy: the other paths go on
                        self.failed(method, exc.code, exc.fmt, now)
                        entry[1] = now + TCP_AGAIN_S
        paths = [path for path, _at, opened in self.paths.values() if opened]
        reading, writing = [], []
        for path in paths:
            r, w = path.socks()
            reading += r
            writing += w
        ready = writable = failed = ()
        if reading or writing:
            try:
                ready, writable, failed = select.select(reading, writing, writing, wait)
            except (OSError, ValueError) as exc:       # a socket died: its path notices on the next read
                log.debug('search select: %s', exc)
                time.sleep(min(wait, 0.02))
        else:
            time.sleep(wait)
        now = time.perf_counter()
        for path in paths:
            path.step(ready, [*writable, *failed], now)
        if self.asking and self.heard is not None:
            self._ask_uids(paths, now)
        if not self.done:
            self._decide(paths, now)

    def _ask_uids(self, paths, now):
        """The list wants the board of each robot in it: robot.heard says whom to ask and how often."""
        udp = next((p for p in paths if p.kind.startswith('udp') and p.transport is not None), None)
        tcp = [p for p in paths if p.kind.startswith('tcp')]
        for addr, path, msg in self.heard.questions(now):
            try:
                if path == 'tcp':
                    data = self.pack(msg)
                    for way in tcp:
                        way.ask(data, addr)
                elif path == 'udp' and udp is not None:
                    udp.transport.send_to(self.pack(msg), addr)
            except OSError as exc:
                log.debug('the board of a heard robot was not asked: %s', exc)

    def _decide(self, paths, now):
        decided = []
        for path in paths:
            verdict = path.verdict(now)
            if verdict is None:
                continue
            self.verdicts[path.kind] = verdict
            if verdict.kind != 'one':
                self.refusal = verdict
                return
            decided.append((path, verdict))
        if not decided:
            self._tcp_since = None
            return
        for i, (path, verdict) in enumerate(decided):
            for other, second in decided[i + 1:]:
                if self._different(path, verdict, other, second):
                    vehicles = {**dict(verdict.vehicles), **dict(second.vehicles)}
                    self.refusal = Verdict('several' if verdict.key != second.key else 'several_same',
                                           vehicles=tuple(sorted(vehicles.items(), key=lambda kv: kv[0])))
                    return
        if self.keep:
            return
        udp = next((d for d in decided if d[0].kind.startswith('udp')), None)
        if udp is None and any(p.kind.startswith('udp') and p.transport is not None and not p.silent_for_sure
                               for p in paths):
            self._tcp_since = self._tcp_since or now
            if now - self._tcp_since < PREFER_UDP_S:
                return
        if udp is not None and any(not p.kind.startswith('udp') and p.frames and p.verdict(now) is None for p in paths):
            self._udp_since = self._udp_since or now   # is it the same robot? its TCP answer is about to come
            if now - self._udp_since < BOTH_WAYS_S:
                return
        path, verdict = udp or decided[0]
        self.found = path.hand_over(verdict)

    @staticmethod
    def _different(path, verdict, other, second):
        """UDP and TCP of one address lead to two robots."""
        if verdict.key != second.key:
            return True
        return same_autopilot(path.check, other.check, verdict.key) is False

    def leave_typed_alone(self):
        """The list of robots goes on listening, the typed address is no longer asked."""
        for method, (path, _at, _opened) in list(self.paths.items()):
            if method == 'tcp_client':
                path.close()
                del self.paths[method]
            else:
                path.muted = True
        self.verdicts.pop('tcp_client', None)

    def close(self):
        for path, _at, _opened in self.paths.values():
            path.close()
        if self._firewall is not None:
            self._firewall.cancel()


def is_ip(host):
    try:
        return bool(ipaddress.ip_address(host))
    except ValueError:
        return False


def look_up(host, out):
    """For a thread: the IP of a name in out['ip'], or out['error']."""
    try:
        out['ip'] = socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except (OSError, IndexError, UnicodeError) as exc:
        out['error'] = exc
