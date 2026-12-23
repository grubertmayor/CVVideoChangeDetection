"""S12 U1: PyAV over UDP keeps the picture moving and shows damage; only a frame known to be ruined as a whole
(its key frame missing or mostly lost) may be hidden, and only with the setting on. TCP keeps holding."""
import logging
import threading

import numpy as np

from tests import WatchdogTestCase
from tests.test_pyav_capture import FakeContainer, FakePacket


class Packet(FakePacket):
    """FFmpeg logs RTP loss while it demuxes (before the packet comes out); ``rtp_missed`` does that here."""

    def __init__(self, n, key, rtp_missed=0, size=None, **kw):
        super().__init__(n, key, **kw)
        self.rtp_missed = rtp_missed
        if size is not None:
            self.size = size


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
        hidden = []
        cap.frame_sink = lambda frame, hide: hidden.append(frame) if hide else None

        def stop():
            cap._stop.set()
            container.closed = True
            container.gate.release()
            cap.release()
        self.addCleanup(stop)
        return cap, container, hidden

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

    @staticmethod
    def gop(start, length=10, key_size=14000, missed_at=None, missed=0):
        """One GOP: a key frame of key_size bytes (10 RTP packets) and P frames; ``missed`` RTP packets lost
        just before packet number ``missed_at``."""
        return [Packet(n, n == start, size=key_size if n == start else 1400,
                       rtp_missed=missed if n == missed_at else 0)
                for n in range(start, start + length)]

    def test_damage_is_shown_and_marked_until_a_clean_key_frame(self):
        packets = [Packet(1, True), Packet(2, False), Packet(3, False, rtp_missed=1), Packet(4, False),
                   Packet(5, True, log='error while decoding MB 3 4, bytestream -5'), Packet(6, False),
                   Packet(7, True), Packet(8, False)]
        cap, container, hidden = self.open(packets)
        got = self.run_all(cap, container, len(packets))
        self.assertEqual(got, [(1, False), (2, False), (3, True), (4, True), (5, True), (6, True),
                               (7, False), (8, False)])
        self.assertEqual(cap.state()[1], '')
        self.assertEqual(hidden, [])

    def test_the_corner_text_says_loss_without_waiting_for_a_key_frame(self):
        cap, container, _ = self.open([Packet(1, True), Packet(2, False, rtp_missed=2)])
        self.run_all(cap, container, 2)
        self.assertEqual(cap.state(), ('loss', 'втрата пакетів'))

    def test_a_key_frame_that_lost_most_of_its_packets_hides_until_the_next_whole_one(self):
        packets = self.gop(1) + self.gop(11, missed_at=11, missed=8, key_size=2800) + self.gop(21)
        cap, container, hidden = self.open(packets, hide_ruined=True)
        got = self.run_all(cap, container, len(packets))
        self.assertEqual(got[:10], [(n, False) for n in range(1, 11)])
        self.assertEqual(got[10:20], [None] * 10)
        self.assertEqual(got[20], (21, False))
        self.assertEqual(len(hidden), 10)
        self.assertEqual(cap.stats()['ruined_keys'], 1)

    def test_with_the_setting_off_the_same_stream_is_shown_as_it_is(self):
        packets = self.gop(1) + self.gop(11, missed_at=11, missed=8, key_size=2800) + self.gop(21)
        cap, container, hidden = self.open(packets)
        got = self.run_all(cap, container, len(packets))
        self.assertEqual([g[0] for g in got], list(range(1, 31)))
        self.assertTrue(all(damaged for _, damaged in got[10:20]))
        self.assertEqual(hidden, [])

    def test_a_lightly_damaged_frame_is_never_hidden(self):
        # one RTP packet of a P frame lost, the key frame whole: shown (marked), never hidden
        packets = self.gop(1) + self.gop(11, missed_at=14, missed=1) + self.gop(21)
        cap, container, hidden = self.open(packets, hide_ruined=True)
        got = self.run_all(cap, container, len(packets))
        self.assertNotIn(None, got)
        self.assertEqual(hidden, [])
        self.assertEqual([d for _, d in got[13:20]], [True] * 7)

    def test_a_small_key_frame_alone_is_not_ruin(self):
        # a plain wall: a key frame of two RTP packets, one lost: half, not most
        packets = self.gop(1) + self.gop(11, missed_at=11, missed=1, key_size=2800) + self.gop(21)
        cap, container, hidden = self.open(packets, hide_ruined=True)
        self.assertNotIn(None, self.run_all(cap, container, len(packets)))
        self.assertEqual(hidden, [])

    def test_a_missing_key_frame_hides_once_it_is_overdue(self):
        # GOP 10 (learnt from two GOPs); the key frame of the fourth GOP never comes (its 10 packets lost)
        lost_key = [Packet(n, False, size=1400, rtp_missed=10 if n == 32 else 0) for n in range(32, 41)]
        packets = self.gop(1) + self.gop(11) + self.gop(21) + lost_key + self.gop(41)
        cap, container, hidden = self.open(packets, hide_ruined=True)
        got = self.run_all(cap, container, len(packets))
        self.assertEqual(got[:30], [(n, False) for n in range(1, 31)])
        # 9 frames between key frames; more than 9 + 2 since the last one: overdue
        self.assertEqual(got[30:32], [(32, True), (33, True)])                  # not overdue yet: shown, marked
        self.assertEqual(got[32:39], [None] * 7)                                # overdue: hidden
        self.assertEqual(len(hidden), 7)
        self.assertEqual(got[39], (41, False))
        self.assertEqual(cap.stats()['missing_keys'], 1)

    def test_tcp_still_holds_damaged_frames(self):
        packets = [Packet(1, True), Packet(2, False, rtp_missed=1), Packet(3, True)]
        cap, container, _ = self.open(packets, transport='tcp')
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
        self.assertEqual(video_clock.damaged_share(video_clock.render_scene(160, 320, 180), 160), 0.0)

    def test_a_hidden_frame_is_judged_against_the_scene_it_should_show(self):
        import types
        from tools import video_clock
        from tools.video_link_check import HiddenJudge
        judge = HiddenJudge()
        judge.fps = 15.0

        def frame(index, image):
            return types.SimpleNamespace(pts=index * 6000, time_base=1 / 90000,
                                         to_ndarray=lambda format: image)
        good = video_clock.render_frame(10, 320, 180, 1000)
        judge(frame(10, good), False)                                     # shown, anchors pts -> index
        judge(frame(11, video_clock.render_frame(11, 320, 180, 1066)), True)    # hidden although clean
        grey = np.full_like(good, 128)
        judge(frame(12, grey), True)                                      # ruined: no code, index from pts
        summary = judge.summary()
        self.assertEqual((summary['hidden'], summary['good'], summary['heavy'], summary['unknown']), (2, 1, 1, 0))
