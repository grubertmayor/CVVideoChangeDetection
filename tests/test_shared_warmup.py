import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock, patch

import numpy as np

from app import DEFAULT_SETTINGS
import params
from frame_processor import (
    DEFAULT_GSOC_SETTINGS,
    DEFAULT_MOG2_SETTINGS,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    SubsenseFrameProcessor,
)


class SharedWarmupTests(WatchdogTestCase):
    def _settings(self, warmup_frames=4):
        settings = dict(DEFAULT_SETTINGS)
        settings.update(
            signal_frames=2,
            min_area_px=10,
            tracker_confirm_n=1,
            tracker_confirm_m=1,
            tracker_displacement_pct=0.0,
            warmup_frames=warmup_frames,
            gsoc_warmup_frames=1,
            background_frames=99,
        )
        return settings

    def test_shared_key_is_authoritative_for_all_online_processors(self):
        settings = self._settings()
        model = Mock()
        model.apply.return_value = np.zeros((48, 64), dtype=np.uint8)
        with patch(
            'frame_processor.create_subsense_model', return_value=model
        ):
            processors = {
                'mog2': MOG2FrameProcessor(settings),
                'gsoc': GSOCFrameProcessor(settings),
                'subsense': SubsenseFrameProcessor(settings),
            }

        for name, processor in processors.items():
            with self.subTest(algorithm=name):
                self.assertEqual(processor.warmup_target, 4)

    def test_no_alerts_during_first_n_frames_and_alert_possible_on_n_plus_one(self):
        settings = self._settings(warmup_frames=2)
        settings['preprocessing_blur_size'] = 0
        processor = MOG2FrameProcessor(settings)
        processor.start_detection()
        zeros = np.zeros((48, 64), dtype=np.uint8)
        full = np.full((48, 64), 255, dtype=np.uint8)
        model = Mock()
        model.apply.side_effect = [zeros, zeros, full]
        processor._model = model
        tracker = Mock()
        tracker.update.return_value = []
        tracker.get_alive_confirmed_tracks.return_value = {
            1: {'box': (1, 1, 20, 20), 'coasting': False}
        }
        tracker.get_confirmed_tracks.return_value = {}
        tracker.get_newly_confirmed_ids.return_value = [1]
        tracker.get_confirmed_count.return_value = 1
        processor.tracker = tracker
        frame = np.full((48, 64, 3), 50, dtype=np.uint8)

        first = processor.process_frame(frame, frame_idx=1)
        second = processor.process_frame(frame, frame_idx=2)

        self.assertTrue(first['calibrating'])
        self.assertFalse(second['calibrating'])
        self.assertFalse(first['new_alert'])
        self.assertFalse(second['new_alert'])
        self.assertEqual(tracker.update.call_count, 0)

        third = processor.process_frame(frame, frame_idx=3)

        self.assertFalse(third['calibrating'])
        self.assertTrue(third['new_alert'])
        self.assertEqual(tracker.update.call_count, 1)

    def test_default_warmup_is_shared_across_algorithm_settings(self):
        self.assertEqual(DEFAULT_MOG2_SETTINGS['warmup_frames'], 30)
        self.assertEqual(DEFAULT_GSOC_SETTINGS['warmup_frames'], 30)
        self.assertEqual(DEFAULT_SETTINGS['warmup_frames'], 30)
        self.assertNotIn('gsoc_warmup_frames', DEFAULT_GSOC_SETTINGS)

    def test_migration_prefers_new_key_then_gsoc_then_background(self):
        self.assertEqual(
            params.migrate_warmup_settings(
                {
                    'warmup_frames': 5,
                    'gsoc_warmup_frames': 7,
                    'background_frames': 9,
                }
            )['warmup_frames'],
            5,
        )
        self.assertEqual(
            params.migrate_warmup_settings(
                {'gsoc_warmup_frames': 7, 'background_frames': 9}
            )['warmup_frames'],
            7,
        )
        self.assertEqual(
            params.migrate_warmup_settings({'background_frames': 9})[
                'warmup_frames'
            ],
            9,
        )

    def test_migration_preserves_legacy_keys(self):
        original = {'background_frames': 9, 'gsoc_warmup_frames': 7}
        migrated = params.migrate_warmup_settings(original)
        self.assertEqual(migrated['background_frames'], 9)
        self.assertEqual(migrated['gsoc_warmup_frames'], 7)
        self.assertIsNot(migrated, original)


if __name__ == '__main__':
    unittest.main()
