"""The network sockets of a robot link (robot.link) and of the search (robot.search): one UDP socket, TCP streams.

    _Udp(settings)                  the one UDP socket on its fixed local port
    _TcpClient(settings, stop)      a TCP stream we opened (it waits for the connection)
    _TcpSide(settings, now)         the same without waiting, tried next to a silent stream
    _TcpServer(settings)            our listening TCP port: the robot dials us, everybody else is closed at once

_TcpStream is one connected TCP socket whoever opened it: no half packets, sticks dropped and never queued, an outbox for
commands. Errors: _OpenError(code, **fmt) (codes of robot.link.HINTS), _Closed when the other side closed a stream.
"""
import errno
import logging
import select
import socket
import struct
import sys
import time

from robot.mavlink_v2 import disable_udp_connreset

log = logging.getLogger(__name__)

TICK_S = 0.05                  # one round of the select loop: a stop is noticed this fast
UDP_CANDIDATE_LIMIT = 32       # bound outstanding probes and session exclusions, fail closed when full
UDP_PROBE_INTERVAL_S = 1.0     # a board that may match gets this long to answer before it is called unknown
UDP_PROBE_REPEAT_S = 0.4       # S12 B2: the board request to a new UDP source repeats this often (was 1 s)
TCP_OUTBOX_MAX = 4096        # bytes of non-droppable messages kept while the TCP socket is full (S6.2)
TCP_SNDBUF = 4096            # S6.9.2: the kernel's send buffer for our TCP socket (Windows' default grows to 64 KB+:
                             # 15 s of commands); full -> MANUAL_CONTROL / RC override dropped, the newest goes next
# struct linger {l_onoff, l_linger}: u_short pair on Windows, int pair elsewhere; (1, 0) = close with RST
LINGER_RESET = struct.pack('HH', 1, 0) if sys.platform == 'win32' else struct.pack('ii', 1, 0)


class _OpenError(Exception):
    def __init__(self, code, **fmt):
        super().__init__(code)
        self.code, self.fmt = code, fmt


class _Closed(Exception):
    """The TCP peer closed the connection."""


def _resolve(host, port, socktype):
    try:
        info = socket.getaddrinfo(host, port, socket.AF_INET, socktype)
    except socket.gaierror as exc:
        raise _OpenError('resolve_failed', error=exc) from None
    return info[0][4]


DSCP_EF_TOS = 46 << 2              # S7 C5: DSCP EF in the IP TOS byte


def mark_dscp(sock, settings):
    """S7 C5: DSCP EF on the MAVLink socket when asked. Helps only on routers that honour DSCP; Windows may need a
    QoS policy to let it through (the option is accepted but not applied): logged, never fatal."""
    if not getattr(settings, 'dscp_ef', False):
        return
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, DSCP_EF_TOS)
    except OSError as exc:
        log.warning('MAVLink link: DSCP EF not set: %s', exc)


def tune_tcp(sock, settings):
    """The options of every TCP stream that carries MAVLink: a small send buffer, DSCP if asked."""
    mark_dscp(sock, settings)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, TCP_SNDBUF)
    except OSError as exc:                        # not fatal: the hold (tcp_hold_silence_s) still bounds the backlog
        log.warning('MAVLink link: SO_SNDBUF %d not set: %s', TCP_SNDBUF, exc)


def connect_code(err):
    refused = {errno.ECONNREFUSED, getattr(errno, 'WSAECONNREFUSED', -1)}
    timed_out = {errno.ETIMEDOUT, getattr(errno, 'WSAETIMEDOUT', -1)}
    return 'tcp_refused' if err in refused else 'tcp_timeout' if err in timed_out else 'socket_error'


