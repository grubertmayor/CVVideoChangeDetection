"""tools/video_link_check.py and tools/sim/video_bench.py: output text and masking (S7 N0)."""
import numpy as np

from tests import WatchdogTestCase


class DescribeTest(WatchdogTestCase):
    def test_app_counts_decoder_messages_across_reopens_only_during_this_check(self):
        import logging
        from unittest.mock import patch
        from PySide6.QtWidgets import QApplication
        from tools.video_link_check import run_app, describe
        qt = QApplication.instance() or QApplication([])
        logger = logging.getLogger('libav')
        before = list(logger.handlers)
        with patch('app.CaptureWorker') as worker:
            instance = worker.return_value
            instance.isRunning.return_value = False
            instance._capture = None
            instance.take_metrics.return_value = {'reconnects': 1}
            instance.start.side_effect = lambda: [logging.getLogger('libav.h264').error(msg)
                                                 for msg in ('error while decoding MB', 'RTP: missed 8 packets',
                                                             'decode_slice_header error')]
            result = run_app('rtsp://camera.example/live', 'udp', 'pyav', 2, settings={})
        self.assertIn('помилок декодування 2', describe(result))
        self.assertEqual(result['logs']['rtp_missed'], 8)
        self.assertEqual(logger.handlers, before)

    def test_a_plain_camera_has_no_bench_readings_or_fake_decoder_zero(self):
        from tools.video_link_check import describe
        text = '\n'.join(describe({'backend': 'ffmpeg', 'frames': {'frames': 10, 'coded': 0, 'smeared': 0},
                                    'logs_analysis': {'decode_error': 0}}))
        self.assertIn('помилок декодування — не вимірюється', text)
        self.assertNotIn('розмазаних', text)                     # S15 V3: no line at all
        self.assertNotIn('затримка', text)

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
        mask = Masker('rtsp://admin:secret@192.0.2.64:554/profile2', 'передня', show=False)
        text = mask('Connection to tcp://192.0.2.64:554 failed; rtsp://admin:secret@192.0.2.64:554/profile2')
        self.assertNotIn('192.0.2.64', text)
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


class AdviceTest(WatchdogTestCase):
    def test_tcp_hint_is_only_for_udp_with_errors_or_a_freeze_over_one_second(self):
        from tools.video_link_check import advice_lines
        for transport, errors, freeze, expected in (('udp', 1, 0, True), ('udp', 0, 1.01, True),
                                                  ('udp', 0, 1, False), ('tcp', 1, 2, False)):
            result = {'transport': transport, 'logs': {'decode_error': errors},
                      'frames': {'longest_freeze_s': freeze}, 'packets': {'gop_s': 1}}
            text = '\n'.join(advice_lines(result))
            self.assertEqual('на цьому каналі краще TCP' in text, expected)
            self.assertEqual(result['transport'], transport)
            if expected:
                self.assertNotIn('потік підходить', text)

    def test_the_field_stream_with_losses_gets_its_warnings(self):
        from tools.video_link_check import advice_lines
        result = {'stream': {'codec': 'h264', 'width': 640, 'height': 480},
                  'packets': {'gop_s': 2.0, 'iframe_kb': 60.0, 'iframe_packets': 45, 'bitrate_kbps': 1400.0,
                              'bytes': 1400 * 900},
                  'logs': {'rtp_missed': 100}}
        text = '\n'.join(advice_lines(result))
        self.assertIn('втрати RTP ≈10.0%', text)
        self.assertIn("зв'язок доніс ≈1400 кбіт/с відео", text)
        self.assertIn('ключовий кадр 60 КБ ≈ 45 пакетів', text)
        self.assertEqual(sorted(result['warnings']), ['bitrate', 'gop', 'iframe', 'resolution'])

    def test_a_good_stream_says_so(self):
        from tools.video_link_check import advice_lines
        result = {'stream': {'codec': 'h264', 'width': 640, 'height': 360},
                  'packets': {'gop_s': 1.0, 'iframe_packets': 9, 'bitrate_kbps': 300.0, 'bytes': 10 ** 6}, 'logs': {}}
        self.assertEqual(advice_lines(result), ['потік підходить для слабкого зв\'язку (за docs/weak_link_setup.md, '
                                                'розділ 1)'])


class ResolveCameraTest(WatchdogTestCase):
    def test_url_robot_and_robot_slash_camera(self):
        import tempfile
        from robot.robot_profiles import Camera, ProfileStore, RobotProfile
        from tools.video_link_check import resolve_camera
        store = ProfileStore(tempfile.mkdtemp())
        store.add(RobotProfile('bucefal2', 'udp_client', '10.8.0.2', 14550, cameras=(
            Camera('задня', 'rtsp://10.8.0.3/2', 'extra'), Camera('передня', 'rtsp://10.8.0.3/1', 'main'))))
        self.assertEqual(resolve_camera('rtsp://x/1', store), ('rtsp://x/1', None))
        self.assertEqual(resolve_camera('bucefal2', store), ('rtsp://10.8.0.3/1', 'bucefal2/передня'))
        self.assertEqual(resolve_camera('bucefal2/задня', store), ('rtsp://10.8.0.3/2', 'bucefal2/задня'))
        with self.assertRaises(ValueError):
            resolve_camera('bucefal2/ліва', store)
        with self.assertRaises(ValueError):
            resolve_camera('nobody', store)


class OverridesTest(WatchdogTestCase):
    def test_analysis_and_raw_pyav_share_the_selected_open_timeout(self):
        from unittest.mock import patch
        from tools import video_link_check as check
        for backend in ('ffmpeg', 'pyav-raw'):                   # S15 V2: 'pyav' opens nothing besides the check
            with self.subTest(backend=backend), patch('av.open', side_effect=TimeoutError()) as opened, \
                    patch.object(check, 'run_app', return_value={}), patch.object(check, 'extra_checks'), \
                    patch('builtins.print'), patch.object(check, 'install_ffmpeg_log_counters'), \
                    patch.object(check, 'ANALYSIS_RETRY_S', 0.01):
                check.main(['rtsp://camera.example/live', '--backend', backend, '--settings', 'defaults',
                            '--set', 'rtsp_open_timeout_s=8.5'])
                self.assertEqual(opened.call_args.kwargs['timeout'][0], 8.5)
                self.assertEqual(opened.call_args.kwargs['options']['timeout'], '8500000')

    def test_set_takes_the_type_of_the_default(self):
        from tools.video_link_check import apply_overrides
        out = apply_overrides({'a': 1}, ['rtsp_latency_guard_ms=1000', 'rtsp_catchup_timeout_s=2.5'])
        self.assertEqual(out, {'a': 1, 'rtsp_latency_guard_ms': 1000, 'rtsp_catchup_timeout_s': 2.5})
        self.assertIsInstance(out['rtsp_latency_guard_ms'], int)

    def test_an_unknown_key_stops(self):
        from tools.video_link_check import apply_overrides
        with self.assertRaises(SystemExit):
            apply_overrides({}, ['no_such_key=1'])
