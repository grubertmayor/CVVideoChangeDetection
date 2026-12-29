"""S9.2: find how to reach a robot from what the user typed (Qt-free; the UI shows the same data objects, S9.7).

    det = detect(['100.64.0.10', '14550'])          # HOST PORT / auto HOST PORT: network probes in parallel
    det = detect(['serial'])                         # every serial port, baud by baud, listening only
    det = detect(['serial', 'COM5'])                 # the baud of one port
    det.chosen.settings()                            # LinkSettings of the variant picked by the rule
    det.table()                                      # Ukrainian lines (privacy.mask them before printing)

Network (S17): robot.search looks behind the typed address on every path at once, with the very rules of the link: the
robot is the device behind the address, everybody else is only counted and never written to. No address: the robots heard
on the port are named, nobody is picked. Nothing but HEARTBEATs and numbers (TIMESYNC) is sent. A port that cannot be
opened is reported with who holds it (psutil, else netstat on Windows), never skipped silently and never changed.

Serial: each port (pyserial list_ports, with description and VID:PID) on its own thread, baud by baud (57600, 115200,
921600, then 230400, 460800, 500000), LISTENING ONLY for `serial_listen_s`: nothing is sent to a device until a valid
MAVLink frame was seen on it (an unknown USB-serial device must not receive bytes). The first hit per port stops it.

«Valid MAVLink» = a frame with a correct CRC (pymavlink drops the others as BAD_DATA). A vehicle = a HEARTBEAT of an
autopilot whose type is not a GCS (robot.link.is_vehicle_heartbeat) and not our own ids. Other GCS seen are reported
(S6.9.3), never picked. UDP wins if both network transports answer. Several robots behind the address: listed, the
caller asks which (or --sysid); with one system id nobody can tell them apart: refused.

Data objects for the UI: ProbeResult (one per variant, `on_progress(probe)` after every change), Detection (all of
them, the pick, notes). Detection never changes a connection by itself: the caller saves it (robot_profile add, after
the user's command) and never switches a transport during a session.
"""
import dataclasses
import errno
import logging
import re
import subprocess
import sys
import threading
import time

from robot import heard as heard_robots
from robot import firewall, privacy, reasons
from robot.link import HINTS, _RateLimitedLog, enum_name, is_vehicle_heartbeat
from robot.mavlink_v2 import mavlink
from robot.search import PREFER_UDP_S, RobotSearch
from robot.settings import TRANSPORTS, AutodetectSettings, LinkSettings, settings_for

log = logging.getLogger(__name__)

SERIAL_BAUDS = (57600, 115200, 921600, 230400, 460800, 500000)
RTT_WAIT_S = 1.0
HOLDER_WAIT_S = 3.0          # a busy port: how long the program that holds it is looked up at the end
OK, FAILED, BUSY, SKIPPED, PENDING = 'ok', 'failed', 'busy', 'skipped', 'pending'
STATUS_TEXT = {OK: 'відповів', FAILED: 'ні', BUSY: 'зайнято', SKIPPED: 'пропущено', PENDING: 'перевіряю'}
WIN_IN_USE, WIN_NOT_LOCAL = 10048, 10049
_errors = _RateLimitedLog('autodetect: ')


# --- data objects ---------------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class Vehicle:
    sysid: int
    compid: int
    mav_type: int                      # None: heard, but its HEARTBEAT has not come yet
    autopilot: int

    @property
    def type_name(self):
        return enum_name('MAV_TYPE', self.mav_type).replace('MAV_TYPE_', '') if self.mav_type is not None else '?'


