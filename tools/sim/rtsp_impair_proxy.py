"""An RTSP proxy that puts a bad link between a camera (or MediaMTX) and the viewer (S7 N0), no netem needed.

    pixi run rtsp_impair_proxy --upstream rtsp://127.0.0.1:8554 --listen 8654 --profile field-starlink
    # the viewer opens rtsp://127.0.0.1:8654/<path> with UDP or TCP, as it would open the camera

Every RTSP session gets its own connection to the upstream server. What crosses the "link":
- the RTSP control connection (both ways) and, with RTSP over TCP, the interleaved RTP / RTCP ('$' frames):
  through the TCP model of tools/link_impairment.py (`reliable`: nothing lost, a lost try resent after a fast
  retransmit or a timeout, everything behind it waits; with --mtu-bytes and --mtu-mode drop a frame above the
  MTU is a PMTU black hole until the sender falls back to small segments);
- with RTSP over UDP, every RTP / RTCP datagram: dropped, delayed and reordered by the same profile
  (camera -> viewer on the downlink, the viewer's RTCP receiver reports and NAT punches on the uplink).
SETUP's Transport header is rewritten so that the server sends RTP to this proxy's UDP ports and the
viewer receives it from them; URLs in requests, Content-Base and the SDP are rewritten between the proxy
and upstream addresses (Content-Length follows).

S12 N4, the Starlink profiles (`tcp_cc`): TCP with congestion control and a 64 kB send buffer (tools/sim/tcp_model.py);
while the camera side's buffer is full the proxy stops reading the camera, which then queues or drops as a real one
does (MediaMTX drops for a slow reader). The TCP connect: Windows loopback cannot hold back a real SYN, so the proxy
accepts at once and holds the connection (no upstream connect, no answer) for as long as the model's handshake takes:
a SYN in a cut or lost is repeated after 1, 3, 7 and 15 s; when all fail, the connection is closed at 31 s.
The older profiles: the TCP connect is not modelled. One process, one thread per RTSP session; counters on exit and
every --report-s seconds.
"""
import argparse
import itertools
import re
import select
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

from tools.link_impairment import PROFILES, add_impairment_arguments, impairment_pair, parse_impairment_args

_HEADER_END = b'\r\n\r\n'
_CSEQ = re.compile(rb'^cseq:[ \t]*(\d+)', re.I | re.M)
_CONTENT_LENGTH = re.compile(rb'^content-length:[ \t]*(\d+)', re.I | re.M)
_TRANSPORT = re.compile(rb'^(transport:[^\r\n]*)', re.I | re.M)
_PORTS = re.compile(rb'(client_port|server_port)=(\d+)(?:-(\d+))?', re.I)


def split_stream(buffer):
    """Cut a byte stream from an RTSP connection into whole items: ('rtsp', bytes) messages (headers and
    body) and ('$', channel, bytes) interleaved frames (with their 4-byte header). Returns (items, rest)."""
    items = []
    pos = 0
    data = bytes(buffer)
    while pos < len(data):
        if data[pos] == 0x24:                       # '$' channel length(2)
            if len(data) - pos < 4:
                break
            length = int.from_bytes(data[pos + 2:pos + 4], 'big')
            if len(data) - pos < 4 + length:
                break
            items.append(('$', data[pos + 1], data[pos:pos + 4 + length]))
            pos += 4 + length
            continue
        end = data.find(_HEADER_END, pos)
        if end < 0:
            break
        header = data[pos:end + 4]
        match = _CONTENT_LENGTH.search(header)
        body_length = int(match.group(1)) if match else 0
        if len(data) - (end + 4) < body_length:
            break
        items.append(('rtsp', data[pos:end + 4 + body_length]))
        pos = end + 4 + body_length
    return items, data[pos:]


def rewrite_message(message, replace_urls=(), ports=None):
    """An RTSP message with URL prefixes replaced (`replace_urls` [(old, new)] bytes, headers and body) and
    the Transport header's client_port / server_port mapped by `ports` (callable (kind, first) -> new first,
    or None to keep). Content-Length is updated."""
    end = message.find(_HEADER_END)
    header, body = message[:end + 4], message[end + 4:]
    for old, new in replace_urls:
        header = header.replace(old, new)
        body = body.replace(old, new)
    if ports is not None:
        def transport(match):
            def port_pair(m):
                first = int(m.group(2))
                mapped = ports(m.group(1).decode().lower(), first)
                if mapped is None:
                    return m.group(0)
                if m.group(3) is None:
                    return '{}={}'.format(m.group(1).decode(), mapped).encode()
                return '{}={}-{}'.format(m.group(1).decode(), mapped, mapped + 1).encode()
            return _PORTS.sub(port_pair, match.group(1))
        header = _TRANSPORT.sub(transport, header)
    if _CONTENT_LENGTH.search(header):
        header = _CONTENT_LENGTH.sub(lambda m: b'Content-Length: ' + str(len(body)).encode(), header, count=1)
    return header + body


