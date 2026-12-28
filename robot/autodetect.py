"""S9.2: find how to reach a robot from what the user typed (Qt-free; the UI shows the same data objects, S9.7).

    det = detect(['100.64.0.10', '14550'])          # HOST PORT / auto HOST PORT: network probes in parallel
    det = detect(['serial'])                         # every serial port, baud by baud, listening only
    det = detect(['serial', 'COM5'])                 # the baud of one port
    det.chosen.settings()                            # LinkSettings of the variant picked by the rule
    det.table()                                      # Ukrainian lines (privacy.mask them before printing)

Network: listen on the profile port and additional local ports before sending a heartbeat to the remote.
TCP may connect in parallel. Only the primary UDP socket ever contacts the remote.
A port that cannot be opened is reported with who holds it (psutil, else netstat on Windows), never skipped silently.

Serial: each port (pyserial list_ports, with description and VID:PID) on its own thread, baud by baud (57600, 115200,
921600, then 230400, 460800, 500000), LISTENING ONLY for `serial_listen_s`: nothing is sent to a device until a valid
MAVLink frame was seen on it (an unknown USB-serial device must not receive bytes). The first hit per port stops it.

«Valid MAVLink» = a frame with a correct CRC (pymavlink drops the others as BAD_DATA). A vehicle = a HEARTBEAT of an
autopilot whose type is not a GCS (robot.link.is_vehicle_heartbeat) and not our own ids. Other GCS seen are reported
(S6.9.3), never picked. UDP wins if both network transports answer. Several vehicles: listed, the caller
asks which (or --sysid). Active probes use TIMESYNC to measure RTT.

Data objects for the UI: ProbeResult (one per variant, `on_progress(probe)` after every change), Detection (all of
them, the pick, notes). Detection never changes a connection by itself: the caller saves it (robot_profile add, after
the user's command) and never switches a transport during a session.
"""
import dataclasses
import errno
import select
import logging
import re
import socket
import subprocess
import sys
import threading
import time

from robot import privacy
from robot.link import _RateLimitedLog, enum_name, is_vehicle_heartbeat
from robot.mavlink_v2 import UdpParsers, disable_udp_connreset, mavlink
from robot.settings import TRANSPORTS, AutodetectSettings, LinkSettings, settings_for

log = logging.getLogger(__name__)

SERIAL_BAUDS = (57600, 115200, 921600, 230400, 460800, 500000)
UDP_HB_EVERY_S = 0.5
RTT_WAIT_S = 1.0
VEHICLES_WAIT_S = 1.2        # after the first robot: one HEARTBEAT period more, so a second robot on the line is listed
ANY_SOURCE = 'будь-яке джерело'
OK, FAILED, BUSY, SKIPPED, PENDING = 'ok', 'failed', 'busy', 'skipped', 'pending'
STATUS_TEXT = {OK: 'відповів', FAILED: 'ні', BUSY: 'зайнято', SKIPPED: 'пропущено', PENDING: 'перевіряю'}
WIN_IN_USE, WIN_NOT_LOCAL = 10048, 10049
_errors = _RateLimitedLog('autodetect: ')


