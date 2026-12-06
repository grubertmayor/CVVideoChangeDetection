import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

from app import DEFAULT_SETTINGS
import params
from frame_processor import SubsenseFrameProcessor


class SubsenseMorphologyTests(WatchdogTestCase):
    def _settings(self, **overrides):
        settings = dict(DEFAULT_SETTINGS)
        settings.update(
            warmup_frames=0,
            preprocessing_blur_size=0,
            morph_open_size=5,
            morph_close_size=9,
            subsense_morph_open_size=1,
            subsense_morph_close_size=1,
        )
        settings.update(overrides)
        return settings

    def _run_processor(self, settings):
        model = Mock()
        mask = np.zeros((48, 64), dtype=np.uint8)
        mask[10:30, 10:30] = 255
        model.apply.return_value = mask
        with patch('frame_processor.create_subsense_model', return_value=model):
            processor = SubsenseFrameProcessor(settings)
            processor.start_detection()
        processor._model = model
        frame = np.full((48, 64, 3), 60, dtype=np.uint8)
        return processor, frame

    def test_uses_generic_morphology_keys_not_legacy_subsense_keys(self):
        settings = self._settings()
        processor, frame = self._run_processor(settings)

        with patch(
            'frame_processor.cv2.morphologyEx',
            side_effect=lambda source, operation, kernel: source,
        ) as morphology:
            processor.process_frame(frame, frame_idx=1)

        operations = [call.args[1] for call in morphology.call_args_list]
        self.assertEqual(
            operations, [cv2.MORPH_OPEN, cv2.MORPH_CLOSE]
        )
        kernel_sizes = [call.args[2].shape[0] for call in morphology.call_args_list]
        self.assertEqual(kernel_sizes, [5, 9])

    def test_zero_disables_both_morphology_operations(self):
        settings = self._settings(morph_open_size=0, morph_close_size=0)
        processor, frame = self._run_processor(settings)

        with patch(
            'frame_processor.cv2.morphologyEx',
            side_effect=lambda source, operation, kernel: source,
        ) as morphology:
            processor.process_frame(frame, frame_idx=1)

        morphology.assert_not_called()

    def test_generic_zero_disables_only_that_operation(self):
        settings = self._settings(morph_open_size=0, morph_close_size=9)
        processor, frame = self._run_processor(settings)

        with patch(
            'frame_processor.cv2.morphologyEx',
            side_effect=lambda source, operation, kernel: source,
        ) as morphology:
            processor.process_frame(frame, frame_idx=1)

        self.assertEqual(
            [call.args[1] for call in morphology.call_args_list],
            [cv2.MORPH_CLOSE],
        )

    def test_migration_prefers_generic_then_legacy_subsense_values(self):
        migrated = params.migrate_morphology_settings(
            {
                'morph_open_size': 3,
                'morph_close_size': 7,
                'subsense_morph_open_size': 15,
                'subsense_morph_close_size': 21,
            }
        )
        self.assertEqual(migrated['morph_open_size'], 3)
        self.assertEqual(migrated['morph_close_size'], 7)

        migrated = params.migrate_morphology_settings(
            {
                'subsense_morph_open_size': 15,
                'subsense_morph_close_size': 21,
            }
        )
        self.assertEqual(migrated['morph_open_size'], 15)
        self.assertEqual(migrated['morph_close_size'], 21)
        self.assertNotIn('subsense_morph_open_size', migrated)            # P2.2: one set of keys

    def test_generic_specs_allow_zero_and_document_odd_even_policy(self):
        for key in ('morph_open_size', 'morph_close_size'):
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertEqual(spec.min, 0)
                self.assertIn('0', spec.what)
                self.assertIn('непар', spec.what.lower())


if __name__ == '__main__':
    unittest.main()
