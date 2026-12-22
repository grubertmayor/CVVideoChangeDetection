"""S1.4: tools/mav_probe.py, the console view of robot.link, against the in-process fake_robot."""
import socket
import threading
import time
import unittest

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot


def free_port(kind=socket.SOCK_DGRAM):
    with socket.socket(socket.AF_INET, kind) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class ProbeTest(WatchdogTestCase):
    def run_probe(self, *argv):
        from tools import mav_probe
        lines = []
        code = mav_probe.main(list(argv), out=lines.append)
        return code, '\n'.join(lines)

    def test_connected_whole_run(self):
        robot = start_robot()
        self.addCleanup(robot.stop)
        code, text = self.run_probe('udp_client', '127.0.0.1', str(robot.port), '--seconds', '6.2')
        self.assertEqual(code, 0, text)
        for needle in ('vehicle found', 'MAV_AUTOPILOT_GENERIC (profile Generic)', 'MAV_TYPE_GROUND_ROVER',
                       'sysid/compid  1/1', 'state CONNECTING -> WAITING_HEARTBEAT',
                       'state WAITING_HEARTBEAT -> CONNECTED', '== Link summary', 'vehicle loss (seq gaps)',
                       'RTT (TIMESYNC)', 'BAD_DATA', 'Other sources: none', 'Result: connected for the whole run'):
            self.assertIn(needle, text)
        status_lines = [ln for ln in text.splitlines() if 'HB age' in ln and 'loss10s' in ln]
        self.assertGreaterEqual(len(status_lines), 3)
        self.assertIn('mode MANUAL', status_lines[-1])
        self.assertIn('armed no', status_lines[-1])
        self.assertIn('0.0%', status_lines[-1])

    def test_pymavlink_strings_tcp(self):
        robot = start_robot(listen='tcp:127.0.0.1:0')
        self.addCleanup(robot.stop)
        code, text = self.run_probe('tcp:127.0.0.1:{}'.format(robot.port), '--seconds', '1.5')
        self.assertEqual(code, 0, text)
        self.assertRegex(text, r'transport +tcp_client 127\.0\.\*\.\* \*\*\*\*')      # S6.10.2: masked

    def test_udp_listen(self):
        port = free_port()
        threading.Timer(0.3, lambda: self.addCleanup(
            start_robot('--push', 'udp:127.0.0.1:{}'.format(port), listen=None).stop)).start()
        code, text = self.run_probe('udp_listen', '127.0.0.1', str(port), '--seconds', '2')
        self.assertEqual(code, 0, text)

    def test_never_connected(self):
        code, text = self.run_probe('udp_client', '127.0.0.1', str(free_port()), '--seconds', '1.2')
        self.assertEqual(code, 2)
        self.assertIn('Result: never connected', text)

    def test_lost_at_some_point(self):
        robot = start_robot()
        port = robot.port
        threading.Timer(4.0, robot.stop).start()  # Three seconds of passive UDP discovery first.
        code, text = self.run_probe('udp_client', '127.0.0.1', str(port), '--seconds', '8')
        self.assertEqual(code, 3, text)
        self.assertIn('-> DEGRADED', text)
        self.assertIn('-> LOST', text)
        self.assertIn('Result: connected, but the link was lost at some point', text)
        self.assertIn('HINT:', text)

    def test_tcp_killed_robot_shows_lost_reconnecting_and_stale_values(self):
        # S2.1: the user saw 42 s of "CONNECTING ... RTT 2 ms  rx 25 msg/s  armed no  mode MANUAL"
        robot = start_robot(listen='tcp:127.0.0.1:0')
        threading.Timer(1.5, robot.stop).start()
        code, text = self.run_probe('tcp_client', '127.0.0.1', str(robot.port), '--seconds', '6.2')
        self.assertEqual(code, 3, text)
        self.assertIn('CONNECTED -> DEGRADED', text)
        self.assertIn('DEGRADED -> LOST', text)
        self.assertNotIn('-> CONNECTING', text.split('CONNECTED -> DEGRADED')[1])
        last = [line for line in text.splitlines() if 'HB age' in line][-1]
        self.assertRegex(last, r'LOST \(reconnecting, attempt \d+\)')
        self.assertRegex(last, r'RTT +n/a')
        self.assertRegex(last, r'rx +0 msg/s')
        self.assertRegex(last, r'armed no\? \(\d+ s ago\)')
        self.assertRegex(last, r'mode MANUAL\? \(\d+ s ago\)')
        self.assertIn('Result: connected, but the link was lost at some point', text)

    def test_bad_arguments(self):
        for argv in ([], ['serial', 'COM3', '12'], ['udp_client', 'h'], ['tcp:host:port']):     # S9.1: serial is a transport
            with self.subTest(argv=argv):
                code, _text = self.run_probe(*argv)
                self.assertEqual(code, 6)

    def test_credentials_are_never_printed(self):
        from tools import mav_probe
        self.assertEqual(mav_probe.redact('user:secret@10.0.0.5:14550'), '***@10.0.0.5:14550')
        self.assertEqual(mav_probe.redact('tskey-auth-abc123-XYZ'), 'tskey-***')
        self.assertEqual(mav_probe.redact('http://x/?token=abc&y=1'), 'http://x/?token=***&y=1')
        code, text = self.run_probe('udp_client', 'admin:hunter2@127.0.0.1', '9', '--seconds', '0.5')
        self.assertNotIn('hunter2', text)
        self.assertNotIn('admin', text)


if __name__ == '__main__':
    unittest.main()


class BadDataSummaryTest(WatchdogTestCase):
    """S6.7.6: the summary names the last BAD_DATA reason, its source and the likely causes."""

    def test_line(self):
        import functools
        from robot.link import LinkState
        from robot.link import LinkStatus as _Status
        from tools import mav_probe
        LinkStatus = functools.partial(_Status, LinkState.CONNECTED, 1.0, 'udp_client', '127.0.0.1:14550')
        none = mav_probe.bad_data_line(LinkStatus())
        self.assertEqual(none, 'BAD_DATA summary: none')
        line = mav_probe.bad_data_line(LinkStatus(bad_data=7, bad_data_reason='invalid MAVLink CRC in msgID 30 0x1 '
                                                  'should be 0x2', bad_data_source='100.64.0.218:14550'))
        self.assertIn('7 from 100.64.0.218:14550, last: invalid MAVLink CRC in msgID 30', line)
        self.assertIn('likely: ', line)
        self.assertIn('MAVLink dialect', mav_probe.bad_data_line(LinkStatus(
            bad_data=1, bad_data_reason='invalid MAVLink CRC in msgID 30', bad_data_source='x:1')))
        self.assertIn('two programs', mav_probe.bad_data_line(LinkStatus(
            bad_data=1, bad_data_reason='invalid MAVLink prefix', bad_data_source='x:1')))
        self.assertIn('signing', mav_probe.bad_data_line(LinkStatus(
            bad_data=1, bad_data_reason='Invalid signature', bad_data_source='x:1')))