def bind_error(exc, host, port, proto='udp', holder=True):
    """The _OpenError of a local port that does not open, in plain words. holder=False: without the name of the program
    that holds it (netstat takes up to seconds; the search asks aside)."""
    from robot import autodetect                  # S9.6 (lazy: no cycle)
    if autodetect.not_local_address(exc):
        return _OpenError('listen_not_local', text=autodetect.not_local_text(host, port), proto=proto.upper())
    if autodetect.port_in_use(exc) or isinstance(exc, PermissionError):
        return _OpenError('listen_busy', text=autodetect.busy_text(port, proto, holder), proto=proto.upper(), port=port)
    return _OpenError('socket_error', error=exc)


class _Udp:
    """The one UDP socket, on a fixed local port. peer: where the robot's packets come from; destination: where ours
    go (S17: the typed address when the robot answers from another one, else the peer)."""

    def __init__(self, settings, holder=True):
        self.remote = self.peer = self.destination = None
        self.last_vehicle = None
        self.uid = None
        self.probes = {}
        self.rejected = set()
        self.arm_unconfirmed = False
        self.lost_after_s = settings.lost_after_s
        self.last_from = None
        self.rx_packets = 0
        self.unreachable = False                  # ICMP «port unreachable» came for something we sent
        bind = (settings.bind_host, settings.local_port)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        mark_dscp(sock, settings)
        try:
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(bind)
            self.opened = time.perf_counter()
            sock.setblocking(False)
            disable_udp_connreset(sock)
        except OSError as exc:
            sock.close()
            raise bind_error(exc, *bind, holder=holder) from None
        self.sock = sock
        self.address = None                       # (ip, port) of the robot; None: nobody is named
        try:
            if settings.host:
                self.address = _resolve(settings.host, settings.port or settings.local_port, socket.SOCK_DGRAM)
        except _OpenError:
            sock.close()
            raise
        if settings.method == 'udp_client':       # UDP listen never writes to the address by itself
            self.remote = self.address

    def receive(self):
        chunks = []
        while True:
            try:
                data, addr = self.sock.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return chunks
            except ConnectionResetError:          # Windows: ICMP port unreachable of an earlier send
                self.unreachable = True
                continue
            self.rx_packets += 1
            chunks.append((data, addr))

    def choose(self, source, destination, now):
        self.peer, self.destination, self.last_vehicle = source, destination, now
        self.probes.clear()

    def accept_vehicle(self, now, uid):
        if self.last_from != self.peer:           # the robot moved to another port of the typed address
            self.peer = self.destination = self.last_from
        self.last_vehicle = now
        self.uid = uid or self.uid
        self.probes.clear()            # a reply from a previous outage is no longer proof

    def candidate(self, addr, now, uid, probe):
        """True for a matching board, False while pending or refused, None for an unknown board."""
        if addr in self.rejected or len(self.rejected) >= UDP_CANDIDATE_LIMIT:
            return False
        # Even an unsolicited mismatch rules out this address. Only a solicited match can authorize it.
        if uid and self.uid and uid != self.uid:
            self.rejected.add(addr)
            self.probes.pop(addr, None)
            return False
        if now - self.last_vehicle <= 1:
            return False
        asked = self.probes.get(addr)
        if asked and uid and self.uid:
            return True
        if not asked or now - asked[1] >= UDP_PROBE_REPEAT_S:
            if not asked and len(self.probes) >= UDP_CANDIDATE_LIMIT:
                del self.probes[min(self.probes, key=lambda a: self.probes[a][1])]
            self.probes[addr] = (asked[0] if asked else now, now)
            probe()
        # Give a board that may match time to answer, even if it appeared after LOST.
        if self.uid and (not asked or now - asked[0] < UDP_PROBE_INTERVAL_S):
            return False
        return None

    def send(self, data, droppable=False, heartbeat=False):
        destination = self.destination or self.remote
        if destination is None:
            return False                          # nobody was chosen: nothing is sent
        self.sock.sendto(data, destination)
        if heartbeat and self.remote not in (None, destination):
            if time.perf_counter() - (self.last_vehicle or self.opened) >= self.lost_after_s:
                self.sock.sendto(data, self.remote)
        return True

    def send_to(self, data, addr):
        self.sock.sendto(data, addr)

    def flush(self):
        return None

    def close(self):
        self.sock.close()


