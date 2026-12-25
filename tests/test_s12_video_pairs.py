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

        def spy(options, **kwargs):
            seen.append(dict(item.split(';', 1) for item in options.split('|')))
            return real(options, **kwargs)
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
            # S12 T1 [ПРИПУЩЕННЯ]: the same RTSP demuxer as PyAV, so PyAV's UDP values (was 200 ms, 0, 2048 KB)
            ('ffmpeg', 'udp'): {'max_delay': '100000', 'reorder_queue_size': '64', 'buffer_size': str(4096 * 1024)},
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
        self.assertEqual(opened_with('ffmpeg', 'udp', **settings)['max_delay'], '100000')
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
        self.assertEqual(video_pairs.own_values(settings, 'pyav', 'tcp'), {})

    def test_two_cameras_with_other_transports_each_use_their_own_set(self):
        settings = video_pairs.set_own({}, 'pyav', 'udp', 'rtsp_udp_max_delay_ms', 50)
        tcp_cam, udp_cam = worker('pyav', 'tcp', **settings), worker('pyav', 'udp', **settings)
        self.assertNotIn('rtsp_udp_max_delay_ms', video_pairs.values(settings, 'pyav', 'tcp'))
        self.assertEqual(udp_cam._settings_snapshot()['rtsp_udp_max_delay_ms'], 50)
        self.assertEqual(tcp_cam._settings_snapshot()['rtsp_latency_guard_ms'], 600)

    def test_a_common_value_of_another_pair_never_reaches_a_capture(self):
        """Review 2026-12-24: the window mirrors an edited value into its common key; a pair that does not own that
        key must not read it."""
        leaked = dict(rtsp_latency_guard_ms=3000, rtsp_catchup_timeout_s=30.0, rtsp_udp_max_delay_ms=900,
                      rtsp_udp_reorder_queue=500)
        udp = opened_with('pyav', 'udp', **leaked)
        tcp = opened_with('pyav', 'tcp', **leaked)
        self.assertEqual((udp['latency_guard_ms'], udp['catchup_timeout_ms']), (600, 5000))
        self.assertEqual((tcp['max_delay_ms'], tcp['reorder_queue']), (100, 64))

    def test_a_key_a_pair_does_not_own_gets_the_parameter_default(self):
        from params import PARAM_SPECS
        self.assertEqual(set(video_pairs.NOT_OWNED), set(video_pairs.PAIR_KEYS))
        for key, value in video_pairs.NOT_OWNED.items():
            self.assertEqual(value, PARAM_SPECS[key].default, key)

    def test_hd_and_sd_of_one_camera_use_the_same_set(self):
        settings = video_pairs.set_own({}, 'pyav', 'udp', 'rtsp_udp_max_delay_ms', 70)
        hd = opened_with('pyav', 'udp', **settings)
        capture = Mock()
        capture.isOpened.return_value = True
        w = worker('pyav', 'udp', **settings)
        w.switch_stream('rtsp://127.0.0.1:8554/cam_sd', 'sd')
        w._drain_commands(None)
        url, stream = w._pending_switch
        w.source, w.stream = url, stream
        with patch.object(app, 'PyAvRtspCapture', return_value=capture) as make, \
                patch.object(app, 'pyav_available', return_value=True):
            w._open_rtsp_capture()
        self.assertIn('cam_sd', make.call_args.args[0])
        sd = make.call_args.kwargs
        for key in ('max_delay_ms', 'reorder_queue', 'udp_buffer_kb'):
            self.assertEqual(sd[key], hd[key], key)
        self.assertEqual(sd['max_delay_ms'], 70)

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


