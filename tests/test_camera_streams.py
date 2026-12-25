"""S10 U3: HD↔SD switch on the same capture worker (the model stays), the SD cap, no upscaling, no darkening."""
import os
import time
from unittest.mock import Mock

import numpy as np

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
from tests import WatchdogTestCase  # noqa: E402
from tests.test_reconnect import LiveRun, ScriptedCapture  # noqa: E402
from ui import video_plate  # noqa: E402

HD = 'rtsp://cam.example/hd'
SD = 'rtsp://cam.example/sd'


class SizedCapture(ScriptedCapture):
    def __init__(self, width, height, **kwargs):
        super().__init__(**kwargs)
        self.size = (height, width)

    def retrieve(self):
        rng = np.random.default_rng(self.delivered)
        return True, rng.integers(0, 256, self.size + (3,), dtype=np.uint8)


class ProcessingSizeTests(WatchdogTestCase):
    def worker(self, **settings):
        return app.CaptureWorker('rtsp', HD, None, dict(app.DEFAULT_SETTINGS, **settings))

    def test_sd_is_capped_at_640_and_follows_a_smaller_setting(self):
        worker = self.worker()
        worker.native_processing = True
        self.assertEqual(worker._processing_dimension({'processing_max_dimension': 0}), 640)
        self.assertEqual(worker._processing_dimension({'processing_max_dimension': 1280}), 640)
        self.assertEqual(worker._processing_dimension({'processing_max_dimension': 320}), 320)

    def test_a_switch_locks_the_processing_size_until_the_setting_changes(self):
        worker = self.worker(processing_max_dimension=640)
        worker._last_processing_size = (640, 360)
        worker._lock_processing_size()
        sd = np.zeros((576, 704, 3), np.uint8)                       # another aspect: 5:4 instead of 16:9
        self.assertEqual(worker._locked_frame(sd, sd[:523, :640]).shape[:2], (360, 640))   # the model's (w, h)
        worker._last_processing_size = (640, 360)
        worker._lock_processing_size()
        self.assertEqual(worker._locked_size, (640, 360))
        settings = dict(app.DEFAULT_SETTINGS, processing_max_dimension=320)
        worker.update_settings(settings)
        self.assertIsNone(worker._locked_size)
        self.assertEqual(worker._processing_dimension(settings), 320)

    def test_a_second_switch_keeps_the_first_stream_size_not_the_capped_sd_one(self):
        worker = self.worker(processing_max_dimension=640)
        worker._last_processing_size = (640, 360)                    # HD at 640
        worker._lock_processing_size()
        worker._last_processing_size = (640, 523)                    # (would be) SD's own size
        worker._lock_processing_size()
        self.assertEqual(worker._locked_size, (640, 360))

    def test_a_stream_smaller_than_the_lock_restarts_the_model_and_says_so(self):
        worker = self.worker(processing_max_dimension=1280)
        worker.statusChanged = Mock()
        worker._last_processing_size = (1280, 720)
        worker._lock_processing_size()
        sd = np.zeros((576, 704, 3), np.uint8)
        processed = sd[:, :640]
        self.assertIs(worker._locked_frame(sd, processed), processed)       # never upscaled
        self.assertIsNone(worker._locked_size)
        self.assertIn('модель перезапущено', worker.statusChanged.emit.call_args.args[0])

    def test_a_display_only_processor_takes_settings(self):
        detector = app._NoDetector()
        detector.update_settings({'a': 1})
        self.assertIsNot(detector.settings, app._NoDetector().settings)


