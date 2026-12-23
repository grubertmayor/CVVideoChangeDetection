"""S12 U1: PyAV over UDP keeps the picture moving and shows damage (marked: the detector skips those frames); TCP
keeps holding. Hiding frames ruined as a whole was tried and removed: on the bench it hid good frames."""
import logging
import threading

import numpy as np

from tests import WatchdogTestCase
from tests.test_pyav_capture import FakeContainer, FakePacket


class Packet(FakePacket):
    """FFmpeg logs RTP loss while it demuxes (before the packet comes out); ``rtp_missed`` does that here."""

    def __init__(self, n, key, rtp_missed=0, **kw):
        super().__init__(n, key, **kw)
        self.rtp_missed = rtp_missed


class Container(FakeContainer):
    def demux(self, _stream):
        for packet in self.packets:
            self.gate.acquire()
            if self.closed:
                return
            if packet.rtp_missed:
                logging.getLogger('libav').warning('RTP: missed %d packets', packet.rtp_missed)
            yield packet
        self.gate.acquire()


class UdpTest(WatchdogTestCase):
    def open(self, packets, transport='udp', **kw):
        from pyav_capture import PyAvRtspCapture
        container = Container(packets)
        container.streams.video[0].sample_aspect_ratio = None
        cap = PyAvRtspCapture('rtsp://cam/1', transport, opener=lambda *a: container, read_timeout_ms=200, **kw)

        def stop():
            cap._stop.set()
            container.closed = True
            container.gate.release()
            cap.release()
        self.addCleanup(stop)
        return cap, container

    def run_all(self, cap, container, count):
        got = []
        for _ in range(count):
            container.gate.release()
            if cap.grab():
                ok, image = cap.retrieve()
                got.append((int(image[0, 0, 0]), cap.frame_damaged()))
            else:
                got.append(None)
        return got

    def test_damage_is_shown_and_marked_until_a_clean_key_frame(self):
        packets = [Packet(1, True), Packet(2, False), Packet(3, False, rtp_missed=1), Packet(4, False),
                   Packet(5, True, log='error while decoding MB 3 4, bytestream -5'), Packet(6, False),
                   Packet(7, True), Packet(8, False)]
        cap, container = self.open(packets)
        got = self.run_all(cap, container, len(packets))
        self.assertEqual(got, [(1, False), (2, False), (3, True), (4, True), (5, True), (6, True),
                               (7, False), (8, False)])
        self.assertEqual(cap.state()[1], '')

    def test_the_corner_text_says_loss_without_waiting_for_a_key_frame(self):
        cap, container = self.open([Packet(1, True), Packet(2, False, rtp_missed=2)])
        self.run_all(cap, container, 2)
        self.assertEqual(cap.state(), ('loss', 'втрата пакетів'))

    def test_tcp_still_holds_damaged_frames(self):
        packets = [Packet(1, True), Packet(2, False, rtp_missed=1), Packet(3, True)]
        cap, container = self.open(packets, transport='tcp')
        self.assertEqual(self.run_all(cap, container, 3), [(1, False), None, (3, False)])


class DetectorSkipsDamagedFramesTests(WatchdogTestCase):
    def test_the_reader_passes_the_damage_flag(self):
        import app

        class Capture:
            def __init__(self):
                self.n = 0
                self.gate = threading.Semaphore(0)
                self.released = threading.Event()

            def grab(self):
                if not self.gate.acquire(timeout=0.05) or self.released.is_set():
                    return False
                self.n += 1
                return True

            def retrieve(self):
                return True, np.zeros((4, 4, 3), np.uint8)

            def frame_damaged(self):
                return self.n % 2 == 0

            def get(self, _prop):
                return 0.0

            def release(self):
                self.released.set()
        capture = Capture()
        reader = app.LatestFrameReader(capture)
        self.addCleanup(reader.stop)
        seen = []
        sequence = generation = 0
        for _ in range(4):
            capture.gate.release()
            while True:
                item = reader.read_latest_detailed(sequence, generation, 1.0)
                generation = item['generation']
                if item['ret']:
                    sequence = item['sequence']
                    seen.append(item['damaged'])
                    break
        self.assertEqual(seen, [False, True, False, True])


class BenchJudgeTests(WatchdogTestCase):
    def test_the_drive_scene_has_a_turn_a_wall_and_a_light_change(self):
        import os
        from tools import video_clock
        os.environ[video_clock.SCENE_ENV] = 'drive'
        self.addCleanup(os.environ.pop, video_clock.SCENE_ENV, None)
        wall = video_clock.render_scene(250, 320, 180)
        bright = video_clock.render_scene(320, 320, 180)
        normal = video_clock.render_scene(100, 320, 180)
        self.assertGreater((wall == 128).mean(), 0.5)
        self.assertGreater(float(bright.mean()), float(normal.mean()) + 40)
        # the turn pans 16 px a frame, driving 2
        turn = video_clock.render_scene(160, 320, 180)
        self.assertGreater(float(np.abs(turn.astype(int) - video_clock.render_scene(161, 320, 180)).mean()),
                           float(np.abs(normal.astype(int) - video_clock.render_scene(101, 320, 180)).mean()))
