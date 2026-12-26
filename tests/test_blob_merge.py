import statistics
import time
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

from tests import WatchdogTestCase

from frame_processor import DEFAULT_MOG2_SETTINGS, MOG2FrameProcessor, extract_blobs
from library import Blob as blob_module
from library.Blob import Blob
from library.utils import filter_blobs
import params
from tools import eval_events


def speck_settings(**overrides):
    settings = {
        'background_frames': 3,
        'signal_frames': 2,
        'threshold': 40,
        'min_area_px': 10,
        'fill_ratio': 0.0,
        'max_area': 0,
        'tracker_iou_threshold': 0.3,
        'tracker_ioumin_threshold': 0.2,
        'tracker_confirm_n': 1,
        'tracker_confirm_m': 1,
        'tracker_max_age': 15,
        'alert_cooldown_s': 0.1,
    }
    settings.update(overrides)
    return settings


def two_specks(gap, y=10, x=10, width=1, height=1):
    mask = np.zeros((40, 80), dtype=np.uint8)
    left = (x, y, x + width, y + height)
    right_x = x + width + gap
    right = (right_x, y, right_x + width, y + height)
    cv2.rectangle(mask, (left[0], left[1]), (left[2] - 1, left[3] - 1), 255, -1)
    cv2.rectangle(mask, (right[0], right[1]), (right[2] - 1, right[3] - 1), 255, -1)
    return mask, left, right