class _TcpStream:
    """One connected TCP socket that carries MAVLink. chunks: bytes read before it was taken (S12 R2: what a side
    connection brought), parsed first; parser / messages (S17): it was already parsed, go on with that parser and
    handle these messages first."""
    closed_code = 'tcp_reset'

    def __init__(self, sock, chunks=(), parser=None, messages=()):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:                    # already closed by the other side: the first read says so
            log.debug('MAVLink link: TCP_NODELAY not set: %s', exc)
        self.sock = sock
        self.listen = False
        self.last_from = None
        self.rx_packets = len(chunks)
        self._out = bytearray()                   # the rest of a packet the socket did not take whole
        self.blocked = 0                          # droppable packets not sent: the socket was full
        self.pending = list(chunks)
        self.parser, self.messages = parser, list(messages)

    def receive(self):
        chunks = []
        while True:
            try:
                data = self.sock.recv(65535)
            except (BlockingIOError, InterruptedError):
                return chunks
            except OSError as exc:
                raise _Closed(exc) from None
            if not data:
                if chunks:
                    return chunks + [None]        # deliver what came, then report the close
                raise _Closed('closed by peer')
            self.rx_packets += 1
            chunks.append(data)

    def send(self, data, droppable=False):
        """S6.2: never a half packet on the stream (a non-blocking sendall can stop in the middle of one),
        and a droppable packet (MANUAL_CONTROL: only the newest matters) is dropped, never queued, while the
        socket would block; others wait in a small outbox (TCP_OUTBOX_MAX) and go first when it drains."""
        self.flush()
        if self._out:
            if droppable or len(self._out) + len(data) > TCP_OUTBOX_MAX:
                self.blocked += 1
                return False
            self._out += data
            return True
        try:
            sent = self.sock.send(data)
        except (BlockingIOError, InterruptedError):
            sent = 0
        if sent == 0 and droppable:
            self.blocked += 1
            return False
        if sent < len(data):
            self._out += data[sent:]
        return True

    def flush(self):
        """Send what waits in the outbox, as far as the socket takes it; True when something is left."""
        if self._out:
            try:
                sent = self.sock.send(self._out)
            except (BlockingIOError, InterruptedError):
                sent = 0
            del self._out[:sent]
        return bool(self._out)

    def close(self, abort=False):
        """S6.9.2: shutdown + close; abort=True resets the connection (RST): what still waits in our send buffer
        (old commands after an outage) is thrown away, and a robot server stuck writing to us gets an error."""
        try:
            if abort:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER_RESET)
            else:
                self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:                           # already reset / not connected: close() below still frees it
            pass
        self.sock.close()


class _TcpClient(_TcpStream):
    """The stream we opened to the robot's TCP server."""

    def __init__(self, settings, stop, tick=None):
        addr = _resolve(settings.host, settings.port, socket.SOCK_STREAM)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tune_tcp(sock, settings)                  # S6.9.2: before connect, so the window is set from the start
        sock.setblocking(False)
        err = sock.connect_ex(addr)
        if err not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK, getattr(errno, 'WSAEWOULDBLOCK', -1)):
            sock.close()
            raise _OpenError(connect_code(err), error=errno.errorcode.get(err, err))
        deadline = time.perf_counter() + settings.tcp_connect_timeout_s
        while err != 0:
            if stop.is_set():
                sock.close()
                raise _OpenError('stopped')
            _r, writable, failed = select.select([], [sock], [sock], TICK_S)
            if tick is not None:
                tick()
            if writable or failed:
                err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if err:
                    sock.close()
                    raise _OpenError(connect_code(err), error=errno.errorcode.get(err, err))
                break
            if time.perf_counter() > deadline:
                sock.close()
                raise _OpenError('tcp_timeout')
        super().__init__(sock)


