import unittest

from tests import WatchdogTestCase
from unittest.mock import Mock

import numpy as np

from app import DEFAULT_SETTINGS
from frame_processor import OCSortTracker
from ocsort import ASSO_FUNCS, KalmanBoxTracker, OCSort


def detection(step=0):
    x = 10.0 + step * 8.0
    return np.array([[x, 10.0, x + 20.0, 30.0, 0.9]], dtype=np.float32)


def detections(*boxes):
    return np.asarray(
        [[x1, y1, x2, y2, 0.9] for x1, y1, x2, y2 in boxes],
        dtype=np.float32,
    ).reshape(-1, 5)


def permissive(tracker):
    """Restore hit-count-only timing for direct OCSort regression tests."""
    tracker.motion_confirmer.configure(
        min_hits=tracker.min_hits,
        stat_window_min=2,
        stat_window_max=2,
        t_stat_min=0.0,
        min_displacement_bodies=0.0,
        straightness_min=0.0,
        sigma_floor_px=0.0,
    )
    return tracker


def make_ocsort(**kwargs):
    """Build OCSort with the statistical gate disabled for association tests."""
    return permissive(OCSort(**kwargs))


class OCSortRegressionTests(WatchdogTestCase):
    def test_none_update_does_not_register_hit_or_reset_age(self):
        tracker = KalmanBoxTracker(np.array([10.0, 10.0, 30.0, 30.0]))
        tracker.predict()
        history_length = len(tracker.history)

        self.assertEqual(tracker.hits, 1)
        self.assertEqual(tracker.hit_streak, 1)

        tracker.update(None)

        self.assertEqual(tracker.hits, 1)
        self.assertEqual(tracker.hit_streak, 0)
        self.assertEqual(tracker.time_since_update, 1)
        self.assertEqual(len(tracker.history), history_length)

    def test_new_track_waits_for_min_hits_before_output(self):
        tracker = make_ocsort(min_hits=3, max_age=10)
        dets = detection

        # Creation counts as the first hit, so the third consecutive detection
        # is confirmed on the third call.
        for step in range(2):
            output = tracker.update(dets(step))
            self.assertEqual(output.shape, (0, 5))
            self.assertEqual(tracker.get_confirmed_count(), 0)

        output = tracker.update(dets(2))
        self.assertEqual(output.shape, (1, 5))
        self.assertEqual(tracker.get_confirmed_count(), 1)

    def test_confirmed_track_is_returned_while_coasting(self):
        tracker = make_ocsort(min_hits=1, max_age=3)
        dets = detection

        tracker.update(dets(0))  # track created with its first hit
        tracker.update(dets(1))  # confirmed

        output = tracker.update(np.empty((0, 5)))

        self.assertEqual(output.shape, (1, 5))
        self.assertEqual(tracker.get_confirmed_count(), 1)
        alive = tracker.get_alive_confirmed_tracks()
        self.assertEqual(len(alive), 1)
        self.assertTrue(next(iter(alive.values()))['coasting'])

    def test_empty_detections_age_and_retire_tracks(self):
        tracker = make_ocsort(min_hits=1, max_age=2)
        dets = detection

        tracker.update(dets(0))  # track created with its first hit
        self.assertEqual(tracker.update(dets(1)).shape, (1, 5))

        empty = np.empty((0, 5))
        coasting = tracker.update(empty)
        self.assertEqual(coasting.shape, (1, 5))
        self.assertEqual(len(tracker.trackers), 1)
        alive = tracker.get_alive_confirmed_tracks()
        self.assertEqual(len(alive), 1)
        self.assertTrue(next(iter(alive.values()))['coasting'])

        retired = tracker.update(empty)
        self.assertEqual(retired.shape, (0, 5))
        self.assertEqual(len(tracker.trackers), 0)
        self.assertEqual(tracker.get_alive_confirmed_tracks(), {})

    def test_track_dies_after_exactly_max_age_frames(self):
        tracker = make_ocsort(min_hits=1, max_age=3)
        dets = detection

        tracker.update(dets(0))  # track created with its first hit
        tracker.update(dets(1))  # confirmed

        empty = np.empty((0, 5))
        for _ in range(2):
            tracker.update(empty)
            self.assertEqual(len(tracker.trackers), 1)

        tracker.update(empty)
        self.assertEqual(len(tracker.trackers), 0)

    def test_reset_keeps_track_ids_unique(self):
        start_count = KalmanBoxTracker.count
        tracker = make_ocsort(min_hits=1)
        dets = detection

        tracker.update(dets(0))
        first_id = tracker.trackers[0].id
        tracker.reset()
        tracker.update(dets(0))
        second_id = tracker.trackers[0].id

        self.assertGreater(second_id, first_id)
        self.assertEqual(KalmanBoxTracker.count, start_count + 2)


