import inspect
import io
import os
import unittest

from tests import WatchdogTestCase
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np
from PySide6.QtWidgets import QApplication

import app
import frame_processor
from frame_processor import DEFAULT_MOG2_SETTINGS, MOG2FrameProcessor
from library.Blob import Blob


def processor_settings():
    return {
        'background_frames': 3,
        'signal_frames': 2,
        'threshold': 40,
        'min_area_px': 10,
        'tracker_iou_threshold': 0.3,
        'tracker_ioumin_threshold': 0.2,
        'tracker_confirm_n': 1,
        'tracker_confirm_m': 1,
        'tracker_displacement_pct': 0.0,
        'tracker_max_age': 15,
        'alert_cooldown_s': 0.1,
    }


class HotPathTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_processing_core_has_no_image_or_pipeline_wrappers(self):
        self.assertFalse(hasattr(frame_processor, 'Image'))
        self.assertFalse(hasattr(frame_processor, 'FilePipeline'))

        processor = MOG2FrameProcessor(dict(DEFAULT_MOG2_SETTINGS, **processor_settings()))
        for attribute in (
            'mask_pipe',
            'change_detection_pipe',
            'blob_pipe',
            'bg_pipe',
        ):
            self.assertFalse(
                hasattr(processor, attribute),
                '{} should not be in the processing hot path'.format(attribute),
            )

    def test_extract_blobs_accepts_raw_cv2_mask(self):
        processor = MOG2FrameProcessor(dict(DEFAULT_MOG2_SETTINGS, **processor_settings()))
        mask = np.zeros((48, 64), dtype=np.uint8)
        cv2.rectangle(mask, (5, 7), (20, 25), 255, -1)
        timer = Mock()

        processor._extract_blobs(mask, timer)

        self.assertEqual(len(processor.blobs), 1)
        blob = processor.blobs[0]
        self.assertIsInstance(blob, Blob)
        self.assertEqual((blob.minX, blob.minY, blob.maxX, blob.maxY), (5, 7, 21, 26))
        timer.lap.assert_called_once_with('blobs')

    def test_boxes_are_drawn_with_cv2(self):
        frame = np.zeros((32, 48, 3), dtype=np.uint8)

        result = frame_processor.draw_boxes(frame, [(2, 3, 8, 9)])

        self.assertIs(result, frame)
        self.assertEqual(tuple(frame[3, 2]), (100, 255, 100))
        self.assertEqual(tuple(frame[9, 8]), (100, 255, 100))

    def test_settings_version_counter_replaces_settings_hash(self):
        worker = app.CaptureWorker('rtsp', 'rtsp://example', '', {})
        self.assertEqual(worker.settings_version(), 0)

        worker.update_settings({'threshold': 10})
        self.assertEqual(worker.settings_version(), 1)
        worker.update_settings({'threshold': 10})
        self.assertEqual(worker.settings_version(), 1)
        worker.update_settings({'threshold': 11})
        self.assertEqual(worker.settings_version(), 2)

        version, settings = worker.settings_revision()
        self.assertEqual(version, 2)
        self.assertEqual(settings['threshold'], 11)

        for method_name in ('_run_live_source', '_run_video'):
            source = inspect.getsource(getattr(app.CaptureWorker, method_name))
            self.assertNotIn('hash(', source)
            self.assertNotIn('str(sorted(', source)
            self.assertIn('settings_revision()', source)

    def test_perf_logging_is_gated_by_debug_flag(self):
        worker = app.CaptureWorker('rtsp', 'rtsp://example', '', {})
        output = io.StringIO()
        with patch.object(app, 'DEBUG_PERF', False), redirect_stdout(output):
            worker._log_perf(1, 2.0, {'blur': 1.0}, 3.0)
        self.assertEqual(output.getvalue(), '')

        with patch.object(app, 'DEBUG_PERF', True), redirect_stdout(output):
            worker._log_perf(1, 2.0, {'blur': 1.0}, 3.0)
        self.assertIn('[PERF] #0001', output.getvalue())
        self.assertIn('blur 1.0', output.getvalue())

    def test_scaled_blob_is_created_once_at_module_scope(self):
        source = inspect.getsource(app.CaptureWorker._scale_blobs)
        self.assertNotIn('class ScaledBlob', source)
        self.assertTrue(hasattr(app, 'ScaledBlob'))

        blob = Mock(minX=320, minY=240, maxX=640, maxY=480, id=7)
        scaled = app.CaptureWorker._scale_blobs([blob], 640, 480, 320, 240)[0]
        self.assertIsInstance(scaled, app.ScaledBlob)
        self.assertEqual(
            (scaled.minX, scaled.minY, scaled.maxX, scaled.maxY),
            (640, 480, 1280, 960),
        )
        self.assertEqual(scaled.id, 7)


if __name__ == '__main__':
    unittest.main()
