"""S12 R2: TCP control does not wait inside a silent connection: a new one is tried next to it; the first that brings
data from the robot carries control from then on, the other is reset (its old commands are thrown away). Control
goes through exactly one socket at a time; a connection still being tried never sends."""
import select
import socket
import threading
import time

from tests import WatchdogTestCase
from tests.test_robot_link import LinkCase, wait_for


class FreezingForwarder:
    """127.0.0.1:port -> the robot. freeze_existing(): the connections open now stop forwarding (a long TCP
    retransmission wait after an outage); block_new: new connections are accepted, never forwarded."""

    def __init__(self, target_port):
        self.server = socket.socket()
        self.server.bind(('127.0.0.1', 0))
        self.server.listen(8)
        self.port = self.server.getsockname()[1]
        self.target_port = target_port
        self.pairs = []                   # [client, upstream, frozen, bytes from client, closed by client]
        self.block_new = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def freeze_existing(self, frozen=True):
        with self._lock:
            for pair in self.pairs:
                pair[2] = frozen

    def close(self):
        self._stop.set()
        self._thread.join(2)
        for pair in self.pairs:
            for s in pair[:2]:
                if s is not None:
                    s.close()
        self.server.close()

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                socks = [self.server] + [s for p in self.pairs if not p[4] for s in p[:2] if s is not None]
            ready, _w, _x = select.select(socks, [], [], 0.02)
            for s in ready:
                if s is self.server:
                    client, _ = self.server.accept()
                    upstream = None
                    if not self.block_new:
                        upstream = socket.create_connection(('127.0.0.1', self.target_port))
                    with self._lock:
                        self.pairs.append([client, upstream, False, 0, False])
                    continue
                with self._lock:
                    pair = next(p for p in self.pairs if s in p[:2])
                if pair[2] or pair[1] is None:
                    if s is pair[0]:
                        self._read_client(pair, forward=False)
                    continue
                if s is pair[0]:
                    self._read_client(pair, forward=True)
                else:
                    try:
                        data = s.recv(65536)
                    except OSError:
                        data = b''
                    if data:
                        try:
                            pair[0].sendall(data)
                        except OSError:
                            pass

    def _read_client(self, pair, forward):
        try:
            data = pair[0].recv(65536)
        except OSError:
            data = b''
        if not data:
            pair[4] = True
            return
        if not pair[2] or pair[1] is None:
            pair[3] += len(data)
        if forward and pair[1] is not None:
            pair[1].sendall(data)


class TcpSideConnectTests(LinkCase):
    def rig(self, **settings):
        from robot.link import LinkState
        robot = self.robot('--quiet', listen='tcp:127.0.0.1:0')
        forwarder = FreezingForwarder(robot.port)
        self.addCleanup(forwarder.close)
        link, rec = self.open_link('tcp_client', '127.0.0.1', forwarder.port, **settings)
        self.wait_state(link, LinkState.CONNECTED)
        return robot, forwarder, link, rec

    def test_a_new_connection_takes_over_a_silent_one(self):
        from robot.link import LinkState
        _robot, forwarder, link, rec = self.rig()
        states = []
        link.subscribe('state', lambda old, new, status: states.append(new))
        t0 = time.perf_counter()
        forwarder.freeze_existing()
        self.assertTrue(wait_for(lambda: link.status().connects >= 2 and link.state == LinkState.CONNECTED, 6))
        took = time.perf_counter() - t0
        self.assertLess(took, 2.0 + 1.0 + 1.0, 'side connect after silence + one attempt + the first message')
        self.assertNotIn(LinkState.LOST, states)
        self.assertTrue(wait_for(lambda: forwarder.pairs[0][4], 2), 'the silent connection is closed')
        # exactly one socket: nothing more goes into the old connection, commands go into the new one
        sent_old = forwarder.pairs[0][3]
        time.sleep(0.5)
        self.assertEqual(forwarder.pairs[0][3], sent_old)

    def test_the_old_connection_coming_back_first_is_kept(self):
        from robot.link import LinkState
        _robot, forwarder, link, rec = self.rig()
        forwarder.block_new = True
        forwarder.freeze_existing()
        self.assertTrue(wait_for(lambda: len(forwarder.pairs) >= 2, 4), 'a side connection is tried')
        forwarder.freeze_existing(False)
        self.assertTrue(wait_for(lambda: all(p[4] for p in forwarder.pairs[1:]), 3), 'the side ones are closed')
        self.assertEqual(link.status().connects, 1)
        self.assertEqual(sum(p[3] for p in forwarder.pairs[1:]), 0, 'a side connection sent something')
        self.assertTrue(wait_for(lambda: link.state == LinkState.CONNECTED, 3))

    def test_off_keeps_the_old_way(self):
        _robot, forwarder, link, rec = self.rig(tcp_side_connect_s=0.0)
        forwarder.freeze_existing()
        time.sleep(3.0)
        self.assertEqual(len(forwarder.pairs), 1)

    def test_the_setting(self):
        from robot.settings import LINK_TOOLTIPS, LinkSettings
        self.assertEqual(LinkSettings().tcp_side_connect_s, 2.0)
        for bad in (-0.1, 61):
            with self.assertRaises(ValueError):
                LinkSettings(tcp_side_connect_s=bad).validate()
        LinkSettings(tcp_side_connect_s=0).validate()
        self.assertTrue(LINK_TOOLTIPS['tcp_side_connect_s'].startswith('NEW.'))
        self.assertIn('(за замовчуванням)', LINK_TOOLTIPS['tcp_side_connect_s'])
        from tools import teleop
        self.assertEqual(teleop.parse_args(['tcp:127.0.0.1:5760', '--tcp-side-connect', '0']).tcp_side_connect, 0.0)


class RelayNewestWinsTests(LinkCase):
    """The bench relay can model a robot TCP server that takes a new connection in place of the old one."""

    def test_a_new_connection_replaces_the_old_one(self):
        from tools.sim.lossy_relay import LossyRelay, parse_args
        robot = self.robot('--quiet', listen='tcp:127.0.0.1:0')
        relay = LossyRelay(parse_args(['--listen', 'tcp:127.0.0.1:0', '--target', 'tcp:127.0.0.1:{}'.format(robot.port),
                                       '--quiet', '--newest-wins']))
        thread = threading.Thread(target=relay.run, kwargs={'status': lambda line: None}, daemon=True)
        thread.start()
        self.addCleanup(relay.close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(relay.stop)
        old = socket.create_connection(('127.0.0.1', relay.port))
        self.addCleanup(old.close)
        old.settimeout(3)
        self.assertTrue(old.recv(1))                          # telemetry flows on the old one
        new = socket.create_connection(('127.0.0.1', relay.port))
        self.addCleanup(new.close)
        new.settimeout(3)
        self.assertTrue(new.recv(1))                          # and then on the new one
        old.settimeout(0.5)
        deadline = time.perf_counter() + 3
        closed = False
        while time.perf_counter() < deadline and not closed:
            try:
                closed = old.recv(65536) == b''
            except socket.timeout:
                pass
            except OSError:
                closed = True
        self.assertTrue(closed, 'the old connection was not replaced')
