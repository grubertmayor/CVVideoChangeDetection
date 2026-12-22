import socket
import tempfile

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tests.test_robot_link import free_port
from robot.autodetect import detect, detection_words
from robot.settings import LinkSettings, AutodetectSettings


class DetectionTests(WatchdogTestCase):
    def test_slow_server(self):
        robot = start_robot('--delay-ms', '400', '--rate', 'HEARTBEAT=2')
        self.addCleanup(robot.stop)
        result = detect(['127.0.0.1', str(robot.port)])
        print('slow UDP {:.3f}s, RTT {}, peer {}'.format(result.elapsed_s, result.chosen.rtt_s, robot.transport.peer))
        self.assertTrue(result.found)
        self.assertEqual(robot.transport.peer[1], 14550)
        self.assertGreaterEqual(result.elapsed_s, LinkSettings.lost_after_s)
        self.assertLess(result.elapsed_s, AutodetectSettings.timeout_s + 0.2)

    def test_ports_and_default(self):
        self.assertEqual(detection_words([]), ('network', '', 14550))
        port = free_port()
        robot = start_robot('--push', 'udp:127.0.0.1:{}'.format(port), listen=None)
        self.addCleanup(robot.stop)
        result = detect([str(port)], listen_ports=())
        self.assertTrue(result.found, result.table())
        self.assertEqual(result.settings().local_port, port)
        self.assertEqual(result.settings().host, '')

    def test_redetect_preserves_explicit_local_port(self):
        from robot.robot_profiles import ProfileStore
        from tools import robot_profile
        robot = start_robot()
        self.addCleanup(robot.stop)
        local = free_port()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        def run(*args):
            code = robot_profile.main(['--mapping-dir', folder, *args], say=lambda line: None, ask=lambda q: 'так')
            self.assertEqual(code, 0)
        run('add', 'local', 'udp', str(local), '127.0.0.1', str(robot.port))
        run('detect', 'local')
        self.assertEqual(robot.transport.peer[1], local)
        self.assertEqual(ProfileStore(folder).get('local').local_port, local)

    def test_udp_wins_even_with_early_tcp(self):
        tcp = start_robot(listen='tcp:127.0.0.1:0')
        self.addCleanup(tcp.stop)
        udp = start_robot(listen='udp:127.0.0.1:{}'.format(tcp.port))
        self.addCleanup(udp.stop)
        result = detect(['127.0.0.1', str(tcp.port)], settings=AutodetectSettings(settle_s=0))
        self.assertEqual({p.method for p in result.probes if p.ok}, {'tcp_client', 'udp'})
        self.assertEqual(result.settings().transport, 'udp')

    def test_busy_local_keeps_tcp_and_never_probes_from_a_substitute(self):
        tcp = start_robot(listen='tcp:127.0.0.1:0')
        self.addCleanup(tcp.stop)
        udp = start_robot(listen='udp:127.0.0.1:{}'.format(tcp.port))
        self.addCleanup(udp.stop)
        extra = free_port()
        push = start_robot('--push', 'udp:127.0.0.1:{}'.format(extra), listen=None)
        self.addCleanup(push.stop)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
            holder.bind(('127.0.0.1', 0))
            result = detect(['127.0.0.1', str(tcp.port)], local_port=holder.getsockname()[1],
                            listen_ports=(extra,))
            self.assertEqual(result.settings().transport, 'tcp_client')
            self.assertIn('python', ' '.join(result.table()).lower())
            self.assertIsNone(udp.transport.peer)