# --- data objects ---------------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class Vehicle:
    sysid: int
    compid: int
    mav_type: int
    autopilot: int

    @property
    def type_name(self):
        return enum_name('MAV_TYPE', self.mav_type).replace('MAV_TYPE_', '')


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
    source: tuple = None               # (ip, port) the frames came from (network)
    other_source: bool = False         # frames from another address than the typed host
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
        return '{} {} {}'.format(self.method, self.host, self.port)

    def settings(self, sysid=0, **overrides):
        if self.method == 'udp':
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

    @property
    def found(self):
        return self.chosen is not None and not self.needs_sysid

    def settings(self, **overrides):
        if not self.found:
            raise ValueError(self.failure_text())
        return self.chosen.settings(self.sysid, **overrides)

    def failure_text(self):
        if self.chosen is not None and self.needs_sysid:
            return 'відповідає кілька роботів ({}): вкажіть --sysid N'.format(
                ', '.join('sysid {} ({})'.format(v.sysid, v.type_name) for v in self.vehicles))
        return 'робота не знайдено ({}): що перевірено — у таблиці вище'.format(self.typed)

    def rows(self):
        """Shared probe values for the console and the Link page. The caller masks them."""
        rows = []
        for p in self.probes:
            robots = ', '.join('sysid {} {}'.format(v.sysid, v.type_name) for v in p.vehicles) or '—'
            host = ANY_SOURCE if p.method == 'udp' and p.ok else None
            label = p.label() + (' ({})'.format(host) if host else '')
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
                self.chosen.label() + (' — ' + ANY_SOURCE if self.chosen.method == 'udp' else ''),
                self.sysid, self._type_of(self.sysid), self.elapsed_s))
        else:
            lines.append('Не вибрано: ' + self.failure_text())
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
    """Valid MAVLink frames of one probe: vehicles, other GCS, the TIMESYNC answer."""

    def __init__(self, ours=(LinkSettings.gcs_sysid, LinkSettings.gcs_compid)):
        self.parser = mavlink.MAVLink(None)
        self.parser.robust_parsing = True
        self.udp = UdpParsers()
        self.ours = ours
        self.frames = 0
        self.vehicles = {}
        self.gcs = set()
        self.rtt_ts1 = None
        self.rtt_s = None

    def feed(self, data, now, source=None):
        try:
            if source is None:
                msgs = self.parser.parse_buffer(bytes(data)) or []
            else:
                msgs = self.udp.feed(source, data, now)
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


def busy_text(port, proto='udp'):
    holder = port_holder(port, proto)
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

    def __init__(self, timeout_s, settle_s, on_progress):
        self.t0 = time.perf_counter()
        self.deadline = self.t0 + timeout_s
        self.settle_s = settle_s
        self.stop = threading.Event()
        self.on_progress = on_progress
        self.lock = threading.Lock()
        self.first_ok = None

    def left(self):
        return self.deadline - time.perf_counter()

    def done(self, probe, status, why):
        with self.lock:
            probe.status, probe.why = status, why
            probe.elapsed_s = time.perf_counter() - self.t0
            if status == OK and self.first_ok is None:
                self.first_ok = time.perf_counter()
        self.progress(probe)

    def progress(self, probe):
        if self.on_progress is not None:
            try:
                self.on_progress(probe)
            except Exception as exc:          # a UI callback must not stop a probe
                _errors('progress', 'progress callback failed: %s', exc)

    def settled(self):
        with self.lock:
            first = self.first_ok
        return first is not None and time.perf_counter() - first >= self.settle_s


def _resolve_ip(host):
    try:
        return socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except (socket.gaierror, OSError, IndexError):
        return None


def _wait_frames(run, frames, receive, send=None):
    """Receive until a vehicle is seen (then the RTT, up to RTT_WAIT_S) or the run ends. receive(timeout) -> [(data,
    source)]; send(data) for the TIMESYNC. Returns the last source."""
    source = None
    rtt_until = None
    collect_until = None             # VEHICLES_WAIT_S after the first robot: not cut by the settle (run.stop)
    while run.left() > 0 and (not run.stop.is_set() or
                              (collect_until is not None and time.perf_counter() < collect_until)):
        for data, src in receive(min(0.1, max(0.01, run.left()))):
            frames.feed(data, time.perf_counter())
            source = src or source
        if frames.vehicles and rtt_until is None:
            rtt_until = time.perf_counter() + RTT_WAIT_S
            collect_until = time.perf_counter() + VEHICLES_WAIT_S
            if send is not None:
                try:
                    send(frames.timesync(time.perf_counter()), source)
                except OSError as exc:
                    _errors('rtt', 'TIMESYNC not sent: %s', exc)
        now = time.perf_counter()
        if rtt_until is not None and now >= collect_until and (
                frames.rtt_s is not None or now > rtt_until or send is None):
            break
    return source


