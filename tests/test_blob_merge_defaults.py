import unittest

import numpy as np

from tests import WatchdogTestCase

import params
from frame_processor import MOG2FrameProcessor
from library.utils import StageTimer
from tools import eval_events


def _two_solids(gap):
    mask = np.zeros((60, 120), dtype=np.uint8)
    mask[20:40, 10:30] = 255
    mask[20:40, 30 + gap:50 + gap] = 255
    return mask


class BlobMergeDefaultTests(WatchdogTestCase):
    """P0.8 follow-up: merge reach is a registry setting whose default
    restores the pre-P0.8 false-alarm level (controlled experiment)."""

    def _processor(self, **overrides):
        settings = params.default_settings()
        settings.update(overrides)
        return MOG2FrameProcessor(settings)

    def test_registry_exposes_merge_distance_with_restoring_default(self):
        spec = params.PARAM_SPECS['blob_merge_distance']
        self.assertEqual(spec.default, 16)
        self.assertEqual(spec.section, params.PIPELINE_ORDER[8])
        self.assertTrue(spec.new)
        self.assertEqual(spec.unit, 'px')
        self.assertLessEqual(spec.min, 0)
        self.assertGreaterEqual(spec.max, 24)

    def test_merge_distance_tooltip_states_units_and_reach(self):
        tooltip = params.PARAM_SPECS['blob_merge_distance'].tooltip
        self.assertIn('діаметр', tooltip)
        self.assertIn('пікселях обробки', tooltip)
        self.assertIn('мінус 1', tooltip)
        self.assertIn('0 = без злиття', tooltip)

    def test_min_area_tooltip_states_merged_pixel_count_and_scaling(self):
        tooltip = params.PARAM_SPECS['min_area_px'].tooltip
        self.assertIn('злитого блоба', tooltip)
        self.assertIn('кількість пікселів маски', tooltip)
        self.assertIn('1920x1080', tooltip)

    def test_processor_reads_merge_distance_from_settings(self):
        timer = StageTimer()
        mask = _two_solids(10)
        near = self._processor(blob_merge_distance=16)
        near._extract_blobs(mask, timer)
        self.assertEqual(len(near.blobs), 1)
        apart = self._processor(blob_merge_distance=8)
        apart._extract_blobs(mask, timer)
        self.assertEqual(len(apart.blobs), 2)

    def test_default_merge_reach_is_fifteen_pixels(self):
        timer = StageTimer()
        processor = self._processor()
        processor._extract_blobs(_two_solids(15), timer)
        self.assertEqual(len(processor.blobs), 1)
        processor._extract_blobs(_two_solids(16), timer)
        self.assertEqual(len(processor.blobs), 2)

    def test_evaluator_uses_registry_merge_distance(self):
        self.assertEqual(
            eval_events.BASE_SETTINGS['blob_merge_distance'],
            params.PARAM_SPECS['blob_merge_distance'].default,
        )


if __name__ == '__main__':
    unittest.main()
