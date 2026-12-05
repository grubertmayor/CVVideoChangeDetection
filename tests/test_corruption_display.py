"""P0.9 B: corrupted frames are marked on the display, never held or hidden."""

import os
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from PySide6.QtWidgets import QApplication

from app import DEFAULT_SETTINGS, CaptureWorker, MainWindow, VideoCanvas
from frame_processor import MOG2FrameProcessor
from tests.test_corruption import scene_frames
from tests.test_roi_overlay import _red_mask


def make_worker(**overrides):
    settings = dict(DEFAULT_SETTINGS, processing_max_dimension=320, **overrides)
    return CaptureWorker('rtsp', 'rtsp://example', '', settings), settings


class OverlayStateTests(WatchdogTestCase):
    def test_corrupted_frame_keeps_last_boxes_and_sets_the_indicator(self):
        worker, settings = make_worker()
        processor = MOG2FrameProcessor(settings)
        frames = list(scene_frames(12, seed=4))
        for frame in frames[:10]:
            worker._stabilized_detection_frame(frame, settings, processor)
        boxes = [(10, 20, 40, 60)]
        worker.publish_processing_result(
            {'confirmed_boxes': boxes}, {'sequence': 7}, 25.0
        )
        self.assertFalse(worker.take_overlay()['corrupted'])

        black = np.zeros_like(frames[0])
        detection = worker._stabilized_detection_frame(black, settings, processor)
        self.assertIsNotNone(detection.corruption_reason)
        overlay = worker.take_overlay()
        self.assertTrue(overlay['corrupted'])
        self.assertEqual(overlay['boxes'], [box + (None,) for box in boxes])   # (no track id given)
        self.assertEqual(overlay['sequence'], 7)

        worker._stabilized_detection_frame(frames[10], settings, processor)
        worker.publish_processing_result({'confirmed_boxes': []}, {'sequence': 9}, 25.0)
        self.assertFalse(worker.take_overlay()['corrupted'])

    def test_corrupted_frame_info_carries_active_ids_and_the_flag(self):
        worker, settings = make_worker()
        processor = MOG2FrameProcessor(settings)
        processor.active_ids = {3, 5}
        info = worker._corrupted_frame_info(processor, 12, None, 25.0)
        self.assertTrue(info['corrupted'])
        self.assertEqual(sorted(info['active_ids']), [3, 5])
        self.assertTrue(info['alert_confirmed'])
        self.assertEqual(info['state'], 'Битий кадр · пропущено')


class VideoPublishTests(WatchdogTestCase):
    def test_video_loop_publishes_the_corrupted_frame_itself_with_the_flag(self):
        import tempfile
        from pathlib import Path

        import cv2

        frames = list(scene_frames(30, seed=2))
        frames[15] = np.zeros_like(frames[0])
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'clip.avi'
            writer = cv2.VideoWriter(
                str(source), cv2.VideoWriter_fourcc(*'MJPG'), 25, (320, 180)
            )
            if not writer.isOpened():
                self.skipTest('MJPG video encoding is unavailable.')
            for frame in frames:
                writer.write(frame)
            writer.release()
            settings = dict(DEFAULT_SETTINGS, processing_max_dimension=320)
            worker = CaptureWorker(
                'video', str(source), str(Path(folder) / 'out.avi'), settings,
                algorithm='mog2',
            )
            published = []
            original = worker._publish_frame
            worker._publish_frame = lambda frame, info: (
                published.append((frame.copy(), dict(info))), original(frame, info)
            )
            worker.run()
        flagged = [index for index, (_, info) in enumerate(published) if info.get('corrupted')]
        self.assertEqual(flagged, [15])
        frame, _ = published[15]
        self.assertEqual(int(frame.max()), 0)  # the black frame, not a held one
        self.assertEqual(len(published), len(frames))


class CanvasIndicatorTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def _render(self, corrupted):
        canvas = VideoCanvas()
        canvas.resize(640, 360)
        frame = np.full((180, 320, 3), 60, dtype=np.uint8)
        canvas.set_frame(frame, corrupted=corrupted)
        image = canvas.grab().toImage()
        canvas.close()
        return image

    def test_indicator_is_painted_only_for_corrupted_frames(self):
        marked = _red_mask(self._render(True))
        clean = _red_mask(self._render(False))
        self.assertGreater(int(marked[:60, :200].sum()), 100)
        self.assertEqual(int(clean.sum()), 0)


class MetricsPanelTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_filter_statuses_keep_the_running_chip(self):
        window = MainWindow(None, None)
        try:
            for message, chip in (
                ('Биті кадри · пропускаю (uniform frame)', 'RUNNING'),
                ('Сигнал відновлено', 'RUNNING'),
                ('Сигнал погіршено · прийнято як нову норму', 'SIGNAL DEGRADED'),
                ('Навчання фону · 3/100', 'CALIBRATING'),
                ('Навчання фону скасовано', 'CONNECTED'),
            ):
                window._set_status(message)
                self.assertEqual(window.status_chip.text(), chip, message)
        finally:
            window.close()
            QApplication.processEvents()

    def test_corrupted_frame_counter_is_shown(self):
        window = MainWindow(None, None)
        try:
            window._set_latency_labels({'captured_at': 0.0}, {'corrupted_frames': 7})
            self.assertEqual(window.corrupted_frames_label.text(), '7')
            window._set_latency_labels({'captured_at': 0.0}, {'corrupted_frames': 123456})
            self.assertEqual(window.corrupted_frames_label.text(), '123k')
        finally:
            window.close()
            QApplication.processEvents()


if __name__ == '__main__':
    unittest.main()