def _found_text(frames, what):
    if frames.vehicles:
        return what
    if frames.gcs:
        return 'чути лише іншу наземну станцію ({}), робота немає'.format(
            ', '.join('{}/{}'.format(*g) for g in sorted(frames.gcs)))
    if frames.frames:
        return 'MAVLink є ({} кадрів), але без HEARTBEAT робота'.format(frames.frames)
    return None


def _probe_tcp(run, probe, ip):
    frames = _Frames()
    try:
        sock = socket.create_connection((ip, probe.port), timeout=max(0.2, min(3.0, run.left())))
    except ConnectionRefusedError:
        run.done(probe, FAILED, 'відмовлено: TCP на цьому порту ніхто не слухає')
        return
    except socket.timeout:
        run.done(probe, FAILED, 'TCP: немає відповіді на з’єднання')
        return
    except OSError as exc:
        run.done(probe, FAILED, 'TCP: {}'.format(exc.strerror or exc))
        return
    try:
        sock.sendall(gcs_heartbeat())

        def receive(timeout):
            sock.settimeout(timeout)
            try:
                data = sock.recv(65535)
            except socket.timeout:
                return []
            if not data:
                raise ConnectionResetError('closed by peer')
            return [(data, (ip, probe.port))]
        _wait_frames(run, frames, receive, lambda data, _src: sock.sendall(data))
        frames.put(probe)
        text = _found_text(frames, 'з’єднано, робот відповідає')
        run.done(probe, OK if frames.vehicles else FAILED, text or 'з’єднано, але MAVLink не надходить')
    except OSError as exc:
        frames.put(probe)
        run.done(probe, OK if frames.vehicles else FAILED, 'TCP розірвано: {}'.format(exc.strerror or exc))
    finally:
        sock.close()


def _udp_socket(port, bind_host):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((bind_host, port))
        disable_udp_connreset(sock)
    except OSError:
        sock.close()
        raise
    return sock


def _probe_udp(run, probes, ip, bind_host):
    """One receive loop across all local ports so any incoming vehicle cancels the remote probe."""
    sockets = {}
    active = None
    primary = probes[0]
    frames = {}
    try:
        for probe in probes:
            try:
                sock = _udp_socket(probe.local_port, bind_host)
            except OSError as exc:
                if port_in_use(exc) or isinstance(exc, PermissionError):
                    run.done(probe, BUSY, busy_text(probe.local_port))
                else:
                    run.done(probe, FAILED, 'порт {} не відкрито: {}'.format(probe.local_port, exc))
                if probe is primary:
                    for extra in probes[1:]:
                        run.done(extra, SKIPPED, 'основний UDP-порт недоступний')
                    return
                continue
            sockets[sock] = probe
            frames[sock] = _Frames()
            if probe is primary and ip:
                active = sock
        next_hb = time.perf_counter() + LinkSettings.lost_after_s
        collect_until = None
        while sockets and run.left() > 0:
            now = time.perf_counter()
            if collect_until is not None and now >= collect_until:
                break
            ready, _, _ = select.select(list(sockets), [], [], min(0.05, max(0, run.left())))
            for sock in ready:
                probe, state = sockets[sock], frames[sock]
                try:
                    data, src = sock.recvfrom(65535)
                except (BlockingIOError, ConnectionResetError):
                    continue
                state.feed(data, time.perf_counter(), source=src)
                if state.vehicles and probe.source is None:
                    probe.source = src
                    probe.other_source = bool(ip and src[0] != ip)
                    if collect_until is None:
                        collect_until = time.perf_counter() + VEHICLES_WAIT_S
                    if probe.sent_bytes:
                        try:
                            sock.sendto(state.timesync(time.perf_counter()), src)
                        except OSError as exc:
                            _errors('rtt', 'UDP TIMESYNC not sent: %s', exc)
            now = time.perf_counter()
            if active and collect_until is None and now >= next_hb and run.left() > 0:
                primary.sent_bytes += active.sendto(gcs_heartbeat(), (ip, primary.port))
                next_hb = now + UDP_HB_EVERY_S
    except OSError as exc:
        _errors('udp', 'UDP detection failed: %s', exc)
    finally:
        for sock, probe in sockets.items():
            sock.close()
            state = frames[sock]
            state.put(probe)
            why = 'робот відповідає на наш HEARTBEAT' if probe.sent_bytes else 'робот сам надсилає дані на цей порт'
            if probe.other_source:
                why = ('дані приходять не з введеної адреси, а з іншої ({}) на порт {} — так буває з WireGuard / '
                       'сервером-посередником'.format(probe.source[0], probe.local_port))
            run.done(probe, OK if state.vehicles else FAILED, _found_text(state, why) or 'немає відповіді UDP')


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