class OCSortAssociationRegressionTests(WatchdogTestCase):
    def test_one_detection_continues_while_second_track_is_lost(self):
        tracker = make_ocsort(min_hits=1, max_age=3, iou_threshold=0.3)

        def both(step):
            dx = step * 8
            return detections((10 + dx, 10, 30 + dx, 30), (100 + dx, 10, 120 + dx, 30))

        tracker.update(both(0))
        initial = tracker.update(both(1))
        initial_ids = [int(value) for value in initial[:, 4]]
        survivor_id = next(
            track_id
            for track_id, box in zip(initial_ids, initial[:, :4])
            if float(box[0]) < 80
        )
        lost_id = next(track_id for track_id in initial_ids if track_id != survivor_id)

        partial = tracker.update(both(2)[:1])

        self.assertIn(survivor_id, [int(value) for value in partial[:, 4]])
        alive = tracker.get_alive_confirmed_tracks()
        self.assertIn(lost_id, alive)
        self.assertTrue(alive[lost_id]['coasting'])

        for step in range(3, 6):
            latest = tracker.update(both(step)[:1])
        self.assertIn(survivor_id, [int(value) for value in latest[:, 4]])
        self.assertNotIn(lost_id, tracker.get_alive_confirmed_tracks())

    def test_all_detections_matched_with_unmatched_tracks_does_not_raise(self):
        tracker = make_ocsort(min_hits=1, max_age=3, iou_threshold=0.3)

        def both(step):
            dx = step * 8
            return detections((10 + dx, 10, 30 + dx, 30), (100 + dx, 10, 120 + dx, 30))

        tracker.update(both(0))
        tracker.update(both(1))

        output = tracker.update(both(2)[:1])

        self.assertEqual(output.shape[0], 2)
        self.assertEqual(tracker.get_confirmed_count(), 2)

    def test_detections_without_tracks_do_not_raise(self):
        tracker = make_ocsort(min_hits=1, max_age=3)

        tracker.update(detections((10, 10, 30, 30)))
        output = tracker.update(detections((18, 10, 38, 30)))

        self.assertEqual(output.shape, (1, 5))
        self.assertEqual(tracker.get_confirmed_count(), 1)

    def test_tracks_without_detections_do_not_raise(self):
        tracker = make_ocsort(min_hits=1, max_age=3)
        tracker.update(detections((10, 10, 30, 30)))
        tracker.update(detections((18, 10, 38, 30)))

        output = tracker.update(np.empty((0, 5), dtype=np.float32))

        self.assertEqual(output.shape, (1, 5))
        alive = tracker.get_alive_confirmed_tracks()
        self.assertEqual(len(alive), 1)
        self.assertTrue(next(iter(alive.values()))['coasting'])

    def test_ct_dist_handles_zero_distance_association_matrix(self):
        tracker = make_ocsort(
            min_hits=1,
            max_age=3,
            iou_threshold=0.3,
            asso_func='ct_dist',
        )

        def frame(step, include_third=True):
            dx = step * 8
            boxes = [
                (10 + dx, 10, 30 + dx, 30),
                (100 + dx, 10, 120 + dx, 30),
            ]
            if include_third:
                boxes.append((200 + dx, 10, 220 + dx, 30))
            return detections(*boxes)

        tracker.update(frame(0))
        tracker.update(frame(1))

        # The first two detections match their tracks; the third detection is
        # unmatched and sits exactly on the third (unmatched) track center.
        output = tracker.update(frame(2, include_third=False))

        self.assertGreater(output.shape[0], 0)
        self.assertEqual(tracker.get_confirmed_count(), 3)

    def test_fast_narrow_object_keeps_one_id(self):
        for width in (10, 20, 40):
            for speed in (0.1, 0.25, 0.5):
                with self.subTest(width=width, speed=speed):
                    tracker = make_ocsort(
                        min_hits=3,
                        max_age=10,
                        iou_threshold=0.3,
                        center_gate_bodies=2.5,
                    )
                    step = max(1, int(round(speed * max(width, 40))))
                    first_confirmation = None
                    ids = []
                    for frame_index in range(1, 9):
                        x = 20.0 + (frame_index - 1) * step
                        output = tracker.update(detections(
                            (x, 50.0, x + width, 90.0)
                        ))
                        if output.size:
                            if first_confirmation is None:
                                first_confirmation = frame_index
                            ids.extend(int(value) for value in output[:, 4])

                    self.assertIsNotNone(first_confirmation, 'object never confirmed')
                    self.assertLessEqual(first_confirmation, 6)
                    self.assertEqual(set(ids), {ids[0]})
                    self.assertEqual(len(tracker.trackers), 1)

    def test_two_fast_objects_keep_distinct_ids_without_churn(self):
        tracker = make_ocsort(
            min_hits=3,
            max_age=10,
            iou_threshold=0.3,
            center_gate_bodies=2.5,
        )
        ids_by_frame = []
        for frame_index in range(1, 9):
            dx = (frame_index - 1) * 20.0
            output = tracker.update(detections(
                (20.0 + dx, 50.0, 30.0 + dx, 90.0),
                (180.0 + dx, 50.0, 220.0 + dx, 90.0),
            ))
            ids_by_frame.append(
                set(int(value) for value in output[:, 4]) if output.size else set()
            )

        confirmed_frames = [frame for frame, ids in enumerate(ids_by_frame, 1) if ids]
        self.assertTrue(confirmed_frames)
        self.assertLessEqual(confirmed_frames[0], 6)
        self.assertEqual(len(set().union(*ids_by_frame)), 2)
        for frame_ids in ids_by_frame:
            if frame_ids:
                self.assertEqual(len(frame_ids), 2)

    def test_randomized_updates_never_raise_or_reuse_ids(self):
        for asso_name in ASSO_FUNCS:
            with self.subTest(asso_func=asso_name):
                tracker = make_ocsort(
                    min_hits=2,
                    max_age=4,
                    iou_threshold=0.3,
                    asso_func=asso_name,
                )
                rng = np.random.default_rng(20261129)
                positions = {
                    0: (20.0, 20.0),
                    1: (160.0, 20.0),
                    2: (90.0, 110.0),
                    3: (250.0, 120.0),
                }
                visible = {slot: True for slot in positions}
                previous_ids = set()
                retired_ids = set()

                for _ in range(500):
                    boxes = []
                    for slot in sorted(positions):
                        if rng.random() < 0.08:
                            visible[slot] = not visible[slot]
                        if not visible[slot]:
                            continue
                        x, y = positions[slot]
                        x = max(0.0, x + float(rng.normal(0.0, 3.0)))
                        y = max(0.0, y + float(rng.normal(0.0, 3.0)))
                        positions[slot] = (x, y)
                        boxes.append((x, y, x + 24.0, y + 24.0))

                    output = tracker.update(detections(*boxes))
                    ids = [int(value) for value in output[:, 4]] if output.size else []
                    self.assertEqual(len(ids), len(set(ids)))
                    self.assertFalse(retired_ids.intersection(ids))
                    retired_ids.update(previous_ids - set(ids))
                    previous_ids = set(ids)