def _udp_pair(host='0.0.0.0'):
    """Two bound UDP sockets on consecutive ports (RTP even, RTCP = RTP + 1)."""
    for _ in range(50):
        rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtp.bind((host, 0))
        port = rtp.getsockname()[1]
        if port % 2:
            rtp.close()
            continue
        rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            rtcp.bind((host, port + 1))
        except OSError:
            rtp.close()
            rtcp.close()
            continue
        for s in (rtp, rtcp):
            s.setblocking(False)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            _disable_connreset(s)
        return rtp, rtcp
    raise OSError('no free consecutive UDP port pair')


def _disable_connreset(sock):
    """Windows: an ICMP port unreachable must not make the next recvfrom fail (WSAECONNRESET)."""
    if hasattr(socket, 'SIO_UDP_CONNRESET'):
        try:
            sock.ioctl(socket.SIO_UDP_CONNRESET, False)
        except OSError:
            pass


class Counters:
    def __init__(self):
        self.lock = threading.Lock()
        self.values = {}

    def add(self, key, n=1):
        with self.lock:
            self.values[key] = self.values.get(key, 0) + n

    def snapshot(self):
        with self.lock:
            return dict(self.values)


def _cseq(message):
    head = message[:message.find(_HEADER_END)] if _HEADER_END in message else message
    match = _CSEQ.search(head)
    return int(match.group(1)) if match else None


