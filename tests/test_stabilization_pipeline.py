"""Stabilizer wiring in CaptureWorker: order, re-reference and display overlay."""

import unittest

from tests import WatchdogTestCase

import cv2
import numpy as np
from PySide6.QtWidgets import QApplication

from app import DEFAULT_SETTINGS, CaptureWorker, VideoCanvas
from frame_processor import (
    FrameProcessor,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    SubsenseFrameProcessor,
)
from tests.test_roi_overlay import _bbox, _expected_canvas_rect, _box_mask
from tests.test_stabilizer import textured_scene, view


def worker_settings(**overrides):
    settings = dict(
        DEFAULT_SETTINGS,
        wind_stabilization=True,
        processing_max_dimension=320,
    )
    settings.update(overrides)
    return settings


def make_worker(settings):
    return CaptureWorker('rtsp', 'rtsp://example', '', settings)


class OrderTests(WatchdogTestCase):
    def test_corrupted_frame_never_reaches_the_stabilizer(self):
        settings = worker_settings()
        worker = make_worker(settings)
        processor = MOG2FrameProcessor(settings)
        good = view(textured_scene(), 0, 0)
        detection = worker._stabilized_detection_frame(good, settings, processor)
        self.assertIsNone(detection.corruption_reason)
        reference = worker.stabilizer.reference
        self.assertIsNotNone(reference)

        flat = np.full_like(good, 90)
        detection = worker._stabilized_detection_frame(flat, settings, processor)

        self.assertIsNone(detection.frame)
        self.assertIsNotNone(detection.corruption_reason)
        np.testing.assert_array_equal(worker.stabilizer.reference, reference)

    def test_stabilization_off_returns_the_processing_frame_unchanged(self):
        settings = worker_settings(wind_stabilization=False)
        worker = make_worker(settings)
        processor = MOG2FrameProcessor(settings)
        scene = textured_scene()
        for dx, dy in ((0, 0), (3, -2), (-4, 1)):
            frame = view(scene, dx, dy)
            snapshot = frame.copy()
            detection = worker._stabilized_detection_frame(frame, settings, processor)
            self.assertIs(detection.frame, frame)
            self.assertEqual(detection.shift, (0.0, 0.0))
            self.assertIsNone(detection.corruption_reason)
            np.testing.assert_array_equal(detection.frame, snapshot)

    def test_zero_shift_overlay_matches_the_pre_stabilizer_box_mapping(self):
        worker = make_worker(worker_settings(wind_stabilization=False))
        source = np.zeros((1080, 1920, 3), dtype=np.uint8)
        processing = np.zeros((180, 320, 3), dtype=np.uint8)
        boxes = [(10, 20, 50, 70), (100.6, 33.2, 140.9, 90.4)]
        expected = [
            (blob.minX, blob.minY, blob.maxX, blob.maxY, None)      # no track ids given
            for blob in worker._scale_blobs(
                worker._boxes_as_blobs(boxes), 1920, 1080, 320, 180
            )
        ]
        self.assertEqual(
            worker._overlay_boxes_for(boxes, source, processing, (0.0, 0.0)),
            expected,
        )


class RereferenceTests(WatchdogTestCase):
    LIMIT = 4

    def _bump_after_warmup(self, processor_class):
        settings = worker_settings(
            stabilization_rereference_frames=self.LIMIT,
            warmup_frames=10,
            background_frames=3,
        )
        worker = make_worker(settings)
        processor = processor_class(settings)
        if processor_class is FrameProcessor:
            processor.start_calibration(3)
        else:
            processor.start_detection()
        scene = textured_scene(margin=80)
        reference = view(scene, 0, 0, margin=80)
        worker._stabilized_detection_frame(reference, settings, processor)
        for _ in range(12):  # finish the initial warm-up / background build
            processor.process_frame(reference.copy())
        self.assertTrue(processor.detection_enabled)
        self.assertFalse(processor.warmup_active)
        model_before = getattr(processor, '_model', None)

        bumped = view(scene, 0.15 * 320, 0, margin=80)
        results = [
            worker._stabilized_detection_frame(bumped.copy(), settings, processor)
            for _ in range(self.LIMIT)
        ]
        self.assertEqual(
            [result.rereferenced for result in results],
            [False] * (self.LIMIT - 1) + [True],
        )
        self.assertEqual(processor.scene_resets, 1)
        return processor, model_before

    def test_online_models_are_recreated_and_warm_up_restarts(self):
        for processor_class in (
            MOG2FrameProcessor, GSOCFrameProcessor, SubsenseFrameProcessor
        ):
            with self.subTest(processor=processor_class.__name__):
                processor, model_before = self._bump_after_warmup(processor_class)
                self.assertTrue(processor.warmup_active)
                self.assertEqual(processor.warmup_count, 0)
                self.assertIsNot(processor._model, model_before)

    def test_legacy_background_is_rebuilt(self):
        processor, _ = self._bump_after_warmup(FrameProcessor)
        self.assertTrue(processor.calibration_active)
        self.assertFalse(processor.detection_enabled)
        self.assertIsNone(processor.background)