class OCSortWrapperFailureTests(WatchdogTestCase):
    def settings(self):
        return dict(
            DEFAULT_SETTINGS,
            tracker_type='ocsort',
            ocsort_min_hits=1,
            tracker_stat_window_min=2,
            tracker_stat_window_max=2,
            tracker_t_stat_min=0.0,
            tracker_straightness_min=0.0,
            tracker_sigma_floor_px=0.0,
            tracker_min_displacement_bodies=0.0,
        )

    def test_wrapper_carries_last_confirmed_tracks_after_failure(self):
        wrapper = OCSortTracker(self.settings())
        wrapper.update((10, 10, 30, 30), 1)
        first_ids = wrapper.update((18, 10, 38, 30), 2)
        self.assertEqual(len(first_ids), 1)
        first_id = first_ids[0]
        inner = Mock(wraps=wrapper.tracker)

        inner.update.side_effect = RuntimeError('tracker exploded')
        wrapper.tracker = inner

        with self.assertLogs('frame_processor', level='ERROR'):
            carried = wrapper.update((26, 10, 46, 30), 3)

        self.assertEqual(carried, [first_id])
        self.assertEqual(wrapper.get_alive_confirmed_tracks(), {
            first_id: wrapper.get_alive_confirmed_tracks()[first_id],
        })
        self.assertEqual(wrapper.get_confirmed_tracks(), {
            first_id: wrapper.get_confirmed_tracks()[first_id],
        })

    def test_wrapper_strict_mode_reraises_tracker_failure(self):
        wrapper = OCSortTracker(self.settings(), strict=True)
        inner = Mock()
        inner.update.side_effect = RuntimeError('strict failure')
        wrapper.tracker = inner

        with self.assertRaisesRegex(RuntimeError, 'strict failure'):
            wrapper.update((10, 10, 30, 30), 1)


if __name__ == '__main__':
    unittest.main()