class BlobMergeTests(WatchdogTestCase):
    def test_few_blobs_are_the_same_as_by_sorting_all_pixels(self):
        """S15: the fast way for a usual frame gives the same boxes, areas, fill and order as the slow one."""
        random = np.random.default_rng(7)

        def described(mask, distance, area):
            return [(b.minX, b.minY, b.maxX, b.maxY, b.width, b.height, b.area, b.fill, b.id, b.light, b.contours)
                    for b in extract_blobs(mask, distance, area)]

        seen = set()
        for number in range(120):
            mask = np.zeros((90, 160), np.uint8)
            for _ in range(int(random.integers(0, 40 if number % 4 == 0 else 8))):
                x, y = int(random.integers(0, 160)), int(random.integers(0, 90))
                cv2.circle(mask, (x, y), int(random.integers(0, 9)), 255, -1)
            for distance, area in ((16, 80), (0, None), (8, 1)):
                fast = described(mask, distance, area)
                with patch.object(blob_module, '_FEW', -1):
                    self.assertEqual(fast, described(mask, distance, area))
                seen.add(len(fast) > blob_module._FEW)
        self.assertEqual(seen, {False, True})                   # both ways were taken

    def test_merge_gap_threshold_and_original_pixel_bbox(self):
        near, left, right = two_specks(6)
        blobs = extract_blobs(near, min_distance=8)
        self.assertEqual(len(blobs), 1)
        blob = blobs[0]
        self.assertEqual(
            (blob.minX, blob.minY, blob.maxX, blob.maxY),
            (left[0], left[1], right[2], right[3]),
        )
        self.assertEqual(blob.area, 2)
        self.assertAlmostEqual(blob.fill, 2.0 / (8.0 * 1.0))

        far, _, _ = two_specks(12)
        self.assertEqual(len(extract_blobs(far, min_distance=8)), 2)

    def test_zero_min_distance_does_not_merge_separate_components(self):
        mask, _, _ = two_specks(6)
        self.assertEqual(len(extract_blobs(mask, min_distance=0)), 2)

    def test_fragments_above_combined_min_area_survive_merge(self):
        mask, _, _ = two_specks(6, x=10, y=10, width=3, height=2)
        blobs = extract_blobs(mask, min_distance=8, min_area=10)
        self.assertEqual(len(blobs), 1)
        self.assertEqual(blobs[0].area, 12)
        self.assertEqual((blobs[0].minX, blobs[0].minY), (10, 10))

    def test_min_area_is_not_applied_to_fragments_before_merge(self):
        mask, _, _ = two_specks(6, x=10, y=10, width=2, height=2)
        blobs = extract_blobs(mask, min_distance=8, min_area=7)
        self.assertEqual(len(blobs), 1)
        self.assertEqual(blobs[0].area, 8)

    def test_thin_diagonal_line_is_rejected_by_fill_ratio(self):
        mask = np.zeros((40, 40), dtype=np.uint8)
        for index in range(20):
            mask[5 + index, 5 + index] = 255
        processor = MOG2FrameProcessor(dict(DEFAULT_MOG2_SETTINGS, **speck_settings(fill_ratio=0.6)))
        processor.blobs[:] = extract_blobs(mask, min_distance=0, min_area=10)
        self.assertEqual(len(processor.blobs), 1)
        self.assertLess(processor.blobs[0].fill, 0.1)
        processor._filter_blobs(
            np.zeros((40, 40, 3), dtype=np.uint8), Mock()
        )
        self.assertEqual(processor.blobs, [])

    def test_solid_box_passes_fill_ratio(self):
        mask = np.zeros((40, 40), dtype=np.uint8)
        cv2.rectangle(mask, (5, 5), (14, 14), 255, -1)
        processor = MOG2FrameProcessor(dict(DEFAULT_MOG2_SETTINGS, **speck_settings(fill_ratio=0.6)))
        processor.blobs[:] = extract_blobs(mask, min_distance=0, min_area=10)
        processor._filter_blobs(
            np.zeros((40, 40, 3), dtype=np.uint8), Mock()
        )
        self.assertEqual(len(processor.blobs), 1)

    def test_max_area_uses_mask_area_not_bounding_box(self):
        mask = np.zeros((40, 40), dtype=np.uint8)
        for index in range(20):
            mask[5 + index, 5 + index] = 255
        blobs = extract_blobs(mask, min_distance=0, min_area=10)
        self.assertEqual(len(blobs), 1)
        self.assertGreater(blobs[0].width * blobs[0].height, blobs[0].area)
        kept = filter_blobs(blobs, 160, 0.0)
        self.assertEqual(kept, blobs)

    def test_400_specks_on_320x180_stay_under_three_ms(self):
        mask = np.zeros((180, 320), dtype=np.uint8)
        for row in range(20):
            for column in range(20):
                mask[3 + row * 9, 3 + column * 15] = 255
        for _ in range(5):
            extract_blobs(mask, min_distance=8)
        samples = []
        for _ in range(20):
            started = time.perf_counter()
            extract_blobs(mask, min_distance=8)
            samples.append((time.perf_counter() - started) * 1000.0)
        median_ms = statistics.median(samples)
        print('400 specks 320x180 median: {:.3f} ms'.format(median_ms))
        self.assertLess(median_ms, 3.0)

    def test_area_units_are_documented_in_processing_pixels(self):
        min_spec = params.PARAM_SPECS['min_area_px']
        max_spec = params.PARAM_SPECS['max_area']
        fill_spec = params.PARAM_SPECS['fill_ratio']
        self.assertIn('пікселі кадру обробки', min_spec.tooltip)
        self.assertNotIn('source pixels', min_spec.tooltip)
        self.assertIn('відсотком площі кадру', max_spec.tooltip)
        self.assertIn('пікселі маски / площа рамки', fill_spec.tooltip)

        settings = {'min_area_px': 20, 'processing_max_dimension': 320}
        for width, height in ((1280, 720), (640, 360)):
            clip_settings, _ = eval_events.clip_processing(settings, width, height)
            self.assertEqual(clip_settings['min_area_px'], 20)

    def test_blob_keeps_legacy_constructor_api(self):
        mask = np.zeros((20, 20), dtype=np.uint8)
        cv2.rectangle(mask, (2, 3), (7, 9), 255, -1)
        contours, _ = cv2.findContours(
            mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )
        blob = Blob([contours[0]])
        self.assertEqual((blob.minX, blob.minY, blob.maxX, blob.maxY), (2, 3, 8, 10))
        self.assertGreater(blob.area, 0)
        self.assertGreaterEqual(blob.fill, 0.0)

    def test_alert_details_carry_blob_metrics_at_confirmation(self):
        mask = np.zeros((40, 40), dtype=np.uint8)
        for index in range(20):
            mask[5 + index, 5 + index] = 255
        processor = MOG2FrameProcessor(dict(DEFAULT_MOG2_SETTINGS, **speck_settings()))
        processor.blobs[:] = extract_blobs(mask, min_distance=0, min_area=10)
        blob = processor.blobs[0]
        detail = {
            'frame': 1,
            'id': 1,
            'box': (blob.minX, blob.minY, blob.maxX, blob.maxY),
            'new': True,
            'confirmed': True,
            'metrics': {},
        }
        processor.alert_details[:] = [detail]

        processor._attach_blob_diagnostics(
            np.zeros((40, 40, 3), dtype=np.uint8)
        )

        self.assertEqual(detail['area_px'], 20)
        self.assertEqual(detail['frame_pixels'], 1600)
        self.assertEqual(detail['bbox_width'], 20)
        self.assertEqual(detail['bbox_height'], 20)
        self.assertLess(detail['fill_ratio'], 0.1)
        self.assertAlmostEqual(detail['area_pct_frame'], 1.25)


if __name__ == '__main__':
    unittest.main()
