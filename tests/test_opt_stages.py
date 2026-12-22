"""tools.opt.stages: stage definitions and the stage-1 raw-mask pipeline."""

import json
import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import numpy as np

from tools.opt import stages
from tools.opt.replay import recording


def moving_frames(count=50, shape=(90, 120)):
    """Noisy background, a bright square and a darker (shadow-like) band moving."""
    rng = np.random.default_rng(5)
    base = rng.integers(90, 140, shape + (3,)).astype(np.uint8)
    for index in range(count):
        frame = np.clip(base.astype(int) + rng.integers(-3, 4, base.shape), 0, 255).astype(np.uint8)
        x = 5 + 2 * index
        frame[30:50, x:x + 15] = 230
        frame[60:75, x:x + 25] = (frame[60:75, x:x + 25] * 0.6).astype(np.uint8)
        yield frame


class Stage1PipelineTests(WatchdogTestCase):
    def test_stage1_output_equals_the_raw_model_mask(self):
        for algorithm in ('mog2', 'gsoc', 'subsense'):
            with self.subTest(algorithm=algorithm):
                settings = stages.stage_settings(stages.STAGE1, algorithm, {})
                raw = []
                with recording(algorithm, raw):
                    out = list(stages.mask_frames(moving_frames(), algorithm, settings))
                self.assertEqual(len(raw), 50)
                checked = 0
                for (number, mask, model_ms), model_mask in zip(out, raw):
                    if mask is None:                      # warm-up frame
                        continue
                    expected = model_mask
                    if algorithm == 'mog2':               # shadows (127) count as background
                        expected = np.where(model_mask > 200, 255, 0).astype(np.uint8)
                    self.assertTrue(np.array_equal(mask, expected), (algorithm, number))
                    self.assertGreaterEqual(model_ms, 0.0)
                    checked += 1
                self.assertEqual(checked, 50 - settings['warmup_frames'])
                if algorithm == 'mog2':
                    self.assertTrue(any((m == 127).any() for m in raw))   # the shadow case is exercised

    def test_stage1_disables_the_other_modules(self):
        settings = stages.stage_settings(stages.STAGE1, 'gsoc', {'gsoc_alpha': 0.02})
        self.assertFalse(settings['corruption_filter_enabled'])
        self.assertFalse(settings['exposure_guard_enabled'])
        self.assertFalse(settings['wind_stabilization'])
        self.assertEqual((settings['morph_open_size'], settings['morph_close_size']), (0, 0))
        self.assertEqual(settings['gsoc_alpha'], 0.02)
        self.assertEqual(settings['processing_max_dimension'], 320)
        self.assertIs(stages.STAGE1.select.__name__, 'rank')

    def test_stage1_ignores_roi_zones(self):
        settings = stages.stage_settings(stages.STAGE1, 'mog2', {})
        frames = list(moving_frames(40))
        plain = [m for _, m, _ in stages.mask_frames(iter(frames), 'mog2', settings)]
        from unittest import mock
        import frame_processor
        original = frame_processor.BaseProcessor.set_roi_zones
        calls = []

        def spy(self, zones):
            calls.append(zones)
            return original(self, zones)
        with mock.patch.object(frame_processor.BaseProcessor, 'set_roi_zones', spy):
            again = [m for _, m, _ in stages.mask_frames(iter(frames), 'mog2', settings)]
        self.assertEqual(calls, [[]])
        self.assertTrue(all((a is None and b is None) or np.array_equal(a, b) for a, b in zip(plain, again)))


class StageFrameworkTests(WatchdogTestCase):
    def test_stored_min_area_is_read_as_min_area_px(self):
        settings = stages.stage_settings(stages.STAGE3, 'gsoc', {'min_area': 40, 'fill_ratio': 0.2})
        self.assertEqual((settings['min_area_px'], 'min_area' in settings), (40, False))
        self.assertEqual(stages.stage_settings(stages.STAGE3, 'gsoc', {'min_area_px': 20})['min_area_px'], 20)

    def test_stage1_searches_model_keys_and_blur_only(self):
        dims = stages.STAGE1.searched('gsoc')
        self.assertIn('preprocessing_blur_size', dims)
        self.assertIn('gsoc_alpha', dims)
        self.assertNotIn('gsoc_samples', dims)
        self.assertFalse(any(k.startswith(('morph_', 'tracker_', 'min_area')) for k in dims))

    def test_fixed_keys_come_from_the_previous_stage_result(self):
        later = stages.Stage('stage2', previous='stage1', searched=lambda a: {}, disabled={},
                             metric='mask', description='')
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(stages.beam(stages.STAGE1, 'mog2', 'day', folder), [{}])
            with self.assertRaises(FileNotFoundError):
                stages.beam(later, 'mog2', 'day', folder)
            result = {'candidates': [{'params': {'mog2_history': 300}}, {'params': {'mog2_history': 400}}]}
            (Path(folder) / 'stage1_mog2_day.json').write_text(json.dumps(result), encoding='utf-8')
            self.assertEqual(stages.beam(later, 'mog2', 'day', folder),
                             [{'mog2_history': 300}, {'mog2_history': 400}])


if __name__ == '__main__':
    unittest.main()
