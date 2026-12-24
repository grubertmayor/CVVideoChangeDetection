import unittest

from tests import WatchdogTestCase
from tests.tracking_helpers import ByHits
from unittest.mock import Mock

import numpy as np

from app import DEFAULT_SETTINGS
from frame_processor import (
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    OCSortTracker,
    SimpleTracker,
    SubsenseFrameProcessor,
)
from ocsort import ASSO_FUNCS, OCSort


def detection(x=10.0, step=0):
    x = float(x) + step * 4.0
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
        tracker.motion_confirmer = ByHits(min_hits=3)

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

        for frame_idx in range(1, 13):
            x = 100 + (3 if frame_idx % 2 == 0 else 0)
            self.assertEqual(
                tracker.update([(x, 100, x + 20, 120)], frame_idx),
                [],
            )

    def test_static_box_is_never_confirmed(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)

        for frame_idx in range(1, 9):
            self.assertEqual(
                tracker.update([(100, 100, 120, 120)], frame_idx),
                [],
            )

    def test_fast_mover_keeps_one_id(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        width = 20
        step = int(1.5 * width)

        for frame_idx in range(1, 6):
            x = 100 + (frame_idx - 1) * step
            tracker.update([(x, 100, x + width, 120)], frame_idx)
            self.assertEqual([track['id'] for track in tracker.tracks], [1])

    def test_empty_middle_frame_keeps_fast_moving_track(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        width = 20
        step = int(1.5 * width)

        tracker.update([(100, 100, 120, 120)], 1)
        tracker.update([(130, 100, 150, 120)], 2)
        self.assertEqual(tracker.update([], 3), [])
        tracker.update([(160, 100, 180, 120)], 4)

        self.assertEqual(len(tracker.tracks), 1)
        self.assertEqual(tracker.tracks[0]['id'], 1)

    def test_a_track_keeps_what_the_proof_needs_and_no_more(self):
        tracker = SimpleTracker()
        for frame_idx in range(1, 400):
            tracker.update([(100, 100, 120, 120)], frame_idx, frame_idx / 25.0)

        times = tracker.get_track_states()[0]['times']
        self.assertAlmostEqual(times[-1] - times[0], tracker.motion_confirmer.history_s, delta=0.1)

    def test_ocsort_creation_counts_as_first_hit(self):
        tracker = OCSort(min_hits=4, max_age=10)

        tracker.update(detection(step=0))

        self.assertEqual(len(tracker.trackers), 1)
        self.assertEqual(tracker.trackers[0].hits, 1)
        self.assertEqual(tracker.trackers[0].missed, 0)

    def test_ocsort_confirms_a_fast_object_in_the_shortest_window(self):
        tracker = OCSort(min_hits=3, max_age=10)
        confirmed_after = next((index for index in range(16)
                                if len(tracker.update(detection(step=index), index / 25.0))), None)

        # 5 bodies per second: proven inside the shortest window
        self.assertIsNotNone(confirmed_after)
        self.assertLessEqual(confirmed_after / 25.0, 0.4)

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
        self.assertEqual(len(detections), 0)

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

        tracker.update.assert_called_once()
        self.assertEqual(tracker.update.call_args.args[:2], ([], 12))

    def test_crossing_objects_keep_distinct_ids(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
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

    def test_time_without_frames_does_not_age_or_break_a_track(self):
        tracker = SimpleTracker()
        tracker.set_frame_size(640, 480)
        for index in range(4):
            tracker.update([(100 + 2 * index, 100, 120 + 2 * index, 120)], index + 1, index / 25.0)
        tracker.update([(136, 100, 156, 120)], 5, 3 / 25.0 + 0.6)       # 15 frame periods later, 50 px/s all the way

        self.assertEqual([track['id'] for track in tracker.tracks], [1])
        self.assertEqual(tracker.tracks[0]['missed'], 0)


if __name__ == '__main__':
    unittest.main()