class WindowPairsTests(WatchdogTestCase):
    """The page «Налаштування → Відео» shows the pair in use, only its values, which are recommended, the other
    pairs on request; an own value survives a restart; old settings are moved once."""

    def window(self, folder, **stored):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        QApplication.instance() or QApplication([])
        path = os.path.join(folder, 'settings.ini')
        store = QSettings(path, QSettings.Format.IniFormat)
        for key, value in stored.items():
            store.setValue(key, value)
        store.sync()
        with patch.dict(os.environ, {app.SETTINGS_FILE_ENV: path}):
            window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        return window

    def pick(self, window, backend, transport):
        window.capture_backend.setCurrentIndex(window.capture_backend.findData(backend))
        window.video_transport.setCurrentIndex(window.video_transport.findData(transport))

    def test_the_page_shows_the_pair_in_use_and_only_its_values(self):
        import tempfile
        window = self.window(tempfile.mkdtemp(), capture_backend='pyav', rtsp_transport='udp')
        self.assertEqual((window.capture_backend.currentData(), window.video_transport.currentData()), ('pyav', 'udp'))
        visible = {k for k in video_pairs.PAIR_KEYS
                   if not window.findChild(app.QWidget, 'sourceWidget:' + k).isHidden()}
        self.assertEqual(visible, set(video_pairs.recommended('pyav', 'udp')))
        self.assertIn('(за замовчуванням)', window.video_pair_values.text())
        self.assertIn('(у роботі)', window.video_pair_values.text())
        self.pick(window, 'gstreamer', 'tcp')
        self.assertEqual(int(window.gst_latency.value()), 0)
        self.assertNotIn('(у роботі)', window.video_pair_values.text())

    def test_an_own_value_belongs_to_the_shown_pair_survives_a_restart_and_resets(self):
        import tempfile
        folder = tempfile.mkdtemp()
        window = self.window(folder, capture_backend='pyav', rtsp_transport='tcp')
        self.pick(window, 'ffmpeg', 'udp')
        window.rtsp_udp_max_delay.setValue(150)
        self.assertEqual(video_pairs.values(window.settings_values, 'ffmpeg', 'udp')['rtsp_udp_max_delay_ms'], 150)
        self.assertEqual(video_pairs.values(window.settings_values, 'pyav', 'udp')['rtsp_udp_max_delay_ms'], 100)
        self.assertIn('(ваше)', window.video_pair_values.text())
        window.close()
        again = self.window(folder)
        self.assertEqual(video_pairs.values(again.settings_values, 'ffmpeg', 'udp')['rtsp_udp_max_delay_ms'], 150)
        self.pick(again, 'ffmpeg', 'udp')
        again.video_pair_reset.click()
        self.assertEqual(video_pairs.own_values(again.settings_values, 'ffmpeg', 'udp'), {})

    def test_old_settings_keep_a_changed_value_for_their_pair_once(self):
        import tempfile
        window = self.window(tempfile.mkdtemp(), capture_backend='gstreamer', rtsp_transport='udp',
                             gst_latency_ms=120, rtsp_latency_guard_ms=600)
        self.assertEqual(video_pairs.own_values(window.settings_values, 'gstreamer', 'udp'), {'gst_latency_ms': 120})
        self.assertEqual(video_pairs.values(window.settings_values, 'gstreamer', 'tcp')['gst_latency_ms'], 0)
        texts = [e.text for e in window.journal.entries()]
        self.assertTrue(any('GStreamer · UDP' in t for t in texts), texts)

    def test_a_parameter_file_keeps_the_pairs_own_values(self):
        """Review 2026-12-24: save + load of a parameter file keeps each pair's own values; an old file without
        them gives its changed common values to its own pair."""
        import json
        import tempfile
        folder = tempfile.mkdtemp()
        window = self.window(folder, capture_backend='pyav', rtsp_transport='tcp')
        window._setting_changed('video_pairs', video_pairs.set_own(
            window.settings_values, 'ffmpeg', 'udp', 'rtsp_udp_max_delay_ms', 300)['video_pairs'])
        path = os.path.join(folder, 'params.json')
        with patch('app.QFileDialog.getSaveFileName', return_value=(path, '')):
            window._save_parameters()
        window._setting_changed('video_pairs', '')
        with patch('app.QFileDialog.getOpenFileName', return_value=(path, '')):
            window._load_parameters()
        self.assertEqual(video_pairs.own_values(window.settings_values, 'ffmpeg', 'udp'),
                         {'rtsp_udp_max_delay_ms': 300})
        old = os.path.join(folder, 'old.json')
        with open(old, 'w', encoding='utf-8') as handle:
            json.dump({'capture_backend': 'gstreamer', 'rtsp_transport': 'udp', 'gst_latency_ms': 150}, handle)
        with patch('app.QFileDialog.getOpenFileName', return_value=(old, '')):
            window._load_parameters()
        self.assertEqual(video_pairs.own_values(window.settings_values, 'gstreamer', 'udp'), {'gst_latency_ms': 150})
        self.assertEqual(video_pairs.own_values(window.settings_values, 'ffmpeg', 'udp'), {})
