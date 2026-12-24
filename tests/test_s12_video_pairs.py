"""S12 P1: each backend + transport pair uses its own video values; a user's value belongs to its pair only."""
import os
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import app
import video_pairs
from app import CaptureWorker
from tests import WatchdogTestCase

URL = 'rtsp://127.0.0.1:8554/cam'


def worker(backend, transport, **settings):
    values = {'capture_backend': backend, 'rtsp_open_timeout_s': 4.0, 'rtsp_stall_timeout_ms': 1500}
    values.update(settings)
    return CaptureWorker('rtsp', URL, '', values, rtsp_transport=transport)


def opened_with(backend, transport, **settings):
    """What the capture of this pair gets: the constructor's kwargs (PyAV, GStreamer) or OpenCV's options."""
    capture = Mock()
    capture.isOpened.return_value = True
    w = worker(backend, transport, **settings)
    if backend == 'ffmpeg':
        seen = []
        real = app._ffmpeg_capture_options

        def spy(options):
            seen.append(dict(item.split(';', 1) for item in options.split('|')))
            return real(options)
        with patch.object(app, '_ffmpeg_capture_options', side_effect=spy), \
                patch('app.cv2.VideoCapture', return_value=capture):
            w._open_rtsp_capture()
        return seen[0]
    name = 'PyAvRtspCapture' if backend == 'pyav' else 'GstRtspCapture'
    with patch.object(app, name, return_value=capture) as make, patch.object(app, 'pyav_available', return_value=True):
        w._open_rtsp_capture()
    return make.call_args.kwargs


class PairsTests(WatchdogTestCase):
    def test_every_pair_gives_the_capture_exactly_its_values(self):
        expected = {
            ('pyav', 'tcp'): dict(latency_guard_ms=600, catchup_timeout_ms=5000),
            ('pyav', 'udp'): dict(max_delay_ms=100, reorder_queue=64, udp_buffer_kb=4096),
            ('ffmpeg', 'tcp'): {'max_delay': '200000', 'reorder_queue_size': '0', 'buffer_size': str(2048 * 1024)},
            ('ffmpeg', 'udp'): {'max_delay': '200000', 'reorder_queue_size': '0', 'buffer_size': str(2048 * 1024)},
            ('gstreamer', 'tcp'): dict(latency_ms=0, drop_on_latency=True, rtp_timestamps=True),
            ('gstreamer', 'udp'): dict(latency_ms=0, drop_on_latency=True, rtp_timestamps=False),
        }
        for (backend, transport), want in expected.items():
            with self.subTest(backend=backend, transport=transport):
                got = opened_with(backend, transport)
                self.assertEqual({k: got[k] for k in want}, want)

    def test_an_own_value_reaches_its_pair_only(self):
        settings = video_pairs.set_own({}, 'pyav', 'udp', 'rtsp_udp_max_delay_ms', 50)
        settings = video_pairs.set_own(settings, 'ffmpeg', 'udp', 'rtsp_udp_buffer_kb', 8192)
        self.assertEqual(opened_with('pyav', 'udp', **settings)['max_delay_ms'], 50)
        self.assertEqual(opened_with('ffmpeg', 'udp', **settings)['max_delay'], '200000')
        self.assertEqual(opened_with('ffmpeg', 'udp', **settings)['buffer_size'], str(8192 * 1024))
        self.assertEqual(opened_with('pyav', 'udp', **settings)['udp_buffer_kb'], 4096)

    def test_switch_there_and_back_keeps_the_own_value(self):
        settings = video_pairs.set_own({}, 'gstreamer', 'tcp', 'gst_latency_ms', 100)
        w = worker('gstreamer', 'tcp', **settings)
        self.assertEqual(w._settings_snapshot()['gst_latency_ms'], 100)
        w.rtsp_transport = 'udp'
        self.assertEqual(w._settings_snapshot()['gst_latency_ms'], 0)
        w.rtsp_transport = 'tcp'
        self.assertEqual(w._settings_snapshot()['gst_latency_ms'], 100)

    def test_reset_touches_the_shown_pair_only(self):
        settings = video_pairs.set_own({}, 'pyav', 'tcp', 'rtsp_latency_guard_ms', 900)
        settings = video_pairs.set_own(settings, 'pyav', 'udp', 'rtsp_udp_max_delay_ms', 50)
        settings = video_pairs.reset(settings, 'pyav', 'tcp')
        self.assertEqual(video_pairs.values(settings, 'pyav', 'tcp')['rtsp_latency_guard_ms'], 600)
        self.assertEqual(video_pairs.values(settings, 'pyav', 'udp')['rtsp_udp_max_delay_ms'], 50)

    def test_the_recommended_value_is_no_own_value(self):
        settings = video_pairs.set_own({}, 'pyav', 'tcp', 'rtsp_latency_guard_ms', 900)
        settings = video_pairs.set_own(settings, 'pyav', 'tcp', 'rtsp_latency_guard_ms', 600)
        self.assertEqual(settings[video_pairs.SETTINGS_KEY], {})

    def test_two_cameras_with_other_transports_each_use_their_own_set(self):
        settings = video_pairs.set_own({}, 'pyav', 'udp', 'rtsp_udp_max_delay_ms', 50)
        tcp_cam, udp_cam = worker('pyav', 'tcp', **settings), worker('pyav', 'udp', **settings)
        self.assertNotIn('rtsp_udp_max_delay_ms', video_pairs.values(settings, 'pyav', 'tcp'))
        self.assertEqual(udp_cam._settings_snapshot()['rtsp_udp_max_delay_ms'], 50)
        self.assertEqual(tcp_cam._settings_snapshot()['rtsp_latency_guard_ms'], 600)

    def test_the_open_log_names_the_pair_and_its_values(self):
        with self.assertLogs('app', level='INFO') as logs:
            opened_with('pyav', 'udp')
        self.assertTrue(any('PyAV · UDP' in line and 'rtsp_udp_max_delay_ms=100' in line for line in logs.output),
                        logs.output)


class GstreamerBacklogTests(WatchdogTestCase):
    """S12 T1: GStreamer over TCP takes the frame times from RTP (buffer-mode none), so a backlog shows as stream lag
    and the latency guard reopens it (measured: 19.5 s estimated for a 19.6 s old picture after a 20 s outage)."""

    def test_rtp_frame_times_make_the_backlog_visible(self):
        w = worker('gstreamer', 'tcp')

        class Capture:
            pts = 0.0

            def get(self, prop):
                return self.pts
        w_reader = app.LatestFrameReader.__new__(app.LatestFrameReader)
        w_reader.capture = Capture()
        w_reader._lag_baseline_ms = None
        w_reader._lag_last = None
        lags = []
        for i in range(20):                       # 10 fps, then a 3-s backlog: frames arrive 3 s late
            w_reader.capture.pts = 100.0 * (i + 1)
            arrival = 1000.0 + 0.1 * i + (3.0 if i >= 10 else 0.0)
            lags.append(w_reader._measure_stream_lag(arrival))
        self.assertLess(lags[9], 1.0)
        self.assertGreater(lags[-1], 2900.0)
        self.assertGreater(lags[-1], float(w._settings_snapshot()['rtsp_latency_guard_ms']))