@dataclasses.dataclass
class ProbeResult:
    """A network endpoint (UDP additionally has a local port) or serial device and baud."""
    method: str
    host: str
    port: int
    status: str = PENDING
    why: str = ''                      # Ukrainian: what answered / why not
    vehicles: tuple = ()               # Vehicle
    gcs: tuple = ()                    # (sysid, compid) of other GCS seen on it
    source: tuple = None               # (ip, port) the robot's packets come from (network)
    other_source: bool = False         # another address than the typed host, proven to be the same device
    rtt_s: float = None
    elapsed_s: float = None
    frames: int = 0                    # valid MAVLink frames
    description: str = ''              # serial: the port's description and VID:PID
    sent_bytes: int = 0                # serial: bytes written to the device (0 until a valid frame was seen)

    local_port: int = 14550
    bind_host: str = '0.0.0.0'

    @property
    def ok(self):
        return self.status == OK

    def label(self):
        if self.method == 'udp':
            return 'udp {}'.format(self.local_port) + (' {} {}'.format(self.host, self.port) if self.host else '')
        if self.method == 'serial':
            return 'serial {}{}'.format(self.host, ' {}'.format(self.port) if self.port else '')
        return '{} {} {}'.format(self.method, self.host or '—', self.port)

    def settings(self, sysid=0, **overrides):
        if self.method in ('udp', 'tcp_listen'):
            overrides.update(local_port=self.local_port, bind_host=self.bind_host)
        overrides['target_sysid'] = sysid or overrides.get('target_sysid', 0)
        return settings_for(self.method, self.host, self.port, **overrides)


@dataclasses.dataclass
class Detection:
    typed: str                         # what the user typed («HOST PORT», «serial»)
    probes: list
    chosen: ProbeResult = None
    vehicles: tuple = ()               # distinct vehicles of the working variants
    sysid: int = 0                     # the vehicle picked (0 = none / several: needs_sysid)
    needs_sysid: bool = False
    notes: list = dataclasses.field(default_factory=list)
    elapsed_s: float = 0.0
    reasons: tuple = ()                # robot.reasons.Reason: why nothing was found
    refusal: str = None                # 'several_same': robots nobody can tell apart

    @property
    def found(self):
        return self.chosen is not None and not self.needs_sysid

    def settings(self, **overrides):
        if not self.found:
            raise ValueError(self.failure_text())
        return self.chosen.settings(self.sysid, **overrides)

    def failure_text(self):
        if self.refusal == 'several_same':
            return HINTS['several_same'].rstrip('.')
        if self.chosen is not None and self.needs_sysid:
            return 'відповідає кілька роботів ({}): вкажіть --sysid N'.format(
                ', '.join('sysid {} ({})'.format(v.sysid, v.type_name) for v in self.vehicles))
        return 'робота не знайдено ({}): що перевірено — у таблиці вище'.format(self.typed)

    def rows(self):
        """Shared probe values for the console and the Link page. The caller masks them."""
        rows = []
        for p in self.probes:
            robots = ', '.join('sysid {} {}'.format(v.sysid, v.type_name) for v in p.vehicles) or '—'
            label = p.label()
            if p.description:
                label += ' [{}]'.format(p.description)
            rows.append((label, STATUS_TEXT.get(p.status, p.status), robots,
                         '{:.0f} мс'.format(p.rtt_s * 1000) if p.rtt_s is not None else '—',
                         '{:.1f} с'.format(p.elapsed_s) if p.elapsed_s is not None else '—', p.why or ''))
        return rows

    def table(self):
        """Ukrainian lines: one per variant, then the pick and the notes (the caller masks them)."""
        rows = [('варіант', 'відповідь', 'робот', 'RTT', 'час', 'чому / що')] + self.rows()
        widths = [max(len(r[i]) for r in rows) for i in range(5)]
        lines = ['  '.join(r[i].ljust(widths[i]) for i in range(5)) + '  ' + r[5] for r in rows]
        if self.found:
            lines.append('Вибрано: {}, sysid {} ({}); визначення {:.1f} с'.format(
                self.chosen.label(),
                self.sysid, self._type_of(self.sysid), self.elapsed_s))
        else:
            lines.append('Не вибрано: ' + self.failure_text())
            lines.extend('• {}.'.format(reason.text) for reason in self.reasons)
        lines.extend(self.notes)
        return lines

    def _type_of(self, sysid):
        return next((v.type_name for v in self.vehicles if v.sysid == sysid), '?')