class VideoLoopTests(WatchdogTestCase):
    def test_video_loop_runs_with_stabilization_and_corrupted_frames(self):
        import tempfile
        from pathlib import Path

        scene = textured_scene()
        frames = []
        for index in range(30):
            if index in (12, 20):
                frames.append(np.full((HEIGHT_PX, WIDTH_PX, 3), 90, np.uint8))
            else:
                frames.append(view(scene, 3 * np.sin(index), 2 * np.cos(index)))
        # The legacy algorithm ('cvvideochange') is not covered: its video path
        # calls a missing FrameProcessor.initialize_background (pre-existing).
        for algorithm in ('mog2', 'gsoc'):
            with self.subTest(algorithm=algorithm), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / 'jitter.avi'
                writer = cv2.VideoWriter(
                    str(source), cv2.VideoWriter_fourcc(*'MJPG'), 10, (WIDTH_PX, HEIGHT_PX)
                )
                if not writer.isOpened():
                    self.skipTest('MJPG video encoding is unavailable.')
                for frame in frames:
                    writer.write(frame)
                writer.release()
                output = Path(folder) / 'out.avi'
                settings = worker_settings(
                    background_frames=5,
                    warmup_frames=3,
                )
                worker = CaptureWorker(
                    'video', str(source), str(output), settings, algorithm=algorithm
                )
                errors, statuses = [], []
                worker.errorOccurred.connect(errors.append)
                worker.statusChanged.connect(statuses.append)
                worker.run()
                self.assertEqual(errors, [])
                self.assertIsNotNone(worker.stabilizer.reference)
                # Two separate uniform frames: one state change each way.
                self.assertEqual(
                    sum(status.startswith('Биті кадри · пропускаю') for status in statuses), 2
                )
                self.assertEqual(statuses.count('Сигнал відновлено'), 2)
                self.assertEqual(worker.take_metrics()['corrupted_frames'], 2)
                capture = cv2.VideoCapture(str(output))
                self.assertEqual(int(capture.get(cv2.CAP_PROP_FRAME_COUNT)), len(frames))
                capture.release()


WIDTH_PX = 320
HEIGHT_PX = 240


class DisplayAlignmentTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_box_from_stabilized_frame_lands_on_object_in_raw_display(self):
        settings = worker_settings()
        worker = make_worker(settings)
        processor = MOG2FrameProcessor(settings)
        scene = (textured_scene(width=640, height=480, margin=80) * 0.7).astype(np.uint8)

        def raw_frame(dx, dy, with_object):
            frame = view(scene, dx, dy, width=640, height=480, margin=80)
            if with_object:
                frame[200:280, 300:360] = 255
            return frame

        reference_raw = raw_frame(0, 0, False)
        worker._stabilized_detection_frame(
            worker._prepare_processing_frame(reference_raw, 320), settings, processor
        )
        raw = raw_frame(12, 8, True)  # camera shake: content moved by (12, 8) display px
        processing = worker._prepare_processing_frame(raw, 320)
        detection = worker._stabilized_detection_frame(processing, settings, processor)
        aligned, shift = detection.frame, detection.shift
        self.assertAlmostEqual(shift[0], 6.0, delta=0.5)
        self.assertAlmostEqual(shift[1], 4.0, delta=0.5)

        ys, xs = np.where(cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY) > 240)
        detected = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
        overlay = worker._overlay_boxes_for([detected], raw, aligned, shift)

        canvas = VideoCanvas()
        canvas.resize(640, 480)
        canvas.show()
        QApplication.processEvents()
        try:
            canvas.set_frame(raw, overlay_boxes=overlay)
            drawn = _bbox(_box_mask(canvas))
            expected = _expected_canvas_rect(canvas, raw, (300, 200, 360, 280))
        finally:
            canvas.close()
            QApplication.processEvents()
        self.assertIsNotNone(drawn)
        print('\noverlay box on canvas {} vs object {}'.format(drawn, expected))
        for actual, wanted in zip(drawn, expected):
            self.assertLessEqual(abs(actual - wanted), 4)


if __name__ == '__main__':
    unittest.main()
