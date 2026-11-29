import unittest

from tests import WatchdogTestCase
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


def detection(x=10.0, step=0):
    x = float(x) + step * 8.0
    return np.array([[x, 10.0, x + 20.0, 30.0, 0.9]], dtype=np.float32)


class TrackingRegressionTests(WatchdogTestCase):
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
        tracker.configure(
            0.3, 0.2, 3, 5,
            max_age=10,
            min_displacement_bodies=0.05,
            t_stat_min=0.0,
            straightness_min=0.0,
            stat_window_min=2,
            stat_window_max=2,
            sigma_floor_px=0.0,
        )

        first_confirmation = None
        confirmed_ids = []
        for frame_idx in range(1, 7):
            x = 100 + (frame_idx - 1) * 8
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
        max_len = max(4, tracker.motion_confirmer.window)
        for track in tracker.tracks:
            self.assertLessEqual(len(track['history']), max_len)

    def test_ocsort_creation_counts_as_first_hit(self):
        tracker = OCSort(min_hits=4, max_age=10)

        tracker.update(detection(step=0))

        self.assertEqual(len(tracker.trackers), 1)
        self.assertEqual(tracker.trackers[0].hits, 1)
        self.assertEqual(tracker.trackers[0].hit_streak, 1)

    def test_ocsort_confirms_after_statistical_window_minimum(self):
        tracker = OCSort(min_hits=3, max_age=10)
        first_confirmation = None

        for frame_idx in range(1, 8):
            output = tracker.update(detection(step=frame_idx - 1))
            if output.shape[0]:
                first_confirmation = frame_idx
                break

        # The shared gate requires max(min_hits, Lmin=4) observations, so the
        # old hit-count-only confirmation on frame 3 is intentionally later.
        self.assertEqual(first_confirmation, 4)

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
            warmup_frames=0,
        ))
        processor.start_detection()
        processor._model = Mock()
        processor._model.apply.return_value = np.zeros((48, 64), dtype=np.uint8)
        processor.mask_pipe = Mock(side_effect=lambda image: image)
        tracker = Mock()
        tracker.get_confirmed_count.return_value = 0
        tracker.get_confirmed_tracks.return_value = {}
        tracker.get_newly_confirmed_ids.return_value = []
        tracker.get_track_states.return_value = []
        tracker.update.return_value = []
        processor.tracker = tracker

        processor.process_frame(
            np.full((48, 64, 3), 50, dtype=np.uint8),
            frame_idx=12,
        )

        tracker.update.assert_called_once_with([], 12)

    def test_crossing_objects_keep_distinct_ids(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        tracker.configure(0.3, 0.2, 3, 5, 10.0)
        ids_by_frame = []

        for frame_idx in range(1, 9):
            left_to_right = (
                100 + 20 * (frame_idx - 1),
                100 + 4 * (frame_idx - 1),
                120 + 20 * (frame_idx - 1),
                120 + 4 * (frame_idx - 1),
            )
            right_to_left = (
                320 - 20 * (frame_idx - 1),
                140 - 4 * (frame_idx - 1),
                340 - 20 * (frame_idx - 1),
                160 - 4 * (frame_idx - 1),
            )
            tracker.update([left_to_right, right_to_left], frame_idx)
            ids_by_frame.append(tuple(track['id'] for track in tracker.tracks))

        first_id, second_id = ids_by_frame[0]
        self.assertEqual(len(set(ids_by_frame[0])), 2)
        for frame_ids in ids_by_frame[1:]:
            self.assertEqual(frame_ids, (first_id, second_id))

    def test_approaching_object_is_confirmed_by_size_growth(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        tracker.configure(0.3, 0.2, 3, 5, 10.0)
        sizes = (20, 26, 34, 44)
        first_confirmation = None

        for frame_idx, size in enumerate(sizes, start=1):
            half = size / 2.0
            box = (150 - half, 150 - half, 150 + half, 150 + half)
            if tracker.update([box], frame_idx):
                first_confirmation = frame_idx
                break

        self.assertIsNotNone(first_confirmation, 'approaching box was never confirmed')
        self.assertLessEqual(first_confirmation, 4)
        self.assertGreaterEqual(sizes[-1] ** 2 / sizes[0] ** 2, 2.0)

    def test_frame_index_gaps_do_not_age_or_break_track(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        tracker.configure(0.3, 0.2, 3, 5, 10.0)

        tracker.update([(100, 100, 120, 120)], 1)
        tracker.update([(280, 100, 300, 120)], 10)

        self.assertEqual(len(tracker.tracks), 1)
        self.assertEqual(tracker.tracks[0]['id'], 1)
        self.assertEqual(tracker.tracks[0]['last_frame'], 10)
        self.assertEqual(tracker.tracks[0]['missed'], 0)


if __name__ == '__main__':
    unittest.main()
