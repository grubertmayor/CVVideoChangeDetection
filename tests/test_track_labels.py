"""P1.9: confirmed boxes carry their track id to the canvas and are labelled 'НОВИЙ ОБ’ЄКТ #<id>' (S10 U1: Ukrainian)."""

import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

import app
from tests import WatchdogTestCase


def _worker():
    return app.CaptureWorker('file', 'clip.avi', None, dict(app.DEFAULT_SETTINGS))


class IdMappingTests(WatchdogTestCase):
    def test_ids_survive_the_scale_to_source_pixels(self):
        source = np.zeros((720, 1280, 3), np.uint8)
        processing = np.zeros((180, 320, 3), np.uint8)
        boxes = _worker()._overlay_boxes_for([(10, 20, 30, 40), (100, 50, 120, 90)], source, processing, (0, 0),
                                             ids=[7, 12])
        self.assertEqual(boxes, [(40, 80, 120, 160, 7), (400, 200, 480, 360, 12)])

    def test_ids_survive_the_stabilization_shift(self):
        source = np.zeros((720, 1280, 3), np.uint8)
        processing = np.zeros((180, 320, 3), np.uint8)
        boxes = _worker()._overlay_boxes_for([(10, 20, 30, 40)], source, processing, (2, -1), ids=[5])
        self.assertEqual(boxes, [(48, 76, 128, 156, 5)])

    def test_the_published_overlay_keeps_the_ids_of_the_result(self):
        worker = _worker()
        result = {'confirmed_boxes': [(1, 2, 3, 4), (5, 6, 7, 8)], 'confirmed_ids': [3, 9]}
        worker.publish_processing_result(result, {'sequence': 4, 'captured_at': 0.0}, 15.0)
        self.assertEqual(worker.take_overlay()['boxes'], [(1, 2, 3, 4, 3), (5, 6, 7, 8, 9)])

    def test_the_processor_result_lists_the_id_of_every_confirmed_box(self):
        from tests.tracking_helpers import by_hits
        self.enterContext(by_hits())                 # the proof itself: test_motion_confirmation
        from tests.test_alerts import AlertEventTests
        case = AlertEventTests('test_result_exposes_confirmed_boxes_and_new_tracks')
        processor = case._processor([case._mask((4, 8, 16, 20)), case._mask((6, 8, 18, 20))])
        frame = np.zeros((48, 64, 3), np.uint8)                      # as large as the masks
        processor.process_frame(frame, frame_idx=1)
        result = processor.process_frame(frame, frame_idx=2)
        self.assertEqual(result['confirmed_ids'], [1])
        self.assertEqual(len(result['confirmed_boxes']), 1)


class LabelPlacementTests(WatchdogTestCase):
    image = QRect(0, 0, 400, 300)

    def test_the_label_sits_above_the_box(self):
        rect = app.track_label_rect(QRect(100, 100, 50, 40), 80, 16, self.image)
        self.assertEqual((rect.left(), rect.bottom() + 2, rect.width(), rect.height()), (100, 100, 80, 16))

    def test_a_box_at_the_top_edge_gets_the_label_inside_the_image(self):
        rect = app.track_label_rect(QRect(100, 3, 50, 40), 80, 16, self.image)
        self.assertGreaterEqual(rect.top(), self.image.top())
        self.assertEqual(rect.top(), 3)                       # inside the box, at its top

    def test_a_box_at_the_right_edge_keeps_the_label_inside_the_image(self):
        rect = app.track_label_rect(QRect(370, 100, 30, 40), 80, 16, self.image)
        self.assertLessEqual(rect.right(), self.image.right())

    def test_the_label_text(self):
        self.assertEqual(app.track_label_text(7), 'НОВИЙ ОБ’ЄКТ #7')
        self.assertEqual(app.track_label_text(None), 'НОВИЙ ОБ’ЄКТ')


class CanvasLabelTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def _canvas(self, frame, boxes, age=0):
        canvas = app.VideoCanvas()
        canvas.resize(640, 360)
        canvas.set_frame(frame, overlay_boxes=boxes, overlay_age=age)
        return canvas

    def test_the_label_is_painted_on_a_dark_plate_above_the_box(self):
        frame = np.full((360, 640, 3), 255, np.uint8)       # white: the label must still read
        canvas = self._canvas(frame, [(200, 150, 300, 250, 4)])
        image = canvas.grab().toImage()
        box_rect = QRect(*canvas._pixel_to_canvas(200, 150), 0, 0)
        plate = image.pixelColor(box_rect.left() + 2, box_rect.top() - 3)
        self.assertLess(max(plate.red(), plate.green(), plate.blue()), 90)
        self.assertEqual(canvas.last_overlay_labels, ['НОВИЙ ОБ’ЄКТ #4'])

    def test_the_age_marker_follows_the_label_only_for_an_older_frame(self):
        frame = np.zeros((360, 640, 3), np.uint8)
        canvas = self._canvas(frame, [(200, 150, 300, 250, 4)], age=3)
        canvas.grab()
        self.assertEqual(canvas.last_overlay_labels, ['НОВИЙ ОБ’ЄКТ #4 3к'])
        canvas = self._canvas(frame, [(200, 150, 300, 250, 4)], age=0)
        canvas.grab()
        self.assertEqual(canvas.last_overlay_labels, ['НОВИЙ ОБ’ЄКТ #4'])

    def test_the_font_grows_with_the_canvas(self):
        frame = np.zeros((360, 640, 3), np.uint8)
        small = self._canvas(frame, [])
        large = app.VideoCanvas()
        large.resize(1600, 900)
        large.set_frame(frame)
        self.assertGreater(large._label_font_px(), small._label_font_px())

    def test_labels_never_touch_or_copy_the_frame(self):
        frame = np.full((360, 640, 3), 40, np.uint8)
        before = frame.copy()
        canvas = self._canvas(frame, [(0, 0, 100, 100, 1), (500, 300, 640, 360, 2)])
        canvas.grab()
        self.assertIs(canvas._frame_reference, frame)
        self.assertTrue(np.array_equal(frame, before))

    def test_the_label_text_stays_on_its_plate(self):
        from tests.test_roi_overlay import _box_mask, _green_mask
        frame = np.zeros((360, 640, 3), np.uint8)
        canvas = self._canvas(frame, [(200, 150, 300, 250, 12)], age=2)
        everything = _green_mask(canvas.grab().toImage())
        boxes_only = _box_mask(canvas)
        plate = canvas.last_overlay_label_rects[0]
        text = everything & ~boxes_only
        self.assertGreater(text.sum(), 20)                  # the text was drawn
        ys, xs = np.where(text)
        self.assertTrue(plate.left() <= xs.min() and xs.max() <= plate.right())
        self.assertTrue(plate.top() <= ys.min() and ys.max() <= plate.bottom())

    def test_plain_four_value_boxes_still_paint(self):
        frame = np.zeros((360, 640, 3), np.uint8)
        canvas = self._canvas(frame, [(200, 150, 300, 250)])
        canvas.grab()
        self.assertEqual(canvas.last_overlay_labels, ['НОВИЙ ОБ’ЄКТ'])


class FileSourceOverlayTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_video_file_shows_the_boxes_of_the_same_processed_frame(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as folder:
            store = QSettings(str(Path(folder) / 's.ini'), QSettings.IniFormat)
            with patch.object(app.MainWindow, '_start_gstreamer_probe'), \
                    patch.object(app, 'QSettings', return_value=store):
                window = app.MainWindow(None, None)
            try:
                frame = np.zeros((120, 160, 3), np.uint8)
                worker = MagicMock()
                worker.isRunning.return_value = True
                worker.take_metrics.return_value = {}
                worker.link_numbers.return_value = None
                worker.take_overlay.return_value = {'boxes': [(90, 90, 99, 99, 8)], 'sequence': 9}   # newer
                info = dict(state='', fps=0.0, nblobs=0, total_frames=0, frame_index=8,
                            overlay_boxes=[(10, 10, 50, 50, 3)])
                worker.take_latest_frame.return_value = {'sequence': 1, 'frame': frame, 'info': info}
                window.worker = worker
                window.worker_source_type = 'file'
                with patch.object(window, '_apply_frame_info'):
                    window._refresh_frame()
                self.assertEqual(window.canvas._overlay_boxes, [(10, 10, 50, 50, 3)])   # its own boxes
                corrupted = dict(info, corrupted=True)
                del corrupted['overlay_boxes']
                worker.take_latest_frame.return_value = {'sequence': 2, 'frame': frame, 'info': corrupted}
                with patch.object(window, '_apply_frame_info'):
                    window._refresh_frame()
                self.assertEqual(window.canvas._overlay_boxes, [(10, 10, 50, 50, 3)])   # kept, as in live mode
            finally:
                window.close()
