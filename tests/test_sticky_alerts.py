import unittest
from unittest.mock import Mock

import numpy as np

from tests import WatchdogTestCase

from app import DEFAULT_SETTINGS
from frame_processor import BaseProcessor, StickyIdentityTracker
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

    def test_second_object_in_same_area_after_gap_still_alerts(self):
        """A delayed object B must not be absorbed into A's alert identity."""
        box = (100.0, 100.0, 120.0, 120.0)
        for max_age in (15, 120):
            for gap_frames in (15, 30, 90):  # 0.5 s, 1 s, 3 s at 30 fps
                for coasting in (False, True):
                    with self.subTest(
                        max_age=max_age, gap_frames=gap_frames,
                        coasting=coasting,
                    ):
                        tracker = StickyIdentityTracker(
                            max_age=max_age, confirmer=permissive_confirmer()
                        )
                        first = None
                        for frame_index in range(1, 6):
                            decision = tracker.observe(
                                1, box, {frame_index: box}, frame_index,
                                frame_index == 5,
                            )
                            tracker.finish_frame(frame_index)
                            if frame_index == 5:
                                first = decision
                        self.assertTrue(first['confirmed'])
                        self.assertTrue(first['new'])

                        if coasting:
                            for frame_index in range(6, 5 + gap_frames):
                                tracker.observe(
                                    1, None, {}, frame_index, False,
                                    coasting=True,
                                )
                                tracker.finish_frame(frame_index)

                        b_frame = 5 + gap_frames
                        second = tracker.observe(
                            2, box, {b_frame: box}, b_frame, True
                        )
                        tracker.finish_frame(b_frame)
                        self.assertNotEqual(second['id'], first['id'])
                        self.assertTrue(second['confirmed'])
                        self.assertTrue(
                            second['new'], 'missed the second real object'
                        )

    def test_two_crossing_objects_produce_two_alerts(self):
        tracker = StickyIdentityTracker(
            max_age=15, confirmer=permissive_confirmer()
        )
        alerts = []
        for frame_index in range(1, 12):
            box_a = (
                40.0 + 10.0 * (frame_index - 1), 100.0,
                60.0 + 10.0 * (frame_index - 1), 120.0,
            )
            box_b = (
                140.0 - 10.0 * (frame_index - 1), 100.0,
                160.0 - 10.0 * (frame_index - 1), 120.0,
            )
            for raw_id, box in ((1, box_a), (2, box_b)):
                decision = tracker.observe(
                    raw_id, box, {frame_index: box}, frame_index, True
                )
                if decision['new'] and decision['confirmed']:
                    alerts.append((frame_index, decision['id'], raw_id))
            tracker.finish_frame(frame_index)

        self.assertEqual(len(alerts), 2)
        self.assertEqual(len({item[1] for item in alerts}), 2)

    def test_crossing_objects_survive_a_raw_id_swap(self):
        tracker = StickyIdentityTracker(
            max_age=15, confirmer=permissive_confirmer()
        )
        alerts = []
        for frame_index in range(1, 12):
            box_a = (
                40.0 + 10.0 * (frame_index - 1), 100.0,
                60.0 + 10.0 * (frame_index - 1), 120.0,
            )
            box_b = (
                140.0 - 10.0 * (frame_index - 1), 100.0,
                160.0 - 10.0 * (frame_index - 1), 120.0,
            )
            raw_a, raw_b = (1, 2) if frame_index <= 5 else (2, 1)
            for raw_id, box in ((raw_a, box_a), (raw_b, box_b)):
                decision = tracker.observe(
                    raw_id, box, {frame_index: box}, frame_index, True
                )
                if decision['new'] and decision['confirmed']:
                    alerts.append((frame_index, decision['id'], raw_id))
            tracker.finish_frame(frame_index)

        self.assertEqual(len(alerts), 2)
        self.assertEqual(len({item[1] for item in alerts}), 2)

    def test_two_objects_entering_same_frame_get_two_sticky_identities(self):
        tracker = StickyIdentityTracker(
            max_age=15, confirmer=permissive_confirmer()
        )
        box = (100.0, 100.0, 120.0, 120.0)
        first = tracker.observe(1, box, {1: box}, 1, True)
        second = tracker.observe(2, box, {1: box}, 1, True)
        tracker.finish_frame(1)

        self.assertTrue(first['new'])
        self.assertTrue(second['new'])
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(tracker.active_ids, sorted(
            (first['id'], second['id'])
        ))

    def test_processor_does_not_iou_dedup_two_distinct_alerts(self):
        processor = BaseProcessor(dict(DEFAULT_SETTINGS))
        box = (100.0, 100.0, 120.0, 120.0)
        tracker = Mock()
        tracker.motion_confirmer = permissive_confirmer()
        tracker.get_track_states.return_value = [
            {
                'id': raw_id, 'box': box, 'frames': {1: box},
                'confirmed': True, 'coasting': False,
            }
            for raw_id in (1, 2)
        ]
        tracker.get_confirmed_count.return_value = 2
        processor.tracker = tracker

        result = processor._update_tracking(
            np.zeros((180, 320, 3), dtype=np.uint8), 1, Mock()
        )
        self.assertEqual(result[4], [1, 2])


