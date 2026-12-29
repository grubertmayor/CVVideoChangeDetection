"""S9.4: detection and the mapping from parameters against a running SITL robot (robot1 replica), as the user would.

    set SITL_CONTRACT=0& set SITL_EXTRA_PARM=%CD%\\tools\\sim\\robot1_replica.parm& tools\\sim\\run_ardupilot_rover.bat --wipe
    pixi run python -m tools.sim.detect_check [--tcp-port 5762] [--relay-port 5763] [--listen-port 14550]

Three cases, each printed as the detection table:
1. `127.0.0.1 5762` typed: SITL's TCP server -> tcp_client.
2. The WireGuard case: a relay takes our packets on the typed address (127.0.0.2:5999) and sends SITL's frames from
   another one (127.0.0.1) to this PC's port -> udp: the autopilot returns the number we sent to the typed address, so
   it is the same device (S17).
3. The parameters of the robot (read over the link the detection picked): robot.mapping_from_params candidates.
Exit 0 when every case gave the expected pick, 1 otherwise.
"""
import argparse
import socket
import sys
import threading
import time

import mkl_compat  # noqa: F401

from robot import autodetect
from robot.link import LinkState, MavLink
from robot.mapping_from_params import from_params
from robot import vehicle_config as vc


class Relay:
    """TCP client to SITL <-> UDP: in on 127.0.0.2:5999, out from 127.0.0.1 to 127.0.0.1:listen_port (what a WireGuard
    server-side relay does)."""
    TYPED = ('127.0.0.2', 5999)

    def __init__(self, tcp_port, listen_port):
        self.tcp = socket.create_connection(('127.0.0.1', tcp_port), timeout=3)
        self.tcp.settimeout(0.1)
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(('127.0.0.1', 0))
        self.typed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.typed.bind(self.TYPED)
        self.typed.settimeout(0.1)
        self.peer = ('127.0.0.1', listen_port)
        self.stop = threading.Event()
        self.threads = [threading.Thread(target=f, daemon=True) for f in (self._down, self._up)]
        for t in self.threads:
            t.start()

    def _down(self):
        while not self.stop.is_set():
            try:
                data = self.tcp.recv(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data:
                return
            self.udp.sendto(data, self.peer)

    def _up(self):
        while not self.stop.is_set():
            try:
                data, _src = self.typed.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                self.tcp.sendall(data)
            except OSError:
                return

    def close(self):
        self.stop.set()
        for t in self.threads:
            t.join(1)
        self.tcp.close()
        self.udp.close()
        self.typed.close()


def show(title, det):
    print('== ' + title)
    for line in det.table():
        print('  ' + line)
    return det


def read_params(settings):
    link = MavLink(settings).start()
    watch = vc.VehicleConfigWatch(link)
    got = []
    watch.subscribe(got.append)
    watch.start()
    try:
        deadline = time.perf_counter() + 60
        while time.perf_counter() < deadline and not (got and 'повторю' not in got[-1].outputs.reason):
            time.sleep(0.2)
        return got[-1] if got and link.state in (LinkState.CONNECTED, LinkState.DEGRADED) else None
    finally:
        watch.close()
        link.close()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--tcp-port', type=int, default=5762)
    p.add_argument('--relay-port', type=int, default=5763)
    p.add_argument('--listen-port', type=int, default=14550)
    args = p.parse_args(argv)
    ok = True
    t0 = time.perf_counter()
    det = show('1. SITL TCP: «127.0.0.1 {}»'.format(args.tcp_port),
               autodetect.detect(['127.0.0.1', str(args.tcp_port)]))
    ok &= det.found and det.chosen.method == 'tcp_client'
    print('  ({:.1f} с)'.format(time.perf_counter() - t0))
    relay = Relay(args.relay_port, args.listen_port)
    try:
        t0 = time.perf_counter()
        det2 = show('2. WireGuard-подібний: робот штовхає на {} з 127.0.0.1, введено «127.0.0.2 5999»'.format(
            args.listen_port), autodetect.detect(['127.0.0.2', '5999'], local_port=args.listen_port))
        ok &= (det2.found and det2.chosen.method == 'udp' and det2.chosen.other_source
               and det2.chosen.local_port == args.listen_port)
        print('  ({:.1f} с)'.format(time.perf_counter() - t0))
    finally:
        relay.close()
    config = read_params(det.settings()) if det.found else None
    print('== 3. Схема з параметрів (робот {})'.format(config.key if config else '—'))
    if config is None:
        print('  параметри не прочитано')
        return 1
    result = from_params(config.params)
    for line in result.lines():
        print('  ' + line)
    best = result.best
    ok &= best is not None and best.mapping.mixing == 'direct' and \
        [(c.role, c.rc) for c in best.mapping.channels] == [('throttle', 3), ('steering', 1)]
    print('РЕЗУЛЬТАТ: {}'.format('усе як очікувано' if ok else 'НЕ так, як очікувано'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
