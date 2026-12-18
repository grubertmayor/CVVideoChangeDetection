"""tools/video_link_check.py and tools/sim/video_bench.py: output text and masking (S7 N0)."""
import numpy as np

from tests import WatchdogTestCase


class DescribeTest(WatchdogTestCase):
    def test_lines_name_every_number(self):
        from tools.video_link_check import describe
        result = {'stream': {'codec': 'h264', 'profile': 'High', 'width': 640, 'height': 480},
                  'packets': {'fps_in': 25.0, 'bitrate_kbps': 1480.0, 'gop_s': 2.0, 'gop_frames': 50, 'iframe_kb': 60.2,
                              'iframe_packets': 45, 'b_frames': True},
                  'logs': {'rtp_missed': 12, 'rtp_late': 1, 'decode_error': 30, 'timeout': 0},
                  'frames': {'frames': 500, 'fps_shown': 24.9, 'smeared': 7, 'freezes': 2, 'frozen_s': 3.5,
                             'longest_freeze_s': 2.0, 'coded': 500, 'delay_p50_ms': 120, 'delay_p95_ms': 300,
                             'delay_max_ms': 900},
                  'reopens': 3, 'behind': 14}
        text = '\n'.join(describe(result))
        for expected in ('h264 High 640x480, B-кадри', 'GOP 2.00 с (50 кадрів)', 'ключовий кадр 60.2 КБ ≈ 45 пакетів',
                         'втрачено RTP-пакетів 12', 'помилок декодування 30', 'розмазаних 7', 'завмирань 2 (разом 3.5 с',
                         'p50 120 · p95 300 · макс 900 мс', 'перепідключень 3 · перевищень затримки (behind) 14'):
            self.assertIn(expected, text)

    def test_real_camera_delay_is_an_estimate(self):
        from tools.video_link_check import describe
        text = '\n'.join(describe({'packets': {'delay_estimate_ms': 420.0}, 'frames': {'frames': 10, 'coded': 0}}))
        self.assertIn('затримка (оцінка за pts) 420 мс', text)


class MaskTest(WatchdogTestCase):
    def test_camera_address_and_credentials_are_masked(self):
        from robot import privacy
        from tools.video_link_check import Masker
        self.addCleanup(privacy.reset)
        mask = Masker('rtsp://admin:secret@192.168.1.64:554/profile2', 'передня', show=False)
        text = mask('Connection to tcp://192.168.1.64:554 failed; rtsp://admin:secret@192.168.1.64:554/profile2')
        self.assertNotIn('192.168.1.64', text)
        self.assertNotIn('secret', text)
        self.assertIn('передня', text)


class FrameSampleTest(WatchdogTestCase):
    def test_a_bench_frame_gives_a_delay_and_a_plain_frame_none(self):
        import time
        from tools import video_clock
        from tools.video_link_check import _frame_sample
        from video_stats import FrameStats
        stats = FrameStats()
        _frame_sample(stats, video_clock.render_frame(5, 640, 360, int(time.time() * 1000) - 200), 1.0)
        self.assertEqual(stats.coded, 1)
        self.assertGreaterEqual(stats.delays_ms[0], 200)
        self.assertEqual(stats.smeared, 0)
        _frame_sample(stats, np.full((360, 640, 3), 128, np.uint8), 1.1)       # the bench clock is gone: a smear
        self.assertEqual(stats.smeared, 1)


class BenchTableTest(WatchdogTestCase):
    def test_row_and_table(self):
        from tools.sim.video_bench import HEADER, row, table
        r = row({'label': 'weak · none · ffmpeg-udp', 'frames': {'delay_p50_ms': 95.4, 'delay_p95_ms': 120,
                                                                 'delay_max_ms': 130, 'frozen_s': 0.0,
                                                                 'longest_freeze_s': 0.0, 'smeared': 0,
                                                                 'frames': 540}, 'reopens': 0})
        self.assertEqual(r, ['weak · none · ffmpeg-udp', '95', '120', '130', '0.0', '0.0', '0', '540', '0'])
        self.assertEqual(len(table([r]).splitlines()), 3)
        self.assertEqual(len(HEADER), len(r))
