"""tools/path_mtu_check.py: the largest unfragmented packet to a camera / robot (S7 V1)."""
import subprocess

from tests import WatchdogTestCase

WIN_OK = ('Pinging 10.0.0.5 with 1352 bytes of data:\r\nReply from 10.0.0.5: bytes=1352 time=31ms TTL=63\r\n')
WIN_FRAG = ('Pinging 10.0.0.5 with 1400 bytes of data:\r\nPacket needs to be fragmented but DF set.\r\n')
WIN_UA_OK = ('Обмін пакетами з 10.0.0.5 за 1352 байтів даних:\r\nВідповідь від 10.0.0.5: число байтів=1352 '
             'час=31мс TTL=63\r\n')
LINUX_OK = 'PING 10.0.0.5 (10.0.0.5) 1352(1380) bytes of data.\n1360 bytes from 10.0.0.5: icmp_seq=1 ttl=63 time=31 ms\n'
LINUX_FRAG = 'ping: local error: message too long, mtu=1380\n'


def fake_runner(path_mtu, reachable=True, lose_first=0):
    """A ping runner for a path whose MTU is `path_mtu` (payload + 28 must fit)."""
    calls = []

    def run(command, timeout):
        size = int(command[command.index('-l') + 1] if '-l' in command else command[command.index('-s') + 1])
        calls.append(size)
        if not reachable or len(calls) <= lose_first:
            return subprocess.CompletedProcess(command, 1, 'Request timed out.\r\n', '')
        if size + 28 <= path_mtu:
            return subprocess.CompletedProcess(command, 0, WIN_OK.replace('1352', str(size)), '')
        return subprocess.CompletedProcess(command, 1, WIN_FRAG, '')
    run.calls = calls
    return run


class ParseTest(WatchdogTestCase):
    def test_a_reply_is_a_ttl_line_in_any_language(self):
        from tools.path_mtu_check import reply_ok
        self.assertTrue(reply_ok(WIN_OK))
        self.assertTrue(reply_ok(WIN_UA_OK))
        self.assertTrue(reply_ok(LINUX_OK))
        self.assertFalse(reply_ok(WIN_FRAG))
        self.assertFalse(reply_ok(LINUX_FRAG))
        self.assertFalse(reply_ok('Request timed out.'))

    def test_commands_set_dont_fragment(self):
        from tools.path_mtu_check import ping_command
        self.assertEqual(ping_command('10.0.0.5', 1352, 'win32'), ['ping', '-n', '1', '-w', '1500', '-f', '-l', '1352',
                                                                   '10.0.0.5'])
        self.assertEqual(ping_command('10.0.0.5', 1352, 'linux'), ['ping', '-c', '1', '-W', '2', '-M', 'do', '-s',
                                                                   '1352', '10.0.0.5'])


class SearchTest(WatchdogTestCase):
    def test_finds_the_path_mtu(self):
        from tools.path_mtu_check import measure
        for mtu in (1500, 1420, 1380, 1280, 576):
            result = measure('10.0.0.5', runner=fake_runner(mtu), platform='win32')
            self.assertEqual(result.mtu, mtu, mtu)

    def test_a_lost_reply_is_retried(self):
        from tools.path_mtu_check import measure
        result = measure('10.0.0.5', runner=fake_runner(1380, lose_first=2), platform='win32')
        self.assertEqual(result.mtu, 1380)

    def test_no_ping_at_all_is_not_an_mtu(self):
        from tools.path_mtu_check import measure
        result = measure('10.0.0.5', runner=fake_runner(1500, reachable=False), platform='win32')
        self.assertIsNone(result.mtu)
        self.assertIn('ping', result.text().lower())

    def test_advice_names_mtu_mss_and_the_guide(self):
        from tools.path_mtu_check import measure
        text = measure('10.0.0.5', runner=fake_runner(1380), platform='win32').text()
        self.assertIn('MTU шляху 1380', text)
        self.assertIn('MTU камери ≤ 1380', text)
        self.assertIn('MSS clamping', text)
        self.assertIn('docs/weak_link_setup.md', text)
        self.assertIn('розділ 2', text)
        full = measure('10.0.0.5', runner=fake_runner(1500), platform='win32').text()
        self.assertIn('MTU шляху 1500', full)
        self.assertNotIn('MSS clamping', full)


class TargetsTest(WatchdogTestCase):
    def test_a_camera_url_gives_its_host_and_masked_name(self):
        from robot import privacy
        from tools.path_mtu_check import target_host
        self.addCleanup(privacy.reset)
        host, name = target_host('rtsp://admin:pw@192.168.1.64:554/profile2')
        self.assertEqual(host, '192.168.1.64')
        self.assertNotIn('192.168.1.64', name)
        self.assertNotIn('pw', name)
        self.assertEqual(target_host('10.1.2.3')[0], '10.1.2.3')


class MissingPingTest(WatchdogTestCase):
    def test_no_ping_is_no_reply_not_a_traceback(self):
        from tools.path_mtu_check import run_ping
        done = run_ping(['no-such-ping-binary-s7'], 2)
        self.assertEqual(done.returncode, 1)
        self.assertIn('ping недоступний', done.stderr)