class Session(threading.Thread):
    """One viewer connection and its upstream connection, with the impairment in between."""

    _ids = itertools.count(1)

    def __init__(self, client, client_addr, args, counters):
        super().__init__(name='rtsp-session', daemon=True)
        self.id = next(self._ids)
        self.client, self.client_addr, self.args, self.counters = client, client_addr, args, counters
        self.upstream = urlsplit(args.upstream)
        self.proxy_base = 'rtsp://{}:{}'.format(args.public_host, args.listen).encode()
        self.upstream_base = '{}://{}'.format(self.upstream.scheme, self.upstream.netloc).encode()
        seed_args = argparse.Namespace(**vars(args))
        seed_args.seed = args.seed * 1000 + self.id
        self.up_udp, self.down_udp = impairment_pair(seed_args)
        seed_args.reliable = True
        self.up_tcp, self.down_tcp = impairment_pair(seed_args)
        self.server = None
        self.server_side = {}       # client RTP port asked in SETUP -> (rtp, rtcp) sockets facing the server
        self.client_side = {}       # server RTP port -> (rtp, rtcp) sockets facing the client
        self.routes = {}            # socket -> (send socket, destination (host, port))
        self.pending_client_ports = {}       # CSeq of a SETUP waiting for its reply -> the client port
        self.stop_event = threading.Event()
        self._buffers = {}
        self._backlog_max = 0

    # -- rewriting --------------------------------------------------------------------------------------
    def _request(self, message):
        cseq = _cseq(message)

        def ports(kind, first):
            if kind != 'client_port':
                return None
            if first not in self.server_side:
                self.server_side[first] = _udp_pair()
            if cseq is not None:
                self.pending_client_ports[cseq] = first
            return self.server_side[first][0].getsockname()[1]
        return rewrite_message(message, [(self.proxy_base, self.upstream_base)], ports)

    def _reply(self, message):
        # paired by CSeq, and dropped on any reply: a refused SETUP (401, 454, 461) has no Transport header
        cseq = _cseq(message)
        client_port = self.pending_client_ports.pop(cseq, None) if cseq is not None else None
        if not _TRANSPORT.search(message[:message.find(_HEADER_END)]):
            client_port = None
        server_port = []

        def ports(kind, first):
            if kind == 'client_port':
                return client_port
            if kind == 'server_port' and client_port is not None:
                server_port.append(first)
                if first not in self.client_side:
                    self.client_side[first] = _udp_pair()
                return self.client_side[first][0].getsockname()[1]
            return None
        out = rewrite_message(message, [(self.upstream_base, self.proxy_base)], ports)
        if client_port is not None and server_port:
            self._route(client_port, server_port[0])
        return out

    def _route(self, client_port, server_port):
        """Wire the four UDP sockets of one SETUP: server -> proxy -> viewer and back."""
        s_rtp, s_rtcp = self.server_side[client_port]
        c_rtp, c_rtcp = self.client_side[server_port]
        server_host = socket.gethostbyname(self.upstream.hostname)
        client_host = self.client_addr[0]
        self.routes[s_rtp] = (c_rtp, (client_host, client_port), 'down')
        self.routes[s_rtcp] = (c_rtcp, (client_host, client_port + 1), 'down')
        self.routes[c_rtp] = (s_rtp, (server_host, server_port), 'up')
        self.routes[c_rtcp] = (s_rtcp, (server_host, server_port + 1), 'up')

    # -- the loop ---------------------------------------------------------------------------------------
    def _handshake(self):
        """S12 N4: hold the accepted connection for the modelled TCP handshake; False when it fails."""
        if not getattr(self.args, 'tcp_cc', False):
            return True
        from tools.sim.tcp_model import CONNECT_GIVE_UP_S, connect_delay
        t0 = time.perf_counter()
        delay = connect_delay(self.up_udp, self.down_udp, t0)
        if delay is not None and delay > 0.5:
            self.counters.add('slow connects')
        wait = CONNECT_GIVE_UP_S if delay is None else delay
        if self.stop_event.wait(wait) or delay is None:
            if delay is None:
                self.counters.add('failed connects')
            return False
        return True

    def run(self):
        if not self._handshake():
            self.client.close()
            return
        try:
            self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if getattr(self.args, 'tcp_cc', False):
                # S12 N4: a small loopback buffer, so that a full model send buffer holds the camera back at once
                self.server.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 * 1024)
            self.server.settimeout(5)
            self.server.connect((self.upstream.hostname, self.upstream.port or 554))
        except OSError as exc:
            print('session {}: upstream connect failed: {}'.format(self.id, exc), flush=True)
            self.client.close()
            return
        for s in (self.client, self.server):
            s.setblocking(False)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._buffers = {self.client: b'', self.server: b''}
        try:
            self._loop()
        except OSError as exc:
            self.counters.add('session errors')
            print('session {}: {}'.format(self.id, exc), flush=True)
        finally:
            self.close()

    def _loop(self):
        out_client, out_server = bytearray(), bytearray()
        while not self.stop_event.is_set():
            now = time.perf_counter()
            for imp in (self.up_udp, self.down_udp, self.up_tcp, self.down_tcp):
                for item in imp.pop_due(now):
                    kind = item[0]
                    if kind == 'tcp-down':
                        out_client += item[1]
                        self.counters.add('tcp down delivered bytes', len(item[1]))
                    elif kind == 'tcp-up':
                        out_server += item[1]
                    else:
                        _kind, send_sock, dest, data = item
                        try:
                            send_sock.sendto(data, dest)
                        except OSError:
                            self.counters.add('udp send errors')
            out_client = self._flush(self.client, out_client)
            out_server = self._flush(self.server, out_server)
            if len(out_client) > self._backlog_max:           # the viewer does not read: its bytes wait here
                self._backlog_max = len(out_client)
                self.counters.values['viewer backlog max bytes'] = max(
                    self.counters.values.get('viewer backlog max bytes', 0), self._backlog_max)
            dues = [d for d in (imp.next_due() for imp in (self.up_udp, self.down_udp, self.up_tcp,
                                                            self.down_tcp)) if d is not None]
            wait = 0.05 if not dues else max(0.0, min(dues) - time.perf_counter())
            if out_client or out_server:
                wait = min(wait, 0.002)
            readers = [self.client] + list(self.routes)
            if not hasattr(self.down_tcp, 'room') or self.down_tcp.room(now) >= 4096:
                readers.append(self.server)                 # S12 N4: a full send buffer holds the camera back
            elif not dues:
                wait = 0.01
            readable, _w, _x = select.select(readers, [], [], min(wait, 0.05))
            now = time.perf_counter()
            for sock in readable:
                if sock in (self.client, self.server):
                    limit = 65536
                    if sock is self.server and hasattr(self.down_tcp, 'room'):
                        limit = max(1, min(limit, self.down_tcp.room(now)))
                    data = self._recv(sock, limit)
                    if data is None:
                        return
                    self._stream_in(sock, data, now)
                else:
                    self._datagrams_in(sock, now)

    def _flush(self, sock, buffer):
        if not buffer:
            return buffer
        try:
            sent = sock.send(buffer)
        except (BlockingIOError, InterruptedError):
            return buffer
        return buffer[sent:]

    def _recv(self, sock, limit=65536):
        try:
            data = sock.recv(limit)
        except (BlockingIOError, InterruptedError):
            return b''
        except OSError:
            return None
        return data or None

    def _stream_in(self, sock, data, now):
        self._buffers[sock] += data
        items, self._buffers[sock] = split_stream(self._buffers[sock])
        from_client = sock is self.client
        imp = self.up_tcp if from_client else self.down_tcp
        for item in items:
            if item[0] == 'rtsp':
                message = self._request(item[1]) if from_client else self._reply(item[1])
                self.counters.add('rtsp messages')
            else:
                message = item[2]
                self.counters.add('interleaved frames')
                self.counters.add('interleaved bytes', len(message))
            imp.submit(('tcp-up' if from_client else 'tcp-down', message), now, size=len(message))

    def _datagrams_in(self, sock, now):
        send_sock, dest, direction = self.routes[sock]
        imp = self.down_udp if direction == 'down' else self.up_udp
        for _ in range(64):
            try:
                data, _addr = sock.recvfrom(65536)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                self.counters.add('udp recv errors')
                return
            self.counters.add('udp {} packets'.format(direction))
            self.counters.add('udp {} bytes'.format(direction), len(data))
            if not imp.submit(('udp', send_sock, dest, data), now, size=len(data) + 28):
                self.counters.add('udp {} dropped'.format(direction))

    def close(self):
        self.stop_event.set()
        sockets = {self.client, self.server}
        for pair in list(self.server_side.values()) + list(self.client_side.values()):
            sockets.update(pair)
        for s in sockets:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        self.counters.add('sessions closed')