# --- parsing what was typed -----------------------------------------------------------------------
def detection_words(words):
    """('network', host, port) / ('serial', device or None) when the words ask for detection, else None (an explicit
    form, used as given): HOST PORT, auto HOST PORT, serial, auto serial, serial COM5. ValueError for 'auto' alone."""
    words = [w for w in (words or ()) if w]
    auto = bool(words) and words[0] == 'auto'
    if not words:
        return ('network', '', 14550)
    if auto:
        words = words[1:]
    if len(words) == 1 and words[0].isdigit():
        words = ['', words[0]]
    if len(words) == 1 and words[0].count(':') == 1:
        host, port = words[0].split(':')
        if host and host not in ('udp', 'tcp', 'udpin', 'udpout', 'serial') and port.isdigit():
            words = [host, port]
    if words == ['serial']:
        return ('serial', None)
    if len(words) == 2 and words[0] == 'serial':
        return ('serial', words[1])
    if len(words) == 2 and words[0] not in TRANSPORTS and ':' not in words[0] and words[1].isdigit():
        port = int(words[1])
        if not 1 <= port <= 65535:
            raise ValueError('порт має бути 1..65535, а не {}'.format(port))
        return ('network', words[0], port)
    if auto:
        raise ValueError('auto: потрібно auto АДРЕСА ПОРТ або auto serial')
    return None


# --- frames ---------------------------------------------------------------------------------------
class _Frames:
    """Valid MAVLink frames of one serial probe: vehicles, other GCS, the TIMESYNC answer."""

    def __init__(self, ours=(LinkSettings.gcs_sysid, LinkSettings.gcs_compid)):
        self.parser = mavlink.MAVLink(None)
        self.parser.robust_parsing = True
        self.ours = ours
        self.frames = 0
        self.vehicles = {}
        self.gcs = set()
        self.rtt_ts1 = None
        self.rtt_s = None

    def feed(self, data, now):
        try:
            msgs = self.parser.parse_buffer(bytes(data)) or []
        except mavlink.MAVError as exc:        # not MAVLink at all: counted as nothing
            _errors('parse', 'parse error: %s', exc)
            return
        for msg in msgs:
            # BAD_DATA: a wrong CRC; UNKNOWN_<id>: a message id the dialect does not know, whose CRC cannot be checked
            # (random bytes on a serial port at a wrong baud parse as such): neither is valid MAVLink
            if msg.get_type() == 'BAD_DATA' or msg.get_type().startswith('UNKNOWN'):
                continue
            pair = (msg.get_srcSystem(), msg.get_srcComponent())
            if pair == self.ours:
                continue
            self.frames += 1
            if msg.get_type() == 'HEARTBEAT':
                if is_vehicle_heartbeat(msg):
                    self.vehicles[pair] = Vehicle(pair[0], pair[1], msg.type, msg.autopilot)
                elif msg.type == mavlink.MAV_TYPE_GCS:
                    self.gcs.add(pair)
            elif msg.get_type() == 'TIMESYNC' and msg.tc1 != 0 and self.rtt_ts1 is not None \
                    and msg.ts1 == self.rtt_ts1[0] and self.rtt_s is None:
                self.rtt_s = now - self.rtt_ts1[1]

    def timesync(self, now):
        """A TIMESYNC request to send (after a valid frame only)."""
        ts1 = int(now * 1e9) or 1
        self.rtt_ts1 = (ts1, now)
        return _pack(mavlink.MAVLink_timesync_message(0, ts1))

    def put(self, probe):
        probe.frames = self.frames
        probe.vehicles = tuple(sorted(self.vehicles.values(), key=lambda v: (v.sysid, v.compid)))
        probe.gcs = tuple(sorted(self.gcs))
        probe.rtt_s = self.rtt_s


_TX = mavlink.MAVLink(None, srcSystem=LinkSettings.gcs_sysid, srcComponent=LinkSettings.gcs_compid)
_TX_LOCK = threading.Lock()


def _pack(msg):
    with _TX_LOCK:
        data = msg.pack(_TX)
        _TX.seq = (_TX.seq + 1) % 256
    return data


def gcs_heartbeat():
    return _pack(mavlink.MAVLink_heartbeat_message(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0,
                                                   mavlink.MAV_STATE_ACTIVE, 3))


# --- bind errors (also robot.link, S9.6) ----------------------------------------------------------
def _code(exc):
    return getattr(exc, 'winerror', None) or getattr(exc, 'errno', None)


def port_in_use(exc):
    return _code(exc) in (WIN_IN_USE, errno.EADDRINUSE)


def not_local_address(exc):
    return _code(exc) in (WIN_NOT_LOCAL, errno.EADDRNOTAVAIL)


