"""S12 F: two short regression checks of the recovery after a 3 s outage (margins wide enough for a busy PC).

Control: the first stick command reaches the robot < 1.5 s after the link is back (measured on the bench: UDP
0.11-0.14 s p50; TCP 1.8 s p50 behind the model's retransmission, here on loopback no retransmission wait).
Video: PyAV over TCP shows a fresh picture < 4 s after a 3 s cut of the bench link (measured 1.9-2.1 s)."""
import os
import subprocess
import sys
import threading
import time

from tests import WatchdogTestCase
from tests.test_robot_link import LinkCase, wait_for

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ControlRecoveryTests(LinkCase):
    def recovery(self, transport, listen):
        from robot.link import LinkState
        from robot.mavlink_v2 import mavlink
        robot = self.robot(listen=listen)
        link, _rec = self.open_link(transport, '127.0.0.1', robot.port)
        self.wait_state(link, LinkState.CONNECTED)
        stop = threading.Event()

        def drive():
            while not stop.is_set():
                link.send(mavlink.MAVLink_manual_control_message(1, 0, 0, 500, 0, 0))
                time.sleep(0.04)
        thread = threading.Thread(target=drive, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(stop.set)
        self.assertTrue(wait_for(lambda: robot.last_manual is not None, 3))
        robot.outage(3.0)
        back = time.perf_counter() + 3.0
        time.sleep(3.0)
        self.assertTrue(wait_for(lambda: robot.last_manual is not None and robot.last_manual > back, 5))
        return robot.last_manual - back

    def test_udp_control_is_back_within_1_5_s(self):
        self.assertLess(self.recovery('udp_client', 'udp:127.0.0.1:0'), 1.5)

    def test_tcp_control_is_back_within_1_5_s(self):
        self.assertLess(self.recovery('tcp_client', 'tcp:127.0.0.1:0'), 1.5)


class VideoRecoveryTests(WatchdogTestCase):
    def test_pyav_tcp_picture_is_back_within_4_s_after_a_3_s_cut(self):
        import importlib.util
        from pathlib import Path
        import tempfile
        mediamtx = os.path.join(ROOT, '.bench', 'mediamtx', 'mediamtx.exe')
        if not (os.path.isfile(mediamtx) and importlib.util.find_spec('av')):
            self.skipTest('needs .bench/mediamtx and PyAV')
        from tools.sim import bench_camera
        from tools import video_link_check
        work = Path(tempfile.mkdtemp())
        server = bench_camera.start_mediamtx(mediamtx, 8774, 8792, 8720, work / 'mediamtx')
        self.addCleanup(lambda: (server.kill(), server.wait(5)))
        time.sleep(1.0)
        camera = bench_camera.Camera('weak', bench_camera.PROFILES['weak'], 8774, seconds=40)
        camera.start()
        self.addCleanup(lambda: (camera.stop_event.set(), camera.join(10)))
        time.sleep(2.0)
        cut_at = time.time() + 9.0                      # starlink-recovery seed 3: a 3 s cut 20 s after its start
        proxy = subprocess.Popen(
            [sys.executable, '-m', 'tools.sim.rtsp_impair_proxy', '--upstream', 'rtsp://127.0.0.1:8774',
             '--listen', '8874', '--profile', 'starlink-recovery', '--seed', '3', '--trace-start',
             '{:.3f}'.format(cut_at - 20.0)], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proxy.kill(), proxy.wait(5)))
        time.sleep(1.0)
        video_link_check.TIMELINE = {'frames': [], 'reopens': []}
        self.addCleanup(setattr, video_link_check, 'TIMELINE', None)
        video_link_check.run_app('rtsp://127.0.0.1:8874/weak', 'tcp', 'pyav', 16.0, say=lambda text: None,
                                 settings=video_link_check.default_settings())
        back = cut_at + 3.0
        fresh = [wall for wall, delay, _smeared in video_link_check.TIMELINE['frames']
                 if wall > back and delay is not None and delay < 1000]
        before = [wall for wall, _d, _s in video_link_check.TIMELINE['frames'] if wall < cut_at]
        self.assertTrue(before, 'no picture before the cut')
        self.assertTrue(fresh, 'no fresh picture after the cut')
        self.assertLess(fresh[0] - back, 4.0)
