import unittest

import numpy as np

from ocsort import KalmanBoxTracker, OCSort


def detection():
    return np.array([[10.0, 10.0, 30.0, 30.0, 0.9]])


class OCSortRegressionTests(unittest.TestCase):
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
        tracker = OCSort(min_hits=3, max_age=10)
        dets = detection()

        # Creation counts as the first hit, so the third consecutive detection
        # is confirmed on the third call.
        for _ in range(2):
            output = tracker.update(dets)
            self.assertEqual(output.shape, (0, 5))
            self.assertEqual(tracker.get_confirmed_count(), 0)

        output = tracker.update(dets)
        self.assertEqual(output.shape, (1, 5))
        self.assertEqual(tracker.get_confirmed_count(), 1)

    def test_confirmed_track_is_returned_while_coasting(self):
        tracker = OCSort(min_hits=1, max_age=3)
        dets = detection()

        tracker.update(dets)  # track created with its first hit
        tracker.update(dets)  # confirmed

        output = tracker.update(np.empty((0, 5)))

        self.assertEqual(output.shape, (1, 5))
        self.assertEqual(tracker.get_confirmed_count(), 1)
        alive = tracker.get_alive_confirmed_tracks()
        self.assertEqual(len(alive), 1)
        self.assertTrue(next(iter(alive.values()))['coasting'])

    def test_empty_detections_age_and_retire_tracks(self):
        tracker = OCSort(min_hits=1, max_age=2)
        dets = detection()

        tracker.update(dets)  # track created with its first hit
        self.assertEqual(tracker.update(dets).shape, (1, 5))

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
        tracker = OCSort(min_hits=1, max_age=3)
        dets = detection()

        tracker.update(dets)  # track created with its first hit
        tracker.update(dets)  # confirmed

        empty = np.empty((0, 5))
        for _ in range(2):
            tracker.update(empty)
            self.assertEqual(len(tracker.trackers), 1)

        tracker.update(empty)
        self.assertEqual(len(tracker.trackers), 0)

    def test_reset_keeps_track_ids_unique(self):
        start_count = KalmanBoxTracker.count
        tracker = OCSort(min_hits=1)
        dets = detection()

        tracker.update(dets)
        first_id = tracker.trackers[0].id
        tracker.reset()
        tracker.update(dets)
        second_id = tracker.trackers[0].id

        self.assertGreater(second_id, first_id)
        self.assertEqual(KalmanBoxTracker.count, start_count + 2)


if __name__ == '__main__':
    unittest.main()
