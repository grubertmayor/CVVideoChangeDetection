"""S12 B6: TCP control reconnect without long pauses.

The backoff cap was 5 s, so after a long outage the next attempt could start 5 s late. The cap is about 1 s now
[ПРИПУЩЕННЯ] (R2 / T2 refine it); a robot switched off for long must still not fill the journal or load the PC."""
import socket
import time

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tests.test_robot_link import free_port, wait_for


def process_is_quiet(seconds=0.5, share=0.2):
    cpu = time.process_time()
    time.sleep(seconds)
    return time.process_time() - cpu < share * seconds


class TcpReconnectTests(WatchdogTestCase):
    def test_a_robot_that_comes_back_after_long_is_reached_within_about_a_second(self):
        from robot.journal import Journal
        from robot.link import MavLink
        from robot.settings import LinkSettings
        port = free_port(socket.SOCK_STREAM)
        first = start_robot(listen='tcp:127.0.0.1:{}'.format(port))
        link = MavLink(LinkSettings(transport='tcp_client', host='127.0.0.1', port=port)).start()
        self.addCleanup(link.close)
        journal = Journal(link)
        self.addCleanup(journal.close)
        self.assertTrue(wait_for(lambda: link.status().target is not None, 5))
        # importing OpenCV keeps the process busy for about 3 s more; that is not the work of the link
        self.assertTrue(wait_for(process_is_quiet, 20), 'the process never became quiet')
        first.stop()                                           # the robot is switched off
        cpu0, t0 = time.process_time(), time.perf_counter()
        time.sleep(12.0)                                       # switched off: every attempt refused
        cpu = time.process_time() - cpu0
        status = link.status()
        attempts = status.reconnect_attempts
        lines = [e for e in journal.entries() if e.text.startswith('Повторне підключення')]
        robot = start_robot(listen='tcp:127.0.0.1:{}'.format(port))
        self.addCleanup(robot.stop)
        up = time.perf_counter()
        self.assertTrue(wait_for(lambda: link.status().connects >= 2, 5))
        reached = time.perf_counter() - up
        print('robot off 12 s: {} attempts, {} journal lines, CPU {:.2f} s; reached {:.2f} s after it came up'.format(
            attempts, len(lines), cpu, reached))
        self.assertLess(reached, 1.5)                          # was up to 5 s (the backoff cap)
        self.assertLessEqual(len(lines), 4)                    # 3 one by one, then one per 30 s
        self.assertLess(cpu / (time.perf_counter() - t0), 0.05)
