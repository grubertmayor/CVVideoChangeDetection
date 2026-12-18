"""A UDP proxy that puts a bad link between an SRT (or any UDP) server and its client (S7 V7), no netem needed.

    python -m tools.sim.udp_impair_proxy --upstream 127.0.0.1:8890 --listen 8790 --profile field-starlink
    # the client (an SRT caller: the srt_gateway, ffmpeg, a player) sends to 127.0.0.1:8790

Every datagram crosses tools/link_impairment.py: client -> server on the uplink, server -> client on the
downlink (the downlink carries the video), dropped, delayed and reordered by the profile. One client at a time
(the latest sender); the server sees all traffic from this proxy's one upstream socket. Counters on exit.
"""
import argparse
import select
import socket
import sys
import threading
import time

from tools.link_impairment import PROFILES, add_impairment_arguments, impairment_pair, parse_impairment_args  # noqa: F401
from tools.sim.rtsp_impair_proxy import _disable_connreset


class UdpImpairProxy(threading.Thread):
    def __init__(self, args):
        super().__init__(name='udp-impair-proxy', daemon=True)
        host, _, port = args.upstream.rpartition(':')
        self.upstream = (host or '127.0.0.1', int(port))
        self.listen = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.listen.bind(('127.0.0.1' if args.local else '0.0.0.0', int(args.listen)))
        self.port = self.listen.getsockname()[1]
        self.server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.server.bind(('0.0.0.0', 0))
        for sock in (self.listen, self.server):
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            _disable_connreset(sock)
        self.up, self.down = impairment_pair(args)
        self.client = None
        self.counters = {'up packets': 0, 'up dropped': 0, 'down packets': 0, 'down dropped': 0, 'send errors': 0}
        self._halt = threading.Event()        # not _stop: that would hide threading.Thread._stop()

    def run(self):
        while not self._halt.is_set():
            now = time.perf_counter()
            for imp in (self.up, self.down):
                for _kind, sock, dest, data in imp.pop_due(now):
                    if dest is None:
                        continue
                    try:
                        sock.sendto(data, dest)
                    except OSError:
                        self.counters['send errors'] += 1
            dues = [d for d in (self.up.next_due(), self.down.next_due()) if d is not None]
            wait = 0.02 if not dues else max(0.0, min(min(dues) - time.perf_counter(), 0.02))
            try:
                readable, _w, _x = select.select([self.listen, self.server], [], [], wait)
            except OSError:
                return                           # closed
            now = time.perf_counter()
            for sock in readable:
                self._read(sock, now)

    def _read(self, sock, now):
        for _ in range(256):
            try:
                data, addr = sock.recvfrom(65536)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            if sock is self.listen:
                self.client = addr
                self.counters['up packets'] += 1
                if not self.up.submit(('udp', self.server, self.upstream, data), now, size=len(data) + 28):
                    self.counters['up dropped'] += 1
            else:
                self.counters['down packets'] += 1
                if not self.down.submit(('udp', self.listen, self.client, data), now, size=len(data) + 28):
                    self.counters['down dropped'] += 1

    def close(self):
        self._halt.set()
        for sock in (self.listen, self.server):
            try:
                sock.close()
            except OSError as exc:
                print('udp_impair_proxy: close failed: {}'.format(exc), file=sys.stderr)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog='python -m tools.sim.udp_impair_proxy', description=__doc__.split('\n\n')[0])
    parser.add_argument('--upstream', required=True, help='HOST:PORT of the UDP server (an SRT listener)')
    parser.add_argument('--listen', default='8790', help='UDP port for the client (0 = any free port)')
    parser.add_argument('--local', action='store_true', help='listen on 127.0.0.1 only')
    parser.add_argument('--seconds', type=float, default=0.0, help='stop after this long (0 = until Ctrl+C)')
    add_impairment_arguments(parser)
    return parse_impairment_args(parser, argv)


def main(argv=None):
    args = parse_args(argv)
    proxy = UdpImpairProxy(args)
    proxy.start()
    print('udp_impair_proxy: 127.0.0.1:{} -> {}:{}'.format(proxy.port, *proxy.upstream), flush=True)
    try:
        deadline = time.monotonic() + args.seconds if args.seconds > 0 else None
        while proxy.is_alive() and (deadline is None or time.monotonic() < deadline):
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        proxy.close()
        print('udp_impair_proxy: {}'.format(proxy.counters), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