class _TcpSide:
    """S12 R2: a TCP connection tried next to a silent one. It never sends: the first one that brings data from the
    robot becomes the link's socket (_TcpStream), the others are reset."""

    def __init__(self, settings, now):
        addr = _resolve(settings.host, settings.port, socket.SOCK_STREAM)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tune_tcp(sock, settings)
        sock.setblocking(False)
        err = sock.connect_ex(addr)
        if err not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK, getattr(errno, 'WSAEWOULDBLOCK', -1)):
            sock.close()
            raise _OpenError(connect_code(err), error=errno.errorcode.get(err, err))
        self.sock = sock
        self.started_at = now
        self.connected = err == 0
        self.chunks = []

    def on_connect_ready(self):
        """The socket became writable or failed: True when connected; raises _OpenError on failure."""
        err = self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        if err:
            raise _OpenError(connect_code(err), error=errno.errorcode.get(err, err))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.connected = True
        return True

    def receive(self):
        """Read what came; raises _Closed when the robot closed it."""
        try:
            data = self.sock.recv(65535)
        except (BlockingIOError, InterruptedError):
            return False
        except OSError as exc:
            raise _Closed(exc) from None
        if not data:
            raise _Closed('closed by peer')
        self.chunks.append(data)
        return True

    def close(self):
        _reset(self.sock)


class _TcpServer:
    """S17 B: our listening port. It lives as long as the link does (or the search), so the robot can dial again at any
    moment. Only connections from the robot's address are handed out; everybody else is closed at once and counted. No
    address (nobody is named): everybody is closed. keep: the list of robots is open, strangers go to `guests`."""
    STRANGER_S = 10.0                             # a robot that is refused dials again after some seconds
    MAX_GUESTS = 64

    def __init__(self, settings, address=None, keep=False, holder=True):
        self.settings = settings
        self.guests = [] if keep else None        # [(stream, (ip, port))]
        self.address = address or (_resolve(settings.host, settings.local_port, socket.SOCK_STREAM)[0]
                                   if settings.host else None)
        self.strangers = {}                       # ip -> last time it dialled
        self.accepted = 0
        bind = (settings.bind_host, settings.local_port)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            tune_tcp(sock, settings)              # accepted sockets inherit it
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(bind)
            sock.listen(16)
            sock.setblocking(False)
        except OSError as exc:
            sock.close()
            raise bind_error(exc, *bind, proto='tcp', holder=holder) from None
        self.sock = sock

    def accept(self, now):
        """[(stream, (ip, port))] of the robot's new connections; strangers are reset."""
        out = []
        while True:
            try:
                sock, addr = self.sock.accept()
            except (BlockingIOError, InterruptedError):
                return out
            except OSError as exc:                # the caller hung up before we answered
                log.debug('MAVLink link: accept failed: %s', exc)
                return out
            if addr[0] != self.address:
                self.strangers[addr[0]] = now
                if len(self.strangers) > 4096:    # never grows without end
                    self.strangers = {k: t for k, t in self.strangers.items() if now - t < self.STRANGER_S}
                if self.guests is None or len(self.guests) >= self.MAX_GUESTS:
                    _reset(sock)
                    continue
            try:
                sock.setblocking(False)
                tune_tcp(sock, self.settings)
                (out if addr[0] == self.address else self.guests).append((_TcpStream(sock), addr))
                self.accepted += addr[0] == self.address
            except OSError as exc:
                log.debug('MAVLink link: a new connection failed at once: %s', exc)
                sock.close()

    def others(self, now):
        return sum(1 for t in self.strangers.values() if now - t <= self.STRANGER_S)

    def close(self):
        for stream, _addr in self.guests or ():
            stream.close(abort=True)
        self.guests = None
        self.sock.close()


def _reset(sock):
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER_RESET)
    except OSError:                               # never connected: close() below still frees it
        pass
    sock.close()