class Proxy:
    def __init__(self, args):
        self.args = args
        self.counters = Counters()
        self.sessions = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind((args.bind, args.listen))
        self.listener.listen(16)
        self.listener.settimeout(0.2)
        self.stop_event = threading.Event()
        if args.listen == 0:
            args.listen = self.listener.getsockname()[1]

    def serve(self, seconds=None):
        start = last_report = time.monotonic()
        while not self.stop_event.is_set():
            if seconds is not None and time.monotonic() - start >= seconds:
                break
            if self.args.report_s and time.monotonic() - last_report >= self.args.report_s:
                last_report = time.monotonic()
                print('proxy: {}'.format(self.counters.snapshot()), flush=True)
            try:
                client, addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.counters.add('sessions')
            session = Session(client, addr, self.args, self.counters)
            self.sessions.append(session)
            session.start()

    def close(self):
        self.stop_event.set()
        for session in self.sessions:
            session.stop_event.set()
        for session in self.sessions:
            session.join(timeout=2)
        self.listener.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='RTSP proxy with a bad link between camera and viewer.')
    parser.add_argument('--upstream', default='rtsp://127.0.0.1:8554',
                        help='RTSP server: rtsp://HOST:PORT (or env:NAME: the URL from that variable)')
    parser.add_argument('--listen', type=int, default=8654, help='RTSP port of the proxy (default 8654)')
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--public-host', default='127.0.0.1', help='host the viewer uses in its URL')
    parser.add_argument('--seconds', type=float, default=None, help='stop after this long (default: Ctrl+C)')
    parser.add_argument('--report-s', type=float, default=0.0, help='print counters every N s (default 0 = off)')
    add_impairment_arguments(parser)
    return parse_impairment_args(parser, argv)


def main(argv=None):
    from robot import privacy
    from robot.secret_arg import from_env
    args = parse_args(argv)
    try:
        args.upstream = from_env(args.upstream)          # S10 U8: Сервіс passes a URL with a password by env
    except ValueError as error:
        print('rtsp_impair_proxy: {}'.format(error), file=sys.stderr, flush=True)
        return 2
    proxy = Proxy(args)
    print('rtsp_impair_proxy: rtsp://{}:{}/<path> -> {} ({})'.format(
        args.public_host, args.listen, privacy.mask(args.upstream), args.profile or 'custom'), flush=True)
    try:
        proxy.serve(args.seconds)
    except KeyboardInterrupt:
        pass
    finally:
        proxy.close()
        print('proxy: {}'.format(proxy.counters.snapshot()), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())


__all__ = ['PROFILES', 'Proxy', 'Session', 'rewrite_message', 'split_stream', 'main']
