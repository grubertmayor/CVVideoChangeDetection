import unittest

from tests import WatchdogTestCase

from frame_processor import StickyIdentityTracker
from motion_confirmer import MotionConfirmer


def permissive_confirmer(straightness_min=0.0, stat_window_max=6):
    return MotionConfirmer(
        min_hits=2,
        stat_window_min=2,
        stat_window_max=stat_window_max,
        t_stat_min=0.0,
        min_displacement_bodies=0.05,
        straightness_min=straightness_min,
        sigma_floor_px=0.0,
        max_step_bodies=10.0,
    )


class StickyIdentityTrackerTests(WatchdogTestCase):
    def test_continuation_reuses_the_alerted_identity(self):
        tracker = StickyIdentityTracker(max_age=8, confirmer=permissive_confirmer())
        first = tracker.observe(
            1, (4, 8, 16, 20), {1: (4, 8, 16, 20)}, 1, True
        )
        self.assertEqual(first['id'], 1)
        self.assertTrue(first['new'])

        for frame_index in (2, 3, 4, 5):
            decision = tracker.observe(
                1, None, {}, frame_index, False, coasting=True
            )
            self.assertFalse(decision['new'])

        resumed = tracker.observe(
            2, (8, 8, 20, 20), {6: (8, 8, 20, 20)}, 6, True
        )
        self.assertEqual(resumed['id'], first['id'])
        self.assertFalse(resumed['new'])
        self.assertTrue(resumed['confirmed'])
        self.assertEqual(tracker.alert_details[-1]['reason'], 'same identity')

    def test_paused_mover_does_not_raise_a_second_alert(self):
        tracker = StickyIdentityTracker(max_age=8, confirmer=permissive_confirmer())
        tracker.observe(1, (4, 8, 16, 20), {1: (4, 8, 16, 20)}, 1, True)
        for frame_index in range(2, 8):
            tracker.observe(
                1, None, {}, frame_index, False, coasting=True
            )
        resumed = tracker.observe(
            3, (4, 8, 16, 20), {8: (4, 8, 16, 20)}, 8, True
        )
        self.assertEqual(resumed['id'], 1)
        self.assertFalse(resumed['new'])

    def test_growth_artifact_inherits_nonmonotonic_history_and_stays_silent(self):
        tracker = StickyIdentityTracker(
            max_age=12,
            confirmer=permissive_confirmer(
                straightness_min=0.9, stat_window_max=12
            ),
        )
        # A merged blob first moves right, then reverses.  It never confirms.
        for frame_index, x in enumerate((4, 6, 8, 6, 4), start=1):
            decision = tracker.observe(
                1, (x, 8, x + 12, 20), {frame_index: (x, 8, x + 12, 20)},
                frame_index, False,
            )
            self.assertFalse(decision['confirmed'])

        # A fresh raw track grows in place and the raw tracker confirms it via
        # the approaching-object exception.  Sticky continuity must keep the
        # earlier reversed history instead of accepting a fresh confirmation.
        for frame_index, right in enumerate((16, 18, 20, 22, 24), start=6):
            box = (4, 8, right, 20)
            raw_confirmed = frame_index == 10
            decision = tracker.observe(
                2, box, {frame_index: box}, frame_index, raw_confirmed
            )
        self.assertEqual(decision['id'], 1)
        self.assertFalse(decision['confirmed'])
        self.assertFalse(decision['new'])

    def test_far_away_object_gets_a_distinct_identity(self):
        tracker = StickyIdentityTracker(max_age=8, confirmer=permissive_confirmer())
        tracker.observe(1, (4, 8, 16, 20), {1: (4, 8, 16, 20)}, 1, True)
        for frame_index in (2, 3, 4):
            tracker.observe(1, None, {}, frame_index, False, coasting=True)
        other = tracker.observe(
            2, (40, 8, 52, 20), {5: (40, 8, 52, 20)}, 5, True
        )
        self.assertEqual(other['id'], 2)
        self.assertTrue(other['new'])

    def test_retired_identity_does_not_hold_an_id_forever(self):
        tracker = StickyIdentityTracker(max_age=3, confirmer=permissive_confirmer())
        tracker.observe(1, (4, 8, 16, 20), {1: (4, 8, 16, 20)}, 1, True)
        for frame_index in (2, 3, 4, 5):
            tracker.observe(1, None, {}, frame_index, False, coasting=True)
        later = tracker.observe(
            2, (40, 8, 52, 20), {6: (40, 8, 52, 20)}, 6, True
        )
        self.assertEqual(later['id'], 2)
        self.assertTrue(later['new'])


if __name__ == '__main__':
    unittest.main()
