"""S6.10.8: the 1 ms Windows timer while teleop runs (robot.win_timer); the send rate under Python load."""
import sys
import threading
import time
import unittest
from unittest import mock

from tests import WatchdogTestCase


class FakeWinmm:
    def __init__(self, result=0):
        self.calls = []
        self.result = result

    def timeBeginPeriod(self, ms):
        self.calls.append(('begin', ms))
        return self.result

    def timeEndPeriod(self, ms):
        self.calls.append(('end', ms))
        return 0


class WinTimerTest(WatchdogTestCase):
    def setUp(self):
        from robot import win_timer
        self.wt = win_timer
        self.fake = FakeWinmm()
        for patcher in (mock.patch.object(win_timer, '_dll', lambda: self.fake),
                        mock.patch.object(win_timer.sys, 'platform', 'win32'),
                        mock.patch.object(win_timer, '_users', 0)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_counted_begin_and_end(self):
        self.assertTrue(self.wt.acquire())
        self.assertTrue(self.wt.acquire())
        self.wt.release()
        self.assertEqual(self.fake.calls, [('begin', 1)])          # still one user
        self.wt.release()
        self.wt.release()                                          # one too many: nothing
        self.assertEqual(self.fake.calls, [('begin', 1), ('end', 1)])

    def test_refused_or_missing(self):
        self.fake.result = 97                                     # TIMERR_NOCANDO
        with self.assertLogs('robot.win_timer', 'WARNING'):
            self.assertFalse(self.wt.acquire())
        self.wt.release()
        self.assertEqual(self.fake.calls, [('begin', 1)])          # never ended what never began
        with mock.patch.object(self.wt, '_dll', side_effect=OSError('no winmm')), \
                self.assertLogs('robot.win_timer', 'WARNING'):
            self.assertFalse(self.wt.acquire())

    def test_other_platforms_do_nothing(self):
        with mock.patch.object(self.wt.sys, 'platform', 'linux'):
            self.assertFalse(self.wt.acquire())
            self.wt.release()
        self.assertEqual(self.fake.calls, [])

    def test_teleop_start_and_close(self):
        from tests.test_teleop_e2e import Rig
        rig = Rig(self)
        self.assertEqual(self.fake.calls, [('begin', 1)])
        rig.teleop.close()
        rig.teleop.close()                                         # twice: ended once
        self.assertEqual(self.fake.calls, [('begin', 1), ('end', 1)])


@unittest.skipUnless(sys.platform == 'win32', 'Windows timer resolution')
class RateUnderLoadTest(WatchdogTestCase):
    def test_25_hz_with_a_python_thread_busy(self):
        """robot1's 21-22 Hz: other Python threads in the process; 15.6 Hz here before S6.10.8."""
        from tests.test_teleop_e2e import Rig
        stop = threading.Event()

        def busy():
            x = 0
            while not stop.is_set():
                for i in range(2000):
                    x += i * i
        rig = Rig(self, control_rate_hz=25.0)     # pinned: the timer, not the default rate (S12 T2 made it 40)
        thread = threading.Thread(target=busy, daemon=True)
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(2)))
        time.sleep(1.0)
        n0, t0 = rig.robot.rx_counts.get('MANUAL_CONTROL', 0), time.perf_counter()
        time.sleep(8.0)
        rate = (rig.robot.rx_counts.get('MANUAL_CONTROL', 0) - n0) / (time.perf_counter() - t0)
        print('\nteleop 8 s with a busy Python thread: {:.1f}/s, p95 {:.1f} ms'.format(
            rate, rig.teleop.status().interval_p95_s * 1e3))
        self.assertGreater(rate, 22.5)
