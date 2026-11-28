import unittest
from unittest.mock import Mock

import numpy as np

from app import DEFAULT_SETTINGS
from frame_processor import (
    FrameProcessor,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    OCSortTracker,
    SimpleTracker,
    SubsenseFrameProcessor,
)
from ocsort import ASSO_FUNCS, OCSort


def detection(x=10.0):
    return np.array([[x, 10.0, x + 20.0, 30.0, 0.9]])


class TrackingRegressionTests(unittest.TestCase):
    def settings(self, **overrides):
        values = dict(DEFAULT_SETTINGS)
        values.update(overrides)
        return values

    def test_simple_tracker_accepts_frame_index(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)

        self.assertEqual(tracker.update([(10, 10, 30, 30)], 7), [])

    def test_moving_box_is_confirmed_within_four_frames(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        tracker.configure(0.3, 0.2, 3, 5, 10.0)

        first_confirmation = None
        confirmed_ids = []
        for frame_idx in range(1, 7):
            x = 100 + (frame_idx - 1) * 40
            confirmed_ids = tracker.update([(x, 100, x + 20, 120)], frame_idx)
            if confirmed_ids:
                first_confirmation = frame_idx
                break

        self.assertIsNotNone(first_confirmation, 'moving box was never confirmed')
        self.assertLessEqual(first_confirmation, 4)
        self.assertEqual(confirmed_ids, [1])

    def test_oscillating_box_is_never_confirmed(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        tracker.configure(0.3, 0.2, 3, 5, 10.0)

        for frame_idx in range(1, 13):
            x = 100 + (3 if frame_idx % 2 == 0 else 0)
            self.assertEqual(
                tracker.update([(x, 100, x + 20, 120)], frame_idx),
                [],
            )

    def test_static_box_is_never_confirmed(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        tracker.configure(0.3, 0.2, 3, 5, 10.0)

        for frame_idx in range(1, 9):
            self.assertEqual(
                tracker.update([(100, 100, 120, 120)], frame_idx),
                [],
            )

    def test_fast_mover_keeps_one_id(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        tracker.configure(0.3, 0.2, 3, 5, 10.0)
        width = 20
        step = int(1.5 * width)

        for frame_idx in range(1, 6):
            x = 100 + (frame_idx - 1) * step
            tracker.update([(x, 100, x + width, 120)], frame_idx)
            self.assertEqual([track['id'] for track in tracker.tracks], [1])

    def test_empty_middle_frame_keeps_fast_moving_track(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        tracker.configure(0.3, 0.2, 3, 5, 10.0)
        width = 20
        step = int(1.5 * width)

        tracker.update([(100, 100, 120, 120)], 1)
        tracker.update([(130, 100, 150, 120)], 2)
        self.assertEqual(tracker.update([], 3), [])
        tracker.update([(160, 100, 180, 120)], 4)

        self.assertEqual(len(tracker.tracks), 1)
        self.assertEqual(tracker.tracks[0]['id'], 1)

    def test_tracker_history_is_bounded(self):
        tracker = SimpleTracker()
        tracker.configure(0.3, 0.2, 3, 4, 10.0)

        for frame_idx in range(1, 21):
            tracker.update([(100, 100, 120, 120)], frame_idx)

        self.assertTrue(tracker.tracks)
        for track in tracker.tracks:
            self.assertLessEqual(len(track['history']), 4)

    def test_ocsort_creation_counts_as_first_hit(self):
        tracker = OCSort(min_hits=4, max_age=10)

        tracker.update(detection())

        self.assertEqual(len(tracker.trackers), 1)
        self.assertEqual(tracker.trackers[0].hits, 1)
        self.assertEqual(tracker.trackers[0].hit_streak, 1)

    def test_ocsort_confirms_on_nth_consecutive_detection(self):
        tracker = OCSort(min_hits=3, max_age=10)
        first_confirmation = None

        for frame_idx in range(1, 6):
            output = tracker.update(detection())
            if output.shape[0]:
                first_confirmation = frame_idx
                break

        self.assertEqual(first_confirmation, 3)
        self.assertLessEqual(first_confirmation, 4)

    def test_ocsort_wrapper_calls_tracker_on_empty_detections(self):
        wrapper = OCSortTracker(self.settings(tracker_type='ocsort'))
        inner = Mock()
        inner.update.return_value = np.empty((0, 5))
        inner.get_confirmed_count.return_value = 0
        wrapper.tracker = inner

        result = wrapper.update([], 7)

        self.assertEqual(result, [])
        inner.update.assert_called_once()
        detections = inner.update.call_args.args[0]
        self.assertEqual(detections.shape, (0, 5))

    def test_ocsort_wrapper_logs_repeated_failures_once(self):
        wrapper = OCSortTracker(self.settings(tracker_type='ocsort'))
        inner = Mock()
        inner.update.side_effect = RuntimeError('tracker exploded')
        wrapper.tracker = inner

        with self.assertLogs('frame_processor', level='ERROR') as captured:
            wrapper.update([(10, 10, 30, 30)], 1)
            wrapper.update([(10, 10, 30, 30)], 2)

        errors = [record for record in captured.records if 'OC-SORT' in record.getMessage()]
        self.assertEqual(len(errors), 1)

    def test_ocsort_association_function_updates_at_runtime(self):
        wrapper = OCSortTracker(self.settings(tracker_type='ocsort'))
        self.assertIs(wrapper.tracker.asso_func, ASSO_FUNCS['iou'])

        wrapper.update_settings(self.settings(
            tracker_type='ocsort',
            ocsort_asso_func='ct_dist',
        ))

        self.assertIs(wrapper.tracker.asso_func, ASSO_FUNCS['ct_dist'])

    def test_runtime_tracker_switching_for_all_processors(self):
        simple_settings = self.settings(tracker_type='simple')
        ocsort_settings = self.settings(tracker_type='ocsort')
        for processor_class in (
            FrameProcessor,
            MOG2FrameProcessor,
            GSOCFrameProcessor,
            SubsenseFrameProcessor,
        ):
            with self.subTest(processor=processor_class.__name__):
                processor = processor_class(simple_settings)
                self.assertIsInstance(processor.tracker, SimpleTracker)

                processor.update_settings(ocsort_settings)
                self.assertIsInstance(processor.tracker, OCSortTracker)

                processor.update_settings(simple_settings)
                self.assertIsInstance(processor.tracker, SimpleTracker)

    def test_processors_pass_frame_index_to_tracker(self):
        processor = MOG2FrameProcessor(dict(
            DEFAULT_SETTINGS,
            preprocessing_blur_size=0,
            mog2_detect_shadows=False,
        ))
        processor.start_detection()
        processor._model = Mock()
        processor._model.apply.return_value = np.zeros((48, 64), dtype=np.uint8)
        processor.mask_pipe = Mock(side_effect=lambda image: image)
        tracker = Mock()
        tracker.get_confirmed_count.return_value = 0
        tracker.update.return_value = []
        processor.tracker = tracker

        processor.process_frame(
            np.full((48, 64, 3), 50, dtype=np.uint8),
            frame_idx=12,
        )

        tracker.update.assert_called_once_with([], 12)


if __name__ == '__main__':
    unittest.main()