def detect_network(host, port, settings=None, on_progress=None, listen_ports=None, tunnel_watch=None,
                   local_port=14550, bind_host='0.0.0.0'):
    """Listen before contacting the remote, even if TCP answers immediately."""
    s = (settings or AutodetectSettings()).validate()
    if not host:
        local_port, port = port, 0
    if not 1 <= local_port <= 65535:
        raise ValueError('Порт на цьому ПК має бути від 1 до 65535')
    run = _Run(s.timeout_s, s.settle_s, on_progress)
    ip = _resolve_ip(host) if host else None
    notes = []
    if host and ip is None:
        notes.append('адресу {} не знайдено (DNS / MagicDNS): перевірено лише прослуховування портів'.format(host))
    extra = s.listen_ports if listen_ports is None else listen_ports
    ports = dict.fromkeys([local_port, *extra])
    privacy.register(host, port)
    for listen_port in ports:
        privacy.register(bind_host, listen_port)
    udp = [ProbeResult('udp', host, port, local_port=p, bind_host=bind_host) for p in ports]
    probes = list(udp)
    tcp_thread = None
    if ip:
        tcp = ProbeResult('tcp_client', host, port)
        probes.append(tcp)
        tcp_thread = threading.Thread(target=_probe_tcp, args=(run, tcp, ip), name='autodetect-tcp', daemon=True)
    for probe in probes:
        run.progress(probe)
    if tcp_thread:
        tcp_thread.start()
    _probe_udp(run, udp, ip, bind_host)
    if tcp_thread:
        while tcp_thread.is_alive() and run.left() > 0 and not run.settled():
            tcp_thread.join(0.05)
        run.stop.set()
        tcp_thread.join()
    typed = '{} {}'.format(host, port) if host else str(local_port)
    det = _decide(typed, probes, run, notes)
    if det.chosen is not None:
        source = det.chosen.source[0] if det.chosen.source else host
        det.notes.extend(tunnel_notes(source, tunnel_watch))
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
                text = _found_text(frames, 'MAVLink на {} бод, робот відповідає'.format(baud))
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


def detect_serial(device=None, settings=None, on_progress=None, ports=None):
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
    run = _Run(len(bauds) * s.serial_listen_s + 3 * RTT_WAIT_S, 0.0, on_progress)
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


def detect(words, sysid=0, settings=None, on_progress=None, listen_ports=None, serial_ports=None,
           local_port=14550, bind_host='0.0.0.0'):
    """Detection for words that ask for it (detection_words); ValueError for words that do not."""
    kind = detection_words(words)
    if kind is None:
        raise ValueError('явний спосіб підключення: визначення не потрібне')
    if kind[0] == 'serial':
        det = detect_serial(kind[1], settings, on_progress, ports=serial_ports)
    else:
        det = detect_network(kind[1], kind[2], settings, on_progress, listen_ports,
                             local_port=local_port, bind_host=bind_host)
    return choose(det, sysid) if sysid else det


def choose(detection, sysid):
    """The same probes decided again for one sysid (several robots answered: the user picked one); no new probing."""
    run = _Run(2, 0, None)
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
