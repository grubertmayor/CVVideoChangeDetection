"""A MAVLink relay with delay, jitter and loss between a client and a simulator (no netem needed).

    python -m tools.sim.lossy_relay --target tcp:127.0.0.1:5763 --delay-ms 150 --jitter-ms 50 --loss 0.02
    python -m tools.sim.lossy_relay --profile bad                      # 400+-150 ms, 10% loss
    python -m tools.sim.lossy_relay --profile lte_weak --reorder-p 0.05  # S6.1 profiles, options override
    python -m tools.sim.lossy_relay --target udp:127.0.0.1:14560 --listen udp:14571

The client connects to the relay's UDP port (`udpout:127.0.0.1:14570` by default), or with
`--listen tcp:[HOST:]PORT` (S6.2) over TCP (`tcp:127.0.0.1:PORT`, one client at a time): then the
impairment models TCP over the link (link_impairment `reliable`: lost packets resent after a fast
retransmit / timeout, delivery in order, nothing dropped); the relay
connects to the simulator (`--target tcp:HOST:PORT`, e.g. ArduPilot SITL SERIAL2 on 5763, or
`--target udp:HOST:PORT`). The impairment (tools/link_impairment.py, as in fake_robot: delay, jitter,
loss, bursts, outages, reordering, a bandwidth cap with a competing "video" stream downlink) applies
to each MAVLink packet in both directions: the TCP stream from SITL is cut into packets first, so
a "lost" packet is a whole MAVLink message and the stream never carries half a packet.

S12 N4, the Starlink profiles (`tcp_cc`, TCP client): every accepted connection gets a fresh TCP with congestion control
and a 64 kB send buffer each way (tools/sim/tcp_model.py); a packet that does not fit in a full buffer is dropped, as
ArduPilot drops what its port cannot take. The connect: the relay accepts at once but holds the connection (reads
nothing, sends nothing) for as long as the modelled handshake takes (a SYN in a cut is repeated after 1, 3, 7 and
15 s); when every try fails, it closes the connection at 31 s.
"""
import argparse
import select
import socket
import sys
import time

if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from tools.link_impairment import PROFILES, add_impairment_arguments, impairment_pair, parse_impairment_args  # noqa: F401
from robot import privacy
from robot.mavlink_v2 import disable_udp_connreset

MAGIC_V1 = 0xFE
MAGIC_V2 = 0xFD
SIGNED = 0x01


class MavlinkFramer:
    """Cuts a byte stream into whole MAVLink 1/2 packets (no CRC check: the receiver does that)."""

    def __init__(self):
        self._buf = bytearray()
        self.skipped = 0

    def feed(self, data):
        self._buf.extend(data)
        packets = []
        while True:
            start = next((i for i, b in enumerate(self._buf) if b in (MAGIC_V1, MAGIC_V2)), None)
            if start is None:
                self.skipped += len(self._buf)
                self._buf.clear()
                return packets
            if start:
                self.skipped += start
                del self._buf[:start]
            if len(self._buf) < 3:
                return packets
            length = self._buf[1]
            if self._buf[0] == MAGIC_V2:
                size = 10 + length + 2 + (13 if self._buf[2] & SIGNED else 0)
            else:
                size = 6 + length + 2
            if len(self._buf) < size:
                return packets
            packets.append(bytes(self._buf[:size]))
            del self._buf[:size]


def _host_port(spec, default_host=None):
    host, _, port = spec.rpartition(':')
    return host or default_host, int(port)