def port_holder(port, proto='udp'):
    """The program holding a local port: 'QGroundControl.exe (PID 1234)', else None (psutil if installed, else
    netstat + tasklist on Windows; never raises)."""
    try:
        import psutil
    except ImportError:
        psutil = None
    try:
        if psutil is not None:
            for conn in psutil.net_connections(kind=proto):
                if conn.laddr and conn.laddr.port == port and conn.pid:
                    return '{} (PID {})'.format(psutil.Process(conn.pid).name(), conn.pid)
            return None
        if sys.platform != 'win32':
            return None
        out = subprocess.run(['netstat', '-ano', '-p', proto.upper()], capture_output=True, text=True, timeout=3,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
        pid = None
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[0].upper() == proto.upper() and parts[1].rpartition(':')[2] == str(port):
                pid = parts[-1]
                break
        if not pid or not pid.isdigit():
            return None
        out = subprocess.run(['tasklist', '/FI', 'PID eq {}'.format(pid), '/FO', 'CSV', '/NH'], capture_output=True,
                             text=True, timeout=3, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
        m = re.match(r'"([^"]+)"', out.strip())
        return '{} (PID {})'.format(m.group(1), pid) if m else 'PID {}'.format(pid)
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
        _errors('holder', 'who holds port %s not found: %s', port, exc)
        return None


def busy_text(port, proto='udp', ask=True):
    holder = port_holder(port, proto) if ask else None
    return 'порт {} зайнятий {}'.format(
        port, 'програмою ' + holder if holder else 'іншою програмою, наприклад QGroundControl або Mission Planner')


def not_local_text(host, port):
    return ('адреса {} не належить цьому комп’ютеру: UDP використовує ЛОКАЛЬНУ адресу (0.0.0.0 — усі адреси цього '
            'комп’ютера), а не адресу робота чи сервера; використайте udp {} або просто «АДРЕСА ПОРТ» '
            '(програма визначить сама)'.format(host, port))


def bind_text(exc, host, port, proto='udp'):
    """S17: a local port that does not open, in words."""
    if port_in_use(exc) or isinstance(exc, PermissionError):
        return busy_text(port, proto)
    if not_local_address(exc):
        return not_local_text(host, port)
    return 'порт {} не відкрито: {}'.format(port, exc.strerror or exc)


# --- network probes -------------------------------------------------------------------------------
class _Run:
    """Shared state of one detection: the deadline, the stop, progress."""

    def __init__(self, timeout_s, on_progress, stop=None):
        self.t0 = time.perf_counter()
        self.deadline = self.t0 + timeout_s
        self.stop = stop or threading.Event()
        self.on_progress = on_progress
        self.lock = threading.Lock()

    def left(self):
        return self.deadline - time.perf_counter()

    def done(self, probe, status, why):
        with self.lock:
            probe.status, probe.why = status, why
            probe.elapsed_s = time.perf_counter() - self.t0
        self.progress(probe)

    def progress(self, probe):
        if self.on_progress is not None:
            try:
                self.on_progress(probe)
            except Exception as exc:          # a UI callback must not stop a probe
                _errors('progress', 'progress callback failed: %s', exc)


def _found_text(vehicles, gcs, frames, what):
    if vehicles:
        return what
    if gcs:
        return 'чути лише іншу наземну станцію ({}), робота немає'.format(
            ', '.join('{}/{}'.format(*g) for g in sorted(gcs)))
    if frames:
        return 'MAVLink є ({} кадрів), але без HEARTBEAT робота'.format(frames)
    return None


def _why_not(path, code, fmt, port):
    """One path of the search that found no robot, in words."""
    if code == 'tcp_refused':
        return 'порт {} закритий: на ньому ніхто не слухає TCP'.format(port)
    if code == 'tcp_timeout':
        return 'TCP: немає відповіді на з’єднання'
    if code == 'tcp_reset':
        return 'TCP розірвано: {}'.format(fmt.get('error'))
    if code == 'resolve_failed':
        return 'адресу не знайдено (DNS / MagicDNS)'
    if code is not None:
        return str(fmt.get('text') or fmt.get('error') or code)
    text = _found_text((), path.stations, path.frames, None) if path is not None else None
    if text is not None:
        return text
    if path is not None and path.received:
        return 'відповідає, але не MAVLink'
    if path is not None and path.kind == 'udp_client':
        return ('порт {} закритий: на ньому ніхто не слухає UDP'.format(port) if path.silent_for_sure
                else 'немає відповіді UDP')
    if path is not None and path.kind == 'tcp_client' and path.probe is None:
        return 'TCP: ще немає відповіді на з’єднання'
    return {'tcp_client': 'з’єднано, але MAVLink не надходить', 'tcp_listen': 'робот не під’єднався до цього порту',
            'udp_listen': 'робот нічого не надсилає на цей порт'}.get(getattr(path, 'kind', None), 'не встигло')


def _put_verdict(probe, path, verdict):
    """The robot a path of the search found. Returns the words for the table."""
    probe.vehicles = tuple(Vehicle(*key, getattr(msg, 'type', None), getattr(msg, 'autopilot', None))
                           for key, msg in verdict.vehicles)
    probe.source, probe.other_source = verdict.source, verdict.proven
    probe.rtt_s = path.check.rtt() if path.check is not None else None
    if verdict.kind == 'several_same':
        return HINTS['several_same'].rstrip('.')
    if probe.method == 'tcp_client':
        return 'з’єднано, робот відповідає'
    if probe.method == 'tcp_listen':
        return 'робот сам під’єднався до цього порту'
    if verdict.proven:
        return 'робот відповідає з іншої адреси, перевірено: це він'
    return 'робот відповідає на наш HEARTBEAT' if path.check.asked_at is not None else \
        'робот сам надсилає дані на цей порт'


def tunnel_notes(host, watch_factory=None):
    """S9.6: the tunnel the robot was found through (robot.tunnel, S7: Tailscale / WireGuard; read only) and, for a
    tunnel, the path MTU warning of S7 (tools/path_mtu_check). [] for this PC / no CLI / nothing found."""
    if not host:
        return []
    try:
        if watch_factory is None:
            from robot.tunnel import TunnelWatch
            watch = TunnelWatch(host, timeout_s=2.0)
        else:
            watch = watch_factory(host)
        if not watch.available:
            return []
        path = watch.check()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _errors('tunnel', 'tunnel check failed: %s', exc)
        return []
    if path is None or path.kind == 'none':
        return ['Тунель: не визначено (LAN, публічна адреса або VPN, який програма не читає)']
    return ['Тунель: {}'.format(path.short() or path.journal_text()),
            'Через тунель ({}) великі пакети (відео, параметри) можуть не проходити, якщо MTU шляху замале: перевірте '
            'pixi run path_mtu_check {} (S7)'.format(path.kind, host)]


def detect_network(host, port, settings=None, on_progress=None, tunnel_watch=None, local_port=None,
                   bind_host='0.0.0.0', stop=None):
    """HOST PORT: every path to the robot behind this address at once. No host: who is heard on this port."""
    link = LinkSettings('auto' if host else 'udp_listen', host or '', port, local_port=local_port, bind_host=bind_host)
    if not 1 <= port <= 65535 or not 0 <= link.local_port <= 65535:
        raise ValueError('Порт має бути від 1 до 65535')
    return check_connection(link, settings, on_progress, tunnel_watch, stop,
                            '{} {}'.format(host, port) if host else str(port))


def check_connection(link, settings=None, on_progress=None, tunnel_watch=None, stop=None, typed=None):
    """Is the robot of these LinkSettings there, and how is it reached? The rules of the link itself (robot.search), but
    no control, no ARM and no parameters are ever sent. stop: an Event that ends it at once."""
    s = (settings or AutodetectSettings()).validate()
    link.validate()
    privacy.register(link.host, link.port)
    if link.local_port:
        privacy.register(link.bind_host, link.local_port)
    typed = typed or '{} {}'.format(link.host, link.port).strip()
    run = _Run(s.timeout_s, on_progress, stop)
    if not link.host:
        return _who_is_heard(link, run, typed)
    probes = {method: ProbeResult('udp' if method.startswith('udp') else method, link.host,
                                  link.for_method(method).port, local_port=link.local_port, bind_host=link.bind_host)
              for method in link.search_methods}
    for probe in probes.values():
        run.progress(probe)
    search = RobotSearch(link, link.search_methods, keep=True)
    first = None
    try:
        while ((run.left() > 0 or first is None and search.checking(time.perf_counter()))        # heard: wait until it is sure
               and not run.stop.is_set()):
            search.step(0.05)
            now = time.perf_counter()
            for method, verdict in list(search.verdicts.items()):
                probe = probes[method]
                if probe.status == PENDING and verdict is not None:
                    first = first or now
                    text = _put_verdict(probe, search.paths[method][0], verdict)
                    run.done(probe, FAILED if verdict.kind == 'several_same' else OK, text)
            if search.refusal is not None or first is not None and _settled(search, probes, now - first, s.settle_s):
                break
        failed = first is None and search.refusal is None and not run.stop.is_set()
        ended = time.perf_counter()
        search.evidence(ended, ended=failed)          # who holds the port and the firewall's rules are looked up aside
        while not run.stop.is_set() and (search.naming and time.perf_counter() < ended + HOLDER_WAIT_S
                                         or search.looking and time.perf_counter() < ended + firewall.TIMEOUT_S):
            time.sleep(0.02)
        evidence = search.evidence(time.perf_counter())
        for method, probe in probes.items():
            path = search.paths[method][0]
            probe.frames, probe.gcs = path.frames, tuple(sorted(path.stations))
            if probe.status == PENDING:
                code, fmt = evidence.failures.get(method) or evidence.failures.get('name') or (None, {})
                run.done(probe, BUSY if code == 'listen_busy' else FAILED, _why_not(path, code, fmt, probe.port))
    finally:
        search.close()
    behind = {v.sysid for p in probes.values() if p.ok for v in p.vehicles}
    wanted = link.target_sysid or link.expected_sysid           # which one, if several answer behind the address
    det = _decide(typed, list(probes.values()), run, [], wanted if wanted in behind else 0)
    if search.refusal is not None and search.refusal.kind == 'several_same':
        det.refusal, det.chosen = 'several_same', None
    elif det.chosen is None:
        det.reasons = tuple(reasons.reasons(evidence))
    elif evidence.others:
        det.notes.append('На цьому порту чути ще роботів: {} (інші адреси; їм нічого не надсилалось)'.format(evidence.others))
    if det.chosen is not None:
        det.notes.extend(tunnel_notes(det.chosen.source[0] if det.chosen.source else link.host, tunnel_watch))
    return det


def _settled(search, probes, since_first, settle_s):
    """Enough seen after the first path that found the robot? TCP alone waits for UDP, which is preferred."""
    pending = {m for m, p in probes.items() if p.status == PENDING and m not in search.failures}
    udp = search.paths.get('udp_client')
    if udp is not None and 'udp_client' in pending and not udp[0].silent_for_sure:
        return since_first >= max(settle_s, PREFER_UDP_S)
    return not pending or since_first >= settle_s


def _who_is_heard(link, run, typed):
    """No address: the robots heard on our port are named, nobody is picked and nothing is sent."""
    method = link.method
    probe = ProbeResult('udp' if method == 'udp_listen' else method, '', link.port, local_port=link.local_port,
                        bind_host=link.bind_host)
    run.progress(probe)
    everybody = heard_robots.HeardRobots()
    search = RobotSearch(link, [method], heard=everybody)
    failure = None
    try:
        end = min(run.deadline, run.t0 + heard_robots.LISTEN_S)
        while time.perf_counter() < end and not run.stop.is_set() and failure is None:
            search.step(0.05)
            failure = search.failures.get(method)
        rows = everybody.rows(time.perf_counter())
    finally:
        search.close()
    probe.vehicles = tuple(Vehicle(r.sysid, r.compid, r.mav_type, r.autopilot)
                           for r in sorted(rows, key=lambda r: r.sysid))
    probe.frames, probe.gcs = everybody.frames, tuple(sorted({key[1:] for key in everybody.stations}))
    if failure is not None:
        busy = failure[0] == 'listen_busy'
        run.done(probe, BUSY if busy else FAILED,
                 busy_text(link.local_port, 'udp' if method == 'udp_listen' else 'tcp') if busy
                 else _why_not(None, failure[0], failure[1], link.port))
    else:
        run.done(probe, FAILED, 'чути роботів: {}'.format('; '.join('{} — {}'.format(r.ip, r.robot) for r in rows))
                 if rows else 'нікого не чути')
    det = _decide(typed, [probe], run, [])
    det.vehicles = probe.vehicles
    det.notes.append('Не вказано IP робота: програма сама нікого не вибирає. Впишіть IP свого робота')
    return det


def _decide(typed, probes, run, notes, sysid=0):
    det = Detection(typed, probes, notes=list(notes), elapsed_s=time.perf_counter() - run.t0)
    working = [p for p in probes if p.ok]
    vehicles = {}
    for p in working:
        for v in p.vehicles:
            vehicles.setdefault(v.sysid, v)
    det.vehicles = tuple(vehicles[k] for k in sorted(vehicles))
    gcs = sorted({g for p in probes for g in p.gcs})
    if gcs:
        det.notes.append('Інша наземна станція на лінії: {} (не робот; не вибирається)'.format(
            ', '.join('sysid {} comp {}'.format(*g) for g in gcs)))
    for p in probes:
        if p.status == BUSY:
            det.notes.append('Увага: {} — цей варіант не перевірено'.format(p.why))
    if sysid:
        working = [p for p in working if any(v.sysid == sysid for v in p.vehicles)]
        if not working and vehicles:
            det.notes.append('sysid {} не відповідає; відповідають: {}'.format(sysid, ', '.join(map(str, vehicles))))
    if not working:
        return det
    det.chosen = next((p for p in working if p.method == 'udp'), working[0])
    if sysid:
        det.sysid = sysid
    elif len(vehicles) == 1:
        det.sysid = next(iter(vehicles))
    else:
        det.needs_sysid = True
    return det


# --- serial ---------------------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class PortInfo:
    device: str
    description: str = ''
    vid: int = None
    pid: int = None

    def text(self):
        ids = ' {:04X}:{:04X}'.format(self.vid, self.pid) if self.vid is not None and self.pid is not None else ''
        return (self.description or '').strip() + ids


def list_serial_ports():
    """The serial ports of this computer (pyserial list_ports); [] without pyserial."""
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        _errors('pyserial', 'pyserial missing: %s', exc)
        return []
    return [PortInfo(p.device, p.description or '', p.vid, p.pid) for p in list_ports.comports()]


def _probe_serial(run, probe, info, bauds, listen_s):
    """Baud by baud, listening only; the first valid frame stops it (then a TIMESYNC for the RTT is allowed)."""
    import serial
    from robot import link as link_mod
    tried = []
    for baud in bauds:
        if run.stop.is_set() or run.left() <= 0:
            break
        probe.port = baud
        run.progress(probe)
        try:
            port = link_mod.open_serial_port(info.device, baud)
        except (serial.SerialException, OSError, ValueError) as exc:
            text = str(exc)
            if 'denied' in text.lower() or 'PermissionError' in text or 'busy' in text.lower():
                run.done(probe, BUSY, 'порт зайнятий іншою програмою (Mission Planner, QGroundControl?)')
            else:
                run.done(probe, FAILED, 'не відкривається: {}'.format(text))
            return
        frames = _Frames()
        try:
            end = min(time.perf_counter() + listen_s, run.deadline)
            while time.perf_counter() < end and not run.stop.is_set() and not frames.frames:
                data = port.read(256)
                if data:
                    frames.feed(data, time.perf_counter())
            if frames.frames:                     # MAVLink seen: now (only now) a TIMESYNC may go to it
                end = time.perf_counter() + 1.5
                while time.perf_counter() < end and not frames.vehicles and not run.stop.is_set():
                    data = port.read(256)
                    if data:
                        frames.feed(data, time.perf_counter())
                if frames.vehicles:
                    request = frames.timesync(time.perf_counter())
                    port.write(request)
                    probe.sent_bytes += len(request)
                    end = time.perf_counter() + RTT_WAIT_S
                    while time.perf_counter() < end and frames.rtt_s is None:
                        data = port.read(256)
                        if data:
                            frames.feed(data, time.perf_counter())
                frames.put(probe)
                text = _found_text(frames.vehicles, frames.gcs, frames.frames, 'MAVLink на {} бод, робот відповідає'.format(baud))
                run.done(probe, OK if frames.vehicles else FAILED, text)
                return
            tried.append(str(baud))
        except (serial.SerialException, OSError) as exc:
            run.done(probe, FAILED, 'порт зник: {}'.format(exc))
            return
        finally:
            try:
                port.close()
            except (OSError, AttributeError) as exc:
                _errors('close', 'serial close: %s', exc)
    probe.port = 0
    run.done(probe, FAILED, 'MAVLink не чути на {} бод (нічого не надсилалось)'.format(', '.join(tried) or '—'))


def detect_serial(device=None, settings=None, on_progress=None, ports=None, stop=None):
    """Scan serial ports (or one device: its baud only), listening only until MAVLink is seen."""
    s = (settings or AutodetectSettings()).validate()
    infos = ports if ports is not None else list_serial_ports()
    notes = []
    if device is not None:
        infos = [i for i in infos if i.device.lower() == device.lower()] or [PortInfo(device)]
    if not infos:
        notes.append('Послідовних портів (COM) не знайдено: під’єднайте кабель USB / радіомодем, встановіть драйвер '
                     '(CP210x, CH340, FTDI) і повторіть')
    bauds = SERIAL_BAUDS
    run = _Run(len(bauds) * s.serial_listen_s + 3 * RTT_WAIT_S, on_progress, stop)
    probes, jobs = [], []
    for info in infos:
        probe = ProbeResult('serial', info.device, 0, description=info.text())
        probes.append(probe)
        jobs.append((lambda r, p, i: _probe_serial(r, p, i, bauds, s.serial_listen_s), probe, info))
    for probe in probes:
        run.progress(probe)
    threads = [threading.Thread(target=fn, args=(run, probe, info), name='autodetect-serial', daemon=True)
               for fn, probe, info in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0.0, run.left()) + 2.0)
    run.stop.set()
    for probe in probes:
        if probe.status == PENDING:
            run.done(probe, FAILED, 'не встигло')
    return _decide('serial' + (' ' + device if device else ''), probes, run, notes)


def detect(words, sysid=0, settings=None, on_progress=None, serial_ports=None, local_port=None,
           bind_host='0.0.0.0', stop=None):
    """Detection for words that ask for it (detection_words); ValueError for words that do not. local_port: an old profile
    with a port of its own; else one number for the robot's port and ours."""
    kind = detection_words(words)
    if kind is None:
        raise ValueError('явний спосіб підключення: визначення не потрібне')
    if kind[0] == 'serial':
        det = detect_serial(kind[1], settings, on_progress, ports=serial_ports, stop=stop)
    else:
        det = detect_network(kind[1], kind[2], settings, on_progress, local_port=local_port, bind_host=bind_host,
                             stop=stop)
    return choose(det, sysid) if sysid else det


def choose(detection, sysid):
    """The same probes decided again for one sysid (several robots answered: the user picked one); no new probing."""
    run = _Run(2, None)
    run.t0 -= detection.elapsed_s
    notes = [n for n in detection.notes if not n.startswith(('Інша наземна', 'Увага:', 'sysid '))]
    return _decide(detection.typed, detection.probes, run, notes, sysid)


# --- after the detection: a saved, detected connection that stops working -----------------------------
def watch_profile(args, link, say):
    """S9.2: a ConnectWatch for a tool run on a detected profile (args.profile, args.detected, args.redetect_hint_s),
    else None."""
    seconds = getattr(args, 'redetect_hint_s', AutodetectSettings.redetect_hint_s)
    if not getattr(args, 'detected', False) or not getattr(args, 'profile', None) or not seconds:
        return None
    return ConnectWatch(link, args.profile, seconds, say)


class ConnectWatch:
    """A profile whose connection was detected: if the link never reaches CONNECTED within `seconds`, say once that the
    network may have changed and how to detect again. Never switches the transport (no fallback while driving)."""

    def __init__(self, link, name, seconds, say):
        self.link, self.name, self.seconds, self.say = link, name, seconds, say
        self._connected = threading.Event()
        self._closed = threading.Event()
        self.told = False
        self._unsubscribe = link.subscribe('state', self._on_state)
        self._timer = threading.Timer(seconds, self._check) if seconds else None
        if self._timer is not None:
            self._timer.daemon = True
            self._timer.start()

    def _on_state(self, old, new, status):
        if getattr(new, 'value', new) in ('CONNECTED', 'DEGRADED'):
            self._connected.set()

    def _check(self):
        if self._connected.is_set() or self._closed.is_set():     # closed: the tool is done (review S9.2)
            return
        state = getattr(self.link.status(), 'state', None)
        if getattr(state, 'value', state) in ('CONNECTED', 'DEGRADED'):
            return
        self.told = True
        self.say('Не вдається підключитися {:.0f} с; можливо, змінилась мережа: pixi run robot_profile detect {}'.format(
            self.seconds, self.name))

    def close(self):
        """The tool is done: no hint after this, the link's state callback removed. Safe twice."""
        if self._closed.is_set():
            return
        self._closed.set()
        if self._timer is not None:
            self._timer.cancel()
        self._unsubscribe()
