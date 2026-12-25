import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np

from PySide6.QtCore import QSettings, QSize, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from app import (
    DEFAULT_SETTINGS,
    CaptureWorker,
    MainWindow,
    VideoCanvas,
)
from frame_processor import BaseProcessor
from tests import WatchdogTestCase


def _green_mask(image):
    """Return a boolean mask of the green QPainter overlay color."""
    image = image.convertToFormat(QImage.Format.Format_RGB32)
    width, height = image.width(), image.height()
    raw = np.frombuffer(image.constBits(), dtype=np.uint8)
    raw = raw.reshape((height, image.bytesPerLine() // 4, 4))[:, :width, :]
    # Format_RGB32 is stored BGRA on this platform.
    return (raw[:, :, 1] > 180) & (raw[:, :, 0] < 170) & (raw[:, :, 2] < 170)


def _box_mask(canvas):
    """Green pixels of the box outlines only: the 'НОВИЙ ОБ’ЄКТ #id' label plates are cut out.

    The labels have their own tests (tests/test_track_labels.py); here only the box geometry counts.
    """
    mask = _green_mask(canvas.grab().toImage())
    for plate in canvas.last_overlay_label_rects:
        mask[max(0, plate.top()):plate.bottom() + 1, max(0, plate.left()):plate.right() + 1] = False
    return mask


def _red_mask(image):
    image = image.convertToFormat(QImage.Format.Format_RGB32)
    width, height = image.width(), image.height()
    raw = np.frombuffer(image.constBits(), dtype=np.uint8)
    raw = raw.reshape((height, image.bytesPerLine() // 4, 4))[:, :width, :]
    return (raw[:, :, 2] > 130) & (raw[:, :, 1] < 120) & (raw[:, :, 0] < 120)


def _bbox(mask):
    ys, xs = np.where(mask)
    if not len(xs):
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())


def _expected_canvas_rect(canvas, frame, box_px):
    """Independently compute where source-pixel box_px must land on canvas."""
    frame_height, frame_width = frame.shape[:2]
    scaled = QSize(frame_width, frame_height).scaled(
        canvas.size(), Qt.AspectRatioMode.KeepAspectRatio
    )
    left = (canvas.width() - scaled.width()) // 2
    top = (canvas.height() - scaled.height()) // 2
    x1 = left + round(box_px[0] * scaled.width() / frame_width)
    y1 = top + round(box_px[1] * scaled.height() / frame_height)
    x2 = left + round(box_px[2] * scaled.width() / frame_width)
    y2 = top + round(box_px[3] * scaled.height() / frame_height)
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _assert_green_at_rect(test, canvas, rect):
    mask = _box_mask(canvas)
    drawn = _bbox(mask)
    test.assertIsNotNone(drawn, 'no green overlay pixels were rendered')
    x1, y1, x2, y2 = rect
    test.assertGreater(mask[max(0, y1):y2 + 1, max(0, x1):x2 + 1].sum(), 0)
    for actual, expected in zip(drawn, rect):
        test.assertLessEqual(abs(actual - expected), 3)
    outside = mask.copy()
    outside[max(0, y1 - 3):y2 + 4, max(0, x1 - 3):x2 + 4] = False
    test.assertFalse(outside.any(), 'green overlay leaked outside expected rect')


class CanvasOverlayGeometryTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.canvases = []

    def tearDown(self):
        for canvas in self.canvases:
            canvas.close()
        QApplication.processEvents()
        super().tearDown()

    def _canvas(self, widget_size):
        canvas = VideoCanvas()
        canvas.resize(*widget_size)
        canvas.show()
        QApplication.processEvents()
        self.canvases.append(canvas)
        return canvas

    def test_conversion_names_are_explicit(self):
        canvas = self._canvas((640, 480))
        self.assertTrue(hasattr(canvas, '_norm_to_canvas'))
        self.assertTrue(hasattr(canvas, '_pixel_to_canvas'))
        self.assertFalse(
            hasattr(canvas, '_source_to_canvas'),
            'ambiguous pixel/normalized conversion still exists',
        )

    def test_overlay_boxes_are_drawn_at_pixel_coordinates(self):
        cases = (
            ((1920, 1080), (600, 300)),
            ((1280, 720), (400, 600)),
            ((640, 360), (500, 500)),
        )
        for (frame_width, frame_height), widget_size in cases:
            with self.subTest(frame=(frame_width, frame_height), widget=widget_size):
                canvas = self._canvas(widget_size)
                frame = np.full((frame_height, frame_width, 3), 25, dtype=np.uint8)
                box_px = (
                    round(frame_width * 0.20),
                    round(frame_height * 0.25),
                    round(frame_width * 0.45),
                    round(frame_height * 0.55),
                )
                canvas.set_frame(frame, overlay_boxes=[box_px])
                expected = _expected_canvas_rect(canvas, frame, box_px)
                _assert_green_at_rect(self, canvas, expected)

    def test_pixel_box_matches_normalized_zone_position(self):
        frame = np.full((720, 1280, 3), 25, dtype=np.uint8)
        canvas = self._canvas((640, 480))
        canvas.set_frame(frame)
        zone = (0.20, 0.25, 0.45, 0.55)
        box_px = (
            round(zone[0] * 1280),
            round(zone[1] * 720),
            round(zone[2] * 1280),
            round(zone[3] * 720),
        )
        for nx, ny in ((zone[0], zone[1]), (zone[2], zone[3])):
            px = round(nx * 1280)
            py = round(ny * 720)
            self.assertEqual(
                canvas._pixel_to_canvas(px, py),
                canvas._norm_to_canvas(nx, ny),
            )

        canvas.set_frame(frame, overlay_boxes=[box_px])
        green_center = _bbox(_box_mask(canvas))
        self.assertIsNotNone(green_center)

        canvas.set_frame(frame)
        canvas.roi_state.add(zone)
        canvas.roi_state.apply()
        canvas.show_regions = True
        red_center = _bbox(_red_mask(canvas.grab().toImage()))
        self.assertIsNotNone(red_center)
        for green, red in zip(green_center[:2], red_center[:2]):
            self.assertLessEqual(abs(green - red), 3)

    def test_far_outside_pixel_box_is_not_drawn(self):
        canvas = self._canvas((640, 480))
        frame = np.full((360, 640, 3), 25, dtype=np.uint8)
        canvas.set_frame(frame, overlay_boxes=[(5000, 5000, 5200, 5200)])
        self.assertIsNone(_bbox(_box_mask(canvas)))

    def test_overlay_age_label_is_still_painted(self):
        canvas = self._canvas((640, 480))
        frame = np.full((360, 640, 3), 25, dtype=np.uint8)
        box_px = (128, 90, 288, 198)
        canvas.set_frame(frame, overlay_boxes=[box_px], overlay_age=7)
        expected = _expected_canvas_rect(canvas, frame, box_px)
        mask = _green_mask(canvas.grab().toImage())        # the label itself
        above = mask[max(0, expected[1] - 18):expected[1], expected[0]:expected[2]]
        self.assertGreater(above.sum(), 0, 'age label was not rendered')
        # the '7к' marker: green pixels past the end of the 'НОВИЙ ОБ’ЄКТ' text, on the plate
        plate = canvas.last_overlay_label_rects[0]
        canvas.set_frame(frame, overlay_boxes=[box_px], overlay_age=0)
        canvas.grab()
        end_of_text = canvas.last_overlay_label_rects[0].right()
        self.assertGreater(plate.right(), end_of_text)
        marker = mask[plate.top():plate.bottom() + 1, end_of_text + 1:plate.right() + 1]
        self.assertGreater(marker.sum(), 0, 'age marker was not rendered')

    def test_overlay_is_never_burned_into_frame(self):
        canvas = self._canvas((400, 300))
        frame = np.full((360, 640, 3), 25, dtype=np.uint8)
        before = frame.tobytes()
        canvas.set_frame(frame, overlay_boxes=[(100, 80, 300, 200)])
        canvas.grab()
        self.assertEqual(frame.tobytes(), before)


class CanvasIgnoreRuleTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.canvas = VideoCanvas()
        self.canvas.resize(640, 480)
        self.canvas.show()
        QApplication.processEvents()
        self.canvases = [self.canvas]

    def tearDown(self):
        for canvas in self.canvases:
            canvas.close()
        QApplication.processEvents()
        super().tearDown()

    def _tracking_result(self, zones, box):
        processor = BaseProcessor(dict(DEFAULT_SETTINGS, signal_frames=1))
        processor.set_roi_zones(zones)
        tracker = Mock()
        tracker.get_alive_confirmed_tracks.return_value = {7: {'box': box}}
        tracker.get_newly_confirmed_ids.return_value = [7]
        tracker.get_confirmed_count.return_value = 1
        processor.tracker = tracker
        frame = np.zeros((120, 160, 3), dtype=np.uint8)
        result = processor._update_tracking(frame, 1, Mock())
        return processor, result

    def test_center_inside_committed_zone_suppresses_box_and_alert(self):
        zone = (0.25, 0.25, 0.75, 0.75)
        box = (60, 50, 100, 70)
        processor, (_, new_alert, _, boxes, new_tracks) = self._tracking_result(
            [zone], box
        )
        self.assertEqual(boxes, [])
        self.assertEqual(new_tracks, [])
        self.assertFalse(new_alert)
        self.assertEqual(processor.active_ids, [])
        self.assertFalse(processor.alert_confirmed)

        frame = np.zeros((120, 160, 3), dtype=np.uint8)
        self.canvas.set_frame(frame, overlay_boxes=boxes)
        self.assertIsNone(_bbox(_box_mask(self.canvas)))

    def test_center_outside_committed_zone_keeps_box_and_alert(self):
        zone = (0.25, 0.25, 0.75, 0.75)
        box = (10, 10, 30, 30)
        processor, (_, new_alert, _, boxes, new_tracks) = self._tracking_result(
            [zone], box
        )
        self.assertEqual(boxes, [box])
        self.assertEqual(new_tracks, [7])
        self.assertTrue(new_alert)
        self.assertEqual(processor.active_ids, [7])
        self.assertTrue(processor.alert_confirmed)

        frame = np.zeros((120, 160, 3), dtype=np.uint8)
        self.canvas.set_frame(frame, overlay_boxes=boxes)
        expected = _expected_canvas_rect(self.canvas, frame, box)
        _assert_green_at_rect(self, self.canvas, expected)

    def test_apply_tooltip_documents_center_rule(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            directory.name,
        )
        window = MainWindow(None, None)
        self.canvases.append(window.canvas)
        tooltip = window.apply_roi_button.toolTip().lower()
        self.assertIn('центр', tooltip)
        self.assertIn('тривог', tooltip)
        window.close()
        window.refresh_timer.stop()


class MovingCapture:
    """Fake webcam that replays a deterministic moving-object clip."""

    def __init__(self, frames):
        self.frames = frames
        self.index = 0
        self.opened = True
        self.released = False
        self._lock = threading.Lock()
        self._pending = None

    def isOpened(self):
        return self.opened

    def _next(self):
        frame = self.frames[self.index % len(self.frames)]
        self.index += 1
        return frame

    def read(self):
        time.sleep(0.001)
        if not self.opened:
            return False, None
        return True, self._next()

    def grab(self):
        time.sleep(0.001)
        if not self.opened:
            return False
        with self._lock:
            self._pending = self._next()
        return True

    def retrieve(self):
        with self._lock:
            frame = self._pending
            self._pending = None
        return frame is not None, frame

    def release(self):
        self.opened = False
        self.released = True


def _moving_frames(count=60):
    rng = np.random.default_rng(20261201)
    background = rng.integers(40, 60, size=(120, 160), dtype=np.uint8)
    for frame_number in range(count):
        noise = rng.integers(-2, 3, size=background.shape).astype(np.int16)
        gray = np.clip(background.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        frame = np.dstack((gray, gray, gray))
        x = 15 + frame_number * 2
        if x + 12 < 160:
            frame[50:66, x:x + 12] = 220
        yield frame


class LiveWorkerOverlayTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_live_worker_publishes_overlay_that_canvas_draws(self):
        from tests.tracking_helpers import by_hits
        self.enterContext(by_hits())                 # the proof itself: test_motion_confirmation
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            directory.name,
        )
        settings = dict(
            DEFAULT_SETTINGS,
            processing_max_dimension=0,
            warmup_frames=3,
            preprocessing_blur_size=0,
            morph_open_size=1,
            morph_close_size=3,
            min_area_px=20,
            signal_frames=2,
            tracker_type='simple',
            tracker_confirm_n=2,
            tracker_confirm_m=3,
            tracker_displacement_pct=0.5,
            tracker_max_age=10,
            alert_cooldown_s=2.0,
        )
        capture = MovingCapture(list(_moving_frames()))
        alerts = []
        worker = CaptureWorker(
            'camera', 0, '', settings, algorithm='mog2', roi_zones=[]
        )
        worker.alertRaised.connect(alerts.append)
        worker.request('start_detection')
        display = None
        overlay = None
        deadline = time.monotonic() + 12
        with patch('app.cv2.VideoCapture', return_value=capture):
            worker.start()
            try:
                while time.monotonic() < deadline:
                    QApplication.processEvents()
                    candidate = worker.take_overlay()
                    if candidate['boxes'] and alerts:
                        display = worker.take_display_frame()
                        if display is not None:
                            overlay = candidate
                            break
                    time.sleep(0.005)
            finally:
                worker.request('stop')
                self.assertTrue(worker.wait(5000), 'capture worker did not stop')

        self.assertIsNotNone(overlay, 'live worker never published an overlay box')
        self.assertTrue(overlay['boxes'])
        self.assertTrue(alerts)
        self.assertEqual(capture.released, True)

        frame = display['frame']
        before = frame.tobytes()
        canvas = VideoCanvas()
        canvas.resize(640, 480)
        canvas.show()
        QApplication.processEvents()
        try:
            canvas.set_frame(frame, overlay_boxes=overlay['boxes'])
            box_px = overlay['boxes'][0]
            expected = _expected_canvas_rect(canvas, frame, box_px)
            _assert_green_at_rect(self, canvas, expected)
            self.assertEqual(frame.tobytes(), before)
        finally:
            canvas.close()
            QApplication.processEvents()


if __name__ == '__main__':
    unittest.main()