class SwitchTests(WatchdogTestCase):
    def test_transport_change_can_recover_a_failed_switch_on_the_same_url(self):
        first, last = SizedCapture(640, 360), SizedCapture(640, 360)
        run = LiveRun([first, last])
        opened = []

        def record(report=True):
            opened.append((run.worker.source, run.worker.rtsp_transport))
            if len(opened) == 2:
                raise RuntimeError('no UDP')
            return run._open(report)

        run.worker._open_rtsp_capture = record
        with run:
            self.assertTrue(run.wait_for(lambda: first.delivered >= 3, 5))
            run.worker.switch_transport('udp')
            self.assertTrue(run.wait_for(lambda: len(opened) >= 2, 5))
            run.worker.switch_transport('tcp')
            self.assertTrue(run.wait_for(lambda: last.delivered >= 3, 5), run.errors)
            self.assertTrue(first.released.is_set())
        self.assertEqual(opened, [('rtsp://camera.example/live', t) for t in ('tcp', 'udp', 'tcp')])

    def test_switch_reopens_the_other_url_and_keeps_the_model(self):
        opened = []
        hd = SizedCapture(1280, 720)
        sd = SizedCapture(640, 360)
        run = LiveRun([hd, sd], processing_max_dimension=640)
        original = run._open

        def record(report=True):
            opened.append(run.worker.source)
            return original(report)
        run.worker._open_rtsp_capture = record
        with run:
            self.assertTrue(run.wait_for(lambda: hd.delivered >= 5 and run.worker._last_processing_size, 10))
            processor_count = run.worker._processors_created
            run.worker.switch_stream(SD, 'sd')
            self.assertTrue(run.wait_for(lambda: sd.delivered >= 5, 10), run.errors)
            self.assertTrue(run.wait_for(lambda: run.worker._last_processing_size == (640, 360), 5))
            self.assertEqual(run.worker._processors_created, processor_count)   # the same model
            self.assertEqual(run.worker.source, SD)
            self.assertTrue(run.worker.native_processing)
            self.assertTrue(hd.released.is_set())                                # one stream at a time
            self.assertNotEqual(run.worker.hud_state()[0], 'reconnect')         # a switch is no reconnect
            self.assertEqual(run.worker.take_metrics().get('reconnects', 0), 0)
        self.assertEqual(opened, ['rtsp://camera.example/live', SD])     # LiveRun's URL, then the switch
        self.assertEqual(run.errors, [])

    def test_hud_says_switching_meanwhile(self):
        worker = app.CaptureWorker('rtsp', HD, None, dict(app.DEFAULT_SETTINGS))
        worker._switching_to = 'sd'
        self.assertEqual(worker.hud_state(), ('switch', 'SD'))
        self.assertEqual(video_plate.plate_text('switch', None, None, '', attempt='SD'), 'відео: перемикаю на SD')

    def test_a_frame_smaller_than_the_processing_size_is_not_upscaled_and_warns_once(self):
        small = SizedCapture(320, 180)
        run = LiveRun([small], processing_max_dimension=640)
        run.worker.statusChanged = Mock()           # the worker thread here has no Qt event loop to deliver to
        with run:
            self.assertTrue(run.wait_for(lambda: small.delivered >= 10 and run.worker._last_processing_size, 10))
            time.sleep(0.2)
        statuses = [call.args[0] for call in run.worker.statusChanged.emit.call_args_list]
        self.assertEqual(run.worker._last_processing_size, (320, 180))
        self.assertEqual(statuses.count(app.SMALL_FRAME_WARNING), 1)
        self.assertIn('перемкніть обробку на менший розмір', app.SMALL_FRAME_WARNING)

    def test_a_display_only_worker_never_builds_a_model(self):
        capture = SizedCapture(640, 360)
        run = LiveRun([capture])
        run.worker.display_only = True
        with run:
            self.assertTrue(run.wait_for(lambda: capture.delivered >= 5, 10))
            self.assertEqual(run.worker._processors_created, 0)
            self.assertIsNotNone(run.worker.take_display_frame())


class NoDarkeningTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_packet_loss_keeps_the_picture_and_puts_the_state_in_a_corner(self):
        canvas = app.VideoCanvas()
        canvas.resize(320, 180)
        canvas.set_frame(np.full((90, 160, 3), 200, dtype=np.uint8))
        canvas.show()
        target = canvas._image_geometry()
        middle = (target.center().x(), target.center().y())
        before = canvas.grab().toImage().pixelColor(*middle).red()
        canvas.set_stale_text('втрата пакетів · чекаю ключовий кадр')
        image = canvas.grab().toImage()
        canvas.close()
        self.assertGreater(before, 150)
        self.assertEqual(image.pixelColor(*middle).red(), before)              # no darkening, no banner
        corner = image.pixelColor(target.right() - 4, target.top() + 4).red()
        self.assertLess(corner, 100)                                           # the small state plate


class RoiAcrossStreamsTests(WatchdogTestCase):
    """S10 U3: ROI zones are relative (0..1): the same zone covers the same part of the picture in HD and SD,
    whatever the processing size or the stream's aspect."""

    def test_a_zone_covers_the_same_part_in_hd_and_sd(self):
        from roi import RoiMaskCache, normalize_rects
        zones = normalize_rects([(0.25, 0.5, 0.75, 1.0)])
        cache = RoiMaskCache()
        for width, height in ((1280, 720), (640, 360), (704, 576), (640, 523)):
            mask = cache.get(zones, width, height) != 0
            with self.subTest(size=(width, height)):
                self.assertAlmostEqual(mask.mean(), 0.25, delta=0.01)        # a quarter of the frame
                self.assertTrue(mask[height - 1, width // 2])                # bottom middle: inside
                self.assertFalse(mask[height // 4, width // 2])              # top half: outside
                self.assertFalse(mask[height - 1, width // 10])              # the left quarter: outside