class IdentityReuseTests(WatchdogTestCase):
    """An alerted identity is reused only after a short loss (< reuse_frames)
    and for a similar box; otherwise the object is new and alerts again."""

    @staticmethod
    def alert_once(tracker, box=(4, 8, 16, 20)):
        first = tracker.observe(1, box, {1: box}, 1, True)
        tracker.finish_frame(1)
        return first

    def test_new_object_next_to_an_alerted_track_gets_a_new_id_and_alert(self):
        tracker = StickyIdentityTracker(max_age=30, confirmer=permissive_confirmer(), reuse_frames=3)
        first = self.alert_once(tracker)
        for frame_index in range(2, 10):                   # the old object is lost for 8 frames
            tracker.observe(1, None, {}, frame_index, False, coasting=True)
            tracker.finish_frame(frame_index)
        alerts = []
        for frame_index, x in enumerate((20, 24, 28, 32), start=10):
            box = (x, 8, x + 24, 32)                       # next to the old box, 4x its area
            # the native tracker re-associated its old raw id 1 to the new blob
            decision = tracker.observe(1, box, {frame_index: box}, frame_index, True)
            tracker.finish_frame(frame_index)
            self.assertNotEqual(decision['id'], first['id'])
            if decision['new']:
                alerts.append(decision['id'])
        self.assertEqual(len(alerts), 1)

    def test_new_raw_track_far_in_time_does_not_inherit_the_alerted_identity(self):
        tracker = StickyIdentityTracker(max_age=30, confirmer=permissive_confirmer(), reuse_frames=3)
        first = self.alert_once(tracker)
        for frame_index in range(2, 8):                    # lost 6 >= 3 frames, same place
            tracker.observe(1, None, {}, frame_index, False, coasting=True)
            tracker.finish_frame(frame_index)
        second = tracker.observe(2, (4, 8, 16, 20), {8: (4, 8, 16, 20)}, 8, True)
        self.assertNotEqual(second['id'], first['id'])
        self.assertTrue(second['new'])

    def test_flickering_object_with_short_gaps_does_not_realert(self):
        tracker = StickyIdentityTracker(max_age=30, confirmer=permissive_confirmer(), reuse_frames=8)
        first = self.alert_once(tracker)
        frame_index = 1
        for _ in range(4):
            for _ in range(2):                             # lost 2 < 8 frames
                frame_index += 1
                tracker.observe(1, None, {}, frame_index, False, coasting=True)
                tracker.finish_frame(frame_index)
            frame_index += 1
            again = tracker.observe(1, (5, 8, 17, 20), {frame_index: (5, 8, 17, 20)}, frame_index, True)
            tracker.finish_frame(frame_index)
            self.assertEqual(again['id'], first['id'])
            self.assertFalse(again['new'])

    def test_fragmented_track_continues_the_confirmation_statistics(self):
        confirmer = MotionConfirmer(min_hits=2, stat_window_min=6, stat_window_max=8, t_stat_min=0.0,
                                    min_displacement_bodies=0.05, straightness_min=0.0, sigma_floor_px=0.0,
                                    max_step_bodies=10.0)
        tracker = StickyIdentityTracker(max_age=30, confirmer=confirmer, reuse_frames=8)
        history = {}
        for frame_index in range(1, 5):                    # 4 observations: not enough (6 needed)
            x = 4 + 2 * frame_index
            box = (x, 8, x + 12, 20)
            history[frame_index] = box
            decision = tracker.observe(1, box, dict(history), frame_index, False)
            tracker.finish_frame(frame_index)
            self.assertFalse(decision['confirmed'])
        for frame_index in range(5, 10):                   # the raw track is lost (gap 5 frames)
            tracker.finish_frame(frame_index)
        confirmed_at = None
        for frame_index in (10, 11, 12):
            x = 4 + 2 * frame_index
            box = (x, 8, x + 12, 20)
            decision = tracker.observe(2, box, {frame_index: box}, frame_index, False)
            tracker.finish_frame(frame_index)
            self.assertEqual(decision['id'], 1)
            if decision['confirmed'] and confirmed_at is None:
                confirmed_at = frame_index
        self.assertEqual(confirmed_at, 11)                 # 4 old + 2 new observations


if __name__ == '__main__':
    unittest.main()
