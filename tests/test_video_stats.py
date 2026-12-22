"""video_stats.py: stream numbers from the stream itself (S7 N0)."""
import logging

from tests import WatchdogTestCase


class PacketStatsTest(WatchdogTestCase):
    def _stream(self, fps=25, gop=50, key_bytes=60_000, p_bytes=4_000, seconds=8.0, pts_lag=None):
        from video_stats import PacketStats
        stats = PacketStats(window_s=10.0)
        for i in range(int(fps * seconds)):
            pts = i / fps
            arrival = pts + 0.1 + (pts_lag(i) if pts_lag else 0.0)
            key = i % gop == 0
            stats.add(arrival, key_bytes if key else p_bytes, key, pts)
        return stats

    def test_gop_iframe_bitrate_and_fps(self):
        snap = self._stream().snapshot()
        self.assertAlmostEqual(snap['gop_s'], 2.0, places=3)
        self.assertEqual(snap['gop_frames'], 50)
        self.assertAlmostEqual(snap['iframe_kb'], 60_000 / 1024, places=3)
        self.assertEqual(snap['iframe_packets'], 43)
        self.assertAlmostEqual(snap['fps_in'], 25.0, delta=0.1)
        expected_kbps = (60_000 + 49 * 4_000) * 8 / 2.0 / 1000
        self.assertAlmostEqual(snap['bitrate_kbps'], expected_kbps, delta=expected_kbps * 0.05)
        self.assertFalse(snap['b_frames'])

    def test_delay_estimate_grows_with_a_backlog(self):
        stats = self._stream(pts_lag=lambda i: 0.0 if i < 100 else (i - 100) * 0.01)
        self.assertAlmostEqual(stats.snapshot()['delay_estimate_ms'], 990.0, delta=1.0)
        self.assertAlmostEqual(self._stream().snapshot()['delay_estimate_ms'], 0.0, delta=1.0)

    def test_b_frames_are_seen_from_pts_order(self):
        from video_stats import PacketStats
        stats = PacketStats()
        for i, pts in enumerate((0, 3, 1, 2, 6, 4, 5)):
            stats.add(i * 0.04, 1000, i == 0, pts * 0.04)
        self.assertTrue(stats.snapshot()['b_frames'])


class FrameStatsTest(WatchdogTestCase):
    def test_freezes_delays_and_smears(self):
        from video_stats import FrameStats
        stats = FrameStats(freeze_s=0.5)
        t = 0.0
        for i in range(100):
            t += 2.0 if i == 50 else 0.08
            stats.add(t, delay=100 + i, smeared=(i == 7))
        stats.close(t + 1.5)
        snap = stats.snapshot()
        self.assertEqual(snap['freezes'], 2)
        self.assertAlmostEqual(snap['frozen_s'], 3.5, places=6)
        self.assertAlmostEqual(snap['longest_freeze_s'], 2.0, places=6)
        self.assertEqual(snap['smeared'], 1)
        self.assertEqual(snap['delay_p50_ms'], 150)
        self.assertEqual(snap['delay_max_ms'], 199)


class LogCountersTest(WatchdogTestCase):
    def test_messages_are_classified(self):
        from video_stats import classify_ffmpeg_message
        self.assertEqual(classify_ffmpeg_message('RTP: missed 3 packets'), ('rtp_missed', 3))
        self.assertEqual(classify_ffmpeg_message('error while decoding MB 10 3, bytestream -37'), ('decode_error', 1))
        self.assertEqual(classify_ffmpeg_message('left block unavailable for requested intra4x4 mode -1'),
                         ('decode_error', 1))
        self.assertEqual(classify_ffmpeg_message('max delay reached. need to consume packet'), ('max_delay', 1))
        self.assertEqual(classify_ffmpeg_message('RTP: dropping old packet received too late'), ('rtp_late', 1))
        self.assertEqual(classify_ffmpeg_message('Reinit context to 640x480, pix_fmt: yuv420p'), (None, 0))

    def test_damage_since_a_sequence(self):
        from video_stats import FfmpegLogCounters
        counters = FfmpegLogCounters()
        logger = logging.getLogger('libav.test_damage')
        logger.addHandler(counters)
        logger.propagate = False
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, counters)
        logger.warning('max delay reached. need to consume packet')
        mark = counters.sequence
        self.assertFalse(counters.damage_since(mark))
        logger.warning('RTP: missed 2 packets')
        self.assertTrue(counters.damage_since(mark))
        self.assertFalse(counters.damage_since(counters.sequence))
        self.assertEqual(counters.snapshot()['rtp_missed'], 2)