class LossyRelay:
    def __init__(self, args, initial_client=None):
        self.args = args
        proto, _, rest = args.listen.partition(':')
        if proto not in ('udp', 'tcp'):
            raise ValueError('--listen supports udp:[HOST:]PORT or tcp:[HOST:]PORT')
        self.client_proto = proto
        self.client_addr = initial_client
        self.target_switches = 0
        self.server_sock = None
        # S12 R2 [ПРИПУЩЕННЯ]: a robot TCP server that takes a new connection in place of the old one (as fake_robot);
        # without it a new connection waits in the backlog until the old one is gone
        self.newest_wins = bool(getattr(args, 'newest_wins', False))
        if proto == 'udp':
            self.client_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.client_sock.bind(_host_port(rest, '0.0.0.0'))
            self.client_sock.setblocking(False)
            disable_udp_connreset(self.client_sock)
            self.port = self.client_sock.getsockname()[1]
        else:
            self.server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server_sock.bind(_host_port(rest, '0.0.0.0'))
            self.server_sock.listen(1)
            self.server_sock.setblocking(False)
            self.port = self.server_sock.getsockname()[1]
            self.client_sock = None              # the accepted connection
            self.client_framer = MavlinkFramer()
        args.reliable = proto == 'tcp'           # TCP to the client: the TCP model of the link (S6.2)
        self.target_proto, _, rest = args.target.partition(':')
        self.target_addr = _host_port(rest)
        if self.target_proto not in ('tcp', 'udp') or self.target_addr[0] is None:
            raise ValueError('--target must be tcp:HOST:PORT or udp:HOST:PORT')
        self.target_sock = None
        self.framer = MavlinkFramer()
        self.up, self.down = impairment_pair(args)   # up: client -> sim, down: sim -> client
        self.tcp_cc = hasattr(self.down, 'room')     # S12 N4: a fresh connection state per client
        self.client_ready_at = None                  # S12 N4: the modelled handshake ends then (None: ready)
        self.client_fail_at = None                   # ... or every SYN try failed: closed then
        self.stats = {'up_in': 0, 'down_in': 0, 'up_out': 0, 'down_out': 0, 'up_bytes': 0, 'down_bytes': 0,
                      'sndbuf_dropped': 0, 'slow_connects': 0, 'failed_connects': 0}
        self._running = True
        self.send_errors = 0

    def _connect_target(self):
        if self.target_proto == 'tcp':
            sock = socket.create_connection(self.target_addr, timeout=5)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        else:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(self.target_addr)
            disable_udp_connreset(sock)
        sock.setblocking(False)
        self.target_sock = sock
        self.framer = MavlinkFramer()

    def stop(self):
        self._running = False

    def close(self):
        for sock in (self.client_sock, self.target_sock, self.server_sock):
            if sock is not None:
                sock.close()

    def run(self, status=print):
        self._connect_target()
        next_status = time.perf_counter() + 1.0
        while self._running:
            now = time.perf_counter()
            wake = next_status
            for q in (self.up, self.down):
                due = q.next_due()
                if due is not None:
                    wake = min(wake, due)
            held = self._held(now)
            socks = [s for s in (None if held else self.client_sock, self.target_sock) if s is not None]
            if self.server_sock is not None and (self.client_sock is None or self.newest_wins):
                socks.append(self.server_sock)
            ready, _w, _x = select.select(socks, [], [], max(0.0, min(wake - now, 0.05)))
            now = time.perf_counter()
            if held and self.client_sock is not None and self._held(now):
                ready = [s for s in ready if s is not self.client_sock]
            if self.server_sock is not None and self.server_sock in ready:
                self._accept()
            if self.client_sock is not None and self.client_sock in ready:
                if self.client_proto == 'tcp':
                    self._from_tcp_client(now)
                else:
                    self._from_client(now)
            if self.target_sock in ready:
                if not self._from_target(now):
                    status('relay: simulator closed the connection')
                    return 1
            for packet in self.up.pop_due(now):
                self._send_target(packet)
            for packet in self.down.pop_due(now):
                if self.client_addr is not None or (self.client_proto == 'tcp' and self.client_sock is not None):
                    self._send_client(packet)
            if self.client_fail_at is not None and now >= self.client_fail_at and self.client_sock is not None:
                self._drop_tcp_client('the modelled connect failed')
            if now >= next_status:
                next_status += 1.0
                if not self.args.quiet:
                    status(self.status_line())
        return 0

    def _from_client(self, now):
        while True:
            try:
                data, addr = self.client_sock.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return
            except ConnectionResetError:
                continue
            if self.client_addr is not None and self.client_addr != addr:
                self.target_switches += 1
            self.client_addr = addr
            for packet in MavlinkFramer().feed(data):
                self.stats['up_in'] += 1
                self.stats['up_bytes'] += len(packet)
                self.up.submit(packet, now)

    def _accept(self):
        try:
            conn, addr = self.server_sock.accept()
        except (BlockingIOError, InterruptedError):
            return
        if self.client_sock is not None:            # S12 R2 --newest-wins: a new connection replaces the old one
            self._drop_tcp_client('replaced by a new connection')
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.settimeout(2.0)                     # read only when select says so; a send may wait (localhost)
        self.client_sock, self.client_addr, self.client_framer = conn, addr, MavlinkFramer()
        if self.tcp_cc:
            from tools.sim.tcp_model import CONNECT_GIVE_UP_S, connect_delay
            self.up, self.down = impairment_pair(self.args)      # a new connection starts with a fresh state
            now = time.perf_counter()
            delay = connect_delay(self.up.fwd, self.down.fwd, now)
            self.client_ready_at = now + (CONNECT_GIVE_UP_S if delay is None else delay)
            self.client_fail_at = self.client_ready_at if delay is None else None
            if delay is None:
                self.stats['failed_connects'] += 1
            elif delay > 0.5:
                self.stats['slow_connects'] += 1

    def _held(self, now):
        """S12 N4: the accepted connection waits for its modelled handshake."""
        if self.client_ready_at is None:
            return False
        if now >= self.client_ready_at and self.client_fail_at is None:
            self.client_ready_at = None
            return False
        return True

    def _drop_tcp_client(self, why):
        if not self.args.quiet:
            print(privacy.mask('relay: TCP client {} ({})'.format(self.client_addr, why)), file=sys.stderr)
        self.client_sock.close()
        self.client_sock = self.client_addr = None
        self.client_ready_at = self.client_fail_at = None

    def _submit(self, imp, packet, now):
        if self.tcp_cc and self._held(now):
            return                                   # S12 N4: no connection yet
        if self.tcp_cc and imp.room(now) < len(packet):
            self.stats['sndbuf_dropped'] += 1        # S12 N4: the sender's buffer is full
            return
        imp.submit(packet, now)

    def _from_tcp_client(self, now):
        try:
            data = self.client_sock.recv(65535)
        except OSError as exc:
            self._drop_tcp_client(exc)
            return
        if not data:
            self._drop_tcp_client('closed')
            return
        for packet in self.client_framer.feed(data):
            self.stats['up_in'] += 1
            self.stats['up_bytes'] += len(packet)
            self._submit(self.up, packet, now)

    def _from_target(self, now):
        while True:
            try:
                data = self.target_sock.recv(65535)
            except (BlockingIOError, InterruptedError):
                return True
            except ConnectionResetError:
                if self.target_proto == 'udp':
                    continue
                return False
            if not data:
                return self.target_proto == 'udp'
            for packet in self.framer.feed(data):
                self.stats['down_in'] += 1
                self.stats['down_bytes'] += len(packet)
                self._submit(self.down, packet, now)
            if self.target_proto == 'udp':
                self.framer = MavlinkFramer()      # a datagram never continues in the next one

    def _send_target(self, packet):
        try:
            self.target_sock.sendall(packet) if self.target_proto == 'tcp' else self.target_sock.send(packet)
            self.stats['up_out'] += 1
        except OSError as exc:
            self._send_error('simulator', exc)

    def _send_client(self, packet):
        try:
            if self.client_proto == 'tcp':
                self.client_sock.sendall(packet)
            else:
                self.client_sock.sendto(packet, self.client_addr)
            self.stats['down_out'] += 1
        except OSError as exc:              # one failed datagram is dropped, the relay goes on
            self._send_error('client', exc)
            if self.client_proto == 'tcp' and self.client_sock is not None:
                self._drop_tcp_client(exc)

    def _send_error(self, where, exc):
        self.send_errors += 1
        if self.send_errors in (1, 10, 100) or self.send_errors % 1000 == 0:
            print('relay: send to {} failed ({} errors so far): {}'.format(where, self.send_errors, exc),
                  file=sys.stderr)

    def status_line(self):
        s = self.stats
        line = 'up {} in / {} out ({:.1%} dropped)   down {} in / {} out ({:.1%} dropped)'.format(
            s['up_in'], s['up_out'], self.up.measured_loss, s['down_in'], s['down_out'], self.down.measured_loss)
        if self.client_proto == 'udp':
            line += '   target switches {}'.format(self.target_switches)
        if self.down.competing_kbps > 0:
            line += '   video {:.0f} kB through, {} packets dropped'.format(
                self.down.competing_bytes / 1000, self.down.competing_dropped)
        return line


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog='python -m tools.sim.lossy_relay', description=__doc__.split('\n\n')[0])
    parser.add_argument('--listen', default='udp:14570',
                        help='port for the client: udp:[HOST:]PORT, or tcp:[HOST:]PORT with the TCP model of the '
                             'link (S6.2) (default udp:14570)')
    parser.add_argument('--target', default='tcp:127.0.0.1:5763',
                        help='simulator: tcp:HOST:PORT or udp:HOST:PORT (default tcp:127.0.0.1:5763, SITL SERIAL2)')
    parser.add_argument('--quiet', action='store_true', help='no status line')
    parser.add_argument('--newest-wins', action='store_true',
                        help='TCP: a new client connection replaces the current one (default: it waits until the '
                             'current one is gone)')
    add_impairment_arguments(parser)               # with --profile (tools/link_impairment.py PROFILES)
    return parse_impairment_args(parser, argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        relay = LossyRelay(args)
    except (OSError, ValueError) as exc:
        print('relay: {}'.format(exc), file=sys.stderr)
        return 2
    print('relay: udp port {} <-> {} {}, delay {} ms, jitter {} ms, loss {}{}'.format(
        relay.port, args.target, '(profile {})'.format(args.profile) if args.profile else '',
        args.delay_ms, args.jitter_ms, args.loss,
        ', cap {} kbit/s'.format(args.rate_kbps) if args.rate_kbps else ''), flush=True)
    try:
        return relay.run(status=lambda line: print(line, flush=True))
    except OSError as exc:
        print('relay: {}'.format(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        relay.close()


if __name__ == '__main__':
    sys.exit(main())
