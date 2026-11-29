import unittest

from tests import WatchdogTestCase

import cv2
import numpy as np

from app import DEFAULT_SETTINGS
from frame_processor import MOG2FrameProcessor
from roi import RoiMaskCache, apply_roi_mask, build_roi_mask


class RoiMaskTests(WatchdogTestCase):
    def test_mask_geometry_at_processing_resolutions(self):
        zone = (0.0, 0.0, 400.0 / 1920.0, 300.0 / 1080.0)
        expected = (
            (320, 180, (67, 50)),
            (640, 360, (133, 100)),
        )
        for width, height, (expected_width, expected_height) in expected:
            with self.subTest(size=(width, height)):
                mask = build_roi_mask([zone], width, height)
                x, y, mask_width, mask_height = cv2.boundingRect(mask)
                self.assertEqual((x, y), (0, 0))
                self.assertLessEqual(abs(mask_width - expected_width), 2)
                self.assertLessEqual(abs(mask_height - expected_height), 2)
                self.assertEqual(
                    cv2.countNonZero(mask),
                    mask_width * mask_height,
                )

    def test_cache_rebuilds_only_for_new_zones_or_size(self):
        cache = RoiMaskCache()
        zone = (0.1, 0.1, 0.5, 0.5)
        first = cache.get([zone], 320, 180)
        self.assertIs(first, cache.get([zone], 320, 180))
        self.assertEqual(cache.rebuild_count, 1)

        cache.get([zone], 640, 360)
        self.assertEqual(cache.rebuild_count, 2)

        cache.get([zone, (0.6, 0.6, 0.8, 0.8)], 640, 360)
        self.assertEqual(cache.rebuild_count, 3)

    def test_apply_roi_mask_fills_input_and_clears_foreground(self):
        frame = np.full((4, 6, 3), 120, dtype=np.uint8)
        foreground = np.full((4, 6), 255, dtype=np.uint8)
        zone = (1.0 / 6.0, 1.0 / 4.0, 4.0 / 6.0, 3.0 / 4.0)

        masked_frame, masked_foreground, mask = apply_roi_mask(
            frame, foreground, [zone]
        )

        self.assertIs(masked_frame, frame)
        self.assertIs(masked_foreground, foreground)
        self.assertEqual(int(np.count_nonzero(mask)), 6)
        self.assertEqual(int(np.count_nonzero(frame[1:3, 1:4])), 0)
        self.assertEqual(int(np.count_nonzero(foreground[1:3, 1:4])), 0)
        self.assertEqual(int(np.count_nonzero(foreground[0, :])), 6)

    def test_processor_sets_zones_without_restarting_model_or_warmup(self):
        settings = dict(DEFAULT_SETTINGS, warmup_frames=5)
        processor = MOG2FrameProcessor(settings)
        processor.start_detection()
        model = processor._model
        warmup_count = processor.warmup_count
        cache = processor.roi_mask_cache

        processor.set_roi_zones([(0.7, 0.2, 0.3, 0.1)])
        self.assertIs(processor._model, model)
        self.assertEqual(processor.warmup_count, warmup_count)
        self.assertEqual(processor.roi_zones, [(0.3, 0.1, 0.7, 0.2)])
        self.assertIs(cache, processor.roi_mask_cache)

        processor.set_roi_zones([])
        self.assertEqual(processor.roi_zones, [])


if __name__ == '__main__':
    unittest.main()
