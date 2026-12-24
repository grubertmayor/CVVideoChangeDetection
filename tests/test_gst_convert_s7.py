"""S7 V5: GStreamer hands raw YUV to OpenCV: videoconvert YUV->BGR cost 55-134 ms per 1080p frame."""
import cv2
import numpy as np

from tests import WatchdogTestCase

import gst_capture
from params import PARAM_SPECS


def i420_planes(bgr):
    yuv = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420)
    h, w = bgr.shape[:2]
    y = yuv[:h]
    u = yuv[h:h + h // 4].reshape(h // 2, w // 2)
    v = yuv[h + h // 4:].reshape(h // 2, w // 2)
    return y, u, v


def pack(planes, strides):
    """Planes into one buffer with padded rows (like a GStreamer buffer): (bytes, offsets)."""
    chunks, offsets, at = [], [], 0
    for plane, stride in zip(planes, strides):
        rows = np.zeros((plane.shape[0], stride), np.uint8)
        rows[:, :plane.shape[1]] = plane.reshape(plane.shape[0], -1)
        offsets.append(at)
        chunks.append(rows.tobytes())
        at += rows.size
    return b''.join(chunks), offsets


class ConvertTest(WatchdogTestCase):
    def setUp(self):
        rng = np.random.default_rng(1)
        small = rng.integers(0, 255, (12, 16, 3), np.uint8)
        self.bgr = cv2.resize(small, (64, 48), interpolation=cv2.INTER_NEAREST)
        self.h, self.w = self.bgr.shape[:2]

    def check(self, out, tolerance):
        self.assertEqual(out.shape, self.bgr.shape)
        self.assertEqual(out.dtype, np.uint8)
        self.assertTrue(out.flags.c_contiguous)
        self.assertLessEqual(float(np.mean(np.abs(out.astype(int) - self.bgr.astype(int)))), tolerance)

    def test_i420_with_padded_strides(self):
        y, u, v = i420_planes(self.bgr)
        data, offsets = pack((y, u, v), (80, 48, 48))
        out = gst_capture.to_bgr(data, 'I420', self.w, self.h, offsets, (80, 48, 48))
        self.check(out, 6)
        expected = cv2.cvtColor(np.concatenate([y.ravel(), u.ravel(), v.ravel()]).reshape(-1, self.w),
                                cv2.COLOR_YUV2BGR_I420)
        np.testing.assert_array_equal(out, expected)

    def test_nv12(self):
        y, u, v = i420_planes(self.bgr)
        uv = np.dstack([u, v]).reshape(self.h // 2, self.w)
        data, offsets = pack((y, uv), (64, 64))
        out = gst_capture.to_bgr(data, 'NV12', self.w, self.h, offsets, (64, 64))
        self.check(out, 6)

    def test_bgra_and_bgr(self):
        bgra = cv2.cvtColor(self.bgr, cv2.COLOR_BGR2BGRA)
        data, offsets = pack((bgra.reshape(self.h, -1),), (self.w * 4 + 16,))
        self.check(gst_capture.to_bgr(data, 'BGRA', self.w, self.h, offsets, (self.w * 4 + 16,)), 0)
        data, offsets = pack((self.bgr.reshape(self.h, -1),), (self.w * 3,))
        self.check(gst_capture.to_bgr(data, 'BGR', self.w, self.h, offsets, (self.w * 3,)), 0)

    def test_an_odd_size_still_converts(self):
        self.bgr = self.bgr[:47, :63].copy()
        self.h, self.w = 47, 63
        bgr = cv2.copyMakeBorder(self.bgr, 0, 1, 0, 1, cv2.BORDER_REPLICATE)
        y, u, v = i420_planes(bgr)
        data, offsets = pack((y[:47, :63], u, v), (64, 32, 32))
        out = gst_capture.to_bgr(data, 'I420', 63, 47, offsets, (64, 32, 32))
        self.check(out, 8)

    def test_the_sink_takes_raw_yuv(self):
        caps = gst_capture.SINK_CAPS
        for fmt in ('I420', 'NV12', 'BGRA', 'BGR'):
            self.assertIn(fmt, caps)


class OptionsTest(WatchdogTestCase):
    def test_drop_on_latency_and_retransmission_are_settings(self):
        drop = PARAM_SPECS['gst_drop_on_latency']
        rtx = PARAM_SPECS['gst_retransmission']
        self.assertEqual((drop.default, rtx.default), (True, False))
        self.assertTrue(drop.new and rtx.new)
        self.assertIn('UDP', rtx.what)


class FormAndOpenTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.application = QApplication.instance() or QApplication([])

    def test_rows_and_the_open_get_the_options(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QCheckBox
        import app
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = QSettings(str(Path(folder.name) / 's.ini'), QSettings.Format.IniFormat)
        with patch.object(app.MainWindow, '_start_gstreamer_probe'), patch.object(app, 'QSettings',
                                                                                  return_value=store):
            window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        box = window.findChild(QCheckBox, 'sourceGstRetransmission')
        self.assertIn('[NEW]', box.toolTip())
        box.setChecked(True)
        self.assertTrue(window._settings_snapshot()['gst_retransmission'])
        self.assertTrue(window.findChild(QCheckBox, 'sourceGstDropOnLatency').isChecked())
        capture = Mock()
        capture.isOpened.return_value = True
        import video_pairs                      # S12 P1: drop-on-latency is a value of the GStreamer · UDP pair
        values = video_pairs.set_own(dict(capture_backend='gstreamer', gst_retransmission=True), 'gstreamer', 'udp',
                                     'gst_drop_on_latency', False)
        with patch.object(app, 'GstRtspCapture', return_value=capture) as make:
            app.CaptureWorker('rtsp', 'rtsp://cam/1', '', values, rtsp_transport='udp')._open_rtsp_capture()
        self.assertEqual((make.call_args.kwargs['retransmission'], make.call_args.kwargs['drop_on_latency']),
                         (True, False))


def reference_bgr(y, u, v, kr, kb, full):
    """Float reference of the YUV -> RGB equations, chroma upsampled by repetition."""
    u = np.repeat(np.repeat(u, 2, 0), 2, 1)[:y.shape[0], :y.shape[1]].astype(float)
    v = np.repeat(np.repeat(v, 2, 0), 2, 1)[:y.shape[0], :y.shape[1]].astype(float)
    y = y.astype(float)
    if full:
        yy, uu, vv = y, u - 128, v - 128
    else:
        yy, uu, vv = (y - 16) * 255 / 219, (u - 128) * 255 / 224, (v - 128) * 255 / 224
    kg = 1 - kr - kb
    r = yy + 2 * (1 - kr) * vv
    b = yy + 2 * (1 - kb) * uu
    g = yy - 2 * kb * (1 - kb) / kg * uu - 2 * kr * (1 - kr) / kg * vv
    return np.clip(np.dstack([b, g, r]), 0, 255)


class ReviewFixesTest(WatchdogTestCase):
    def test_real_caps_keep_bt709_for_full_and_limited_range_and_log_once(self):
        import gst_support
        if not gst_support.gstreamer_status().available:
            self.skipTest('GStreamer is not installed')
        Gst = gst_support.gst()
        from gi.repository import GstVideo
        cap = gst_capture.GstRtspCapture.__new__(gst_capture.GstRtspCapture)
        cap._GstVideo = GstVideo
        with self.assertLogs('gst_capture', level='INFO') as messages:
            for color, full in [('1:3:5:1', True), ('bt709', False)]:
                caps = Gst.Caps.from_string('video/x-raw,format=I420,width=640,height=480,'
                                            'framerate=15/1,colorimetry=' + color)
                info = GstVideo.VideoInfo.new_from_caps(caps)
                self.assertEqual(int(info.colorimetry.range), 1 if full else 2)
                self.assertEqual(cap._colorimetry(info), ('bt709', full))
        self.assertEqual(len(messages.output), 1)
        self.assertIn('bt709 full', messages.output[0])

    def test_a_missing_color_field_does_not_discard_the_other(self):
        from types import SimpleNamespace as Fields
        cap = gst_capture.GstRtspCapture.__new__(gst_capture.GstRtspCapture)
        cap._GstVideo = Fields(VideoColorMatrix=Fields(BT601=4, BT709=3, BT2020=6))
        for color, expected in [(Fields(matrix=3), ('bt709', False)), (Fields(range=1), (None, True))]:
            info = Fields(colorimetry=color, finfo=Fields(name='I420'))
            self.assertEqual(cap._colorimetry(info), expected)

    def planes(self):
        rng = np.random.default_rng(2)
        y = rng.integers(16, 236, (8, 8), np.uint8)    # limited-range luma, as a camera sends it
        u = np.full((4, 4), 100, np.uint8)            # flat chroma: upsampling does not matter
        v = np.full((4, 4), 180, np.uint8)
        return y, u, v

    def test_bt709_and_full_range_follow_the_stream(self):
        y, u, v = self.planes()
        data, offsets = pack((y, u, v), (8, 4, 4))
        for matrix, k, full in (('bt709', (0.2126, 0.0722), False), ('bt601', (0.299, 0.114), True)):
            with self.subTest(matrix=matrix, full=full):
                out = gst_capture.to_bgr(data, 'I420', 8, 8, offsets, (8, 4, 4), matrix, full)
                diff = np.abs(out.astype(float) - reference_bgr(y, u, v, *k, full))
                self.assertLessEqual(float(diff.max()), 2.0)      # two 8-bit roundings (remap, decode)
                self.assertLessEqual(float(diff.mean()), 1.0)

    def test_a_tight_last_row_still_reads(self):
        y, u, v = self.planes()
        uv = np.dstack([u, v]).reshape(4, 8)
        data, offsets = pack((y, uv), (16, 16))
        data = data[:-8]                               # the UV plane's last row: 8 bytes, no padding
        out = gst_capture.to_bgr(data, 'NV12', 8, 8, offsets, (16, 16))
        self.assertEqual(out.shape, (8, 8, 3))

    def test_an_unreadable_meta_falls_back_to_the_caps_layout(self):
        from unittest.mock import Mock
        cap = gst_capture.GstRtspCapture.__new__(gst_capture.GstRtspCapture)
        cap._GstVideo = Mock()
        cap._GstVideo.buffer_get_video_meta.side_effect = NotImplementedError('offset[]')
        cap._offsets, cap._strides = (0, 64), (8, 8)
        self.assertEqual(cap._layout(object()), ((0, 64), (8, 8)))


class PipelineTextTest(WatchdogTestCase):
    def test_the_running_pipeline_is_printed_with_the_properties_that_matter(self):
        import gst_support
        if not gst_support.gstreamer_status().available:
            self.skipTest('GStreamer is not installed')
        Gst = gst_support.gst()
        source = Gst.ElementFactory.make('rtspsrc')
        source.set_property('latency', 0)
        source.set_property('protocols', gst_capture._PROTOCOLS['tcp'])
        source.set_property('drop-on-latency', True)
        queue = Gst.ElementFactory.make('queue')
        queue.set_property('leaky', 2)
        queue.set_property('max-size-buffers', 1)
        caps = Gst.ElementFactory.make('capsfilter')
        caps.set_property('caps', Gst.Caps.from_string(gst_capture.SINK_CAPS))
        sink = Gst.ElementFactory.make('appsink')
        sink.set_property('sync', False)
        text = gst_capture.describe_pipeline(source, [queue, caps, sink])
        self.assertIn('rtspsrc', text)
        self.assertIn('latency=0', text)
        self.assertIn('drop-on-latency=true', text)
        self.assertIn('leaky=downstream', text)
        self.assertIn('max-size-buffers=1', text)
        self.assertIn('I420', text)
        self.assertIn('sync=false', text)
        self.assertIn('protocols=tcp', text)
        self.assertTrue(text.endswith('appsink drop=false max-buffers=0 sync=false'), text)
        self.assertEqual(text.count(' ! '), 3)
