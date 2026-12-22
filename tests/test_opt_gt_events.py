"""tools.opt.gt_events: object instances, events and negatives from CDnet GT."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.opt.gt_events import (
    GT_MOTION,
    GT_OUTSIDE_ROI,
    GT_UNKNOWN,
    derive_events,
    negative_segments,
    unknown_boxes,
)

H, W = 120, 160


def blank(count):
    return [np.zeros((H, W), np.uint8) for _ in range(count)]


def draw(masks, frame, x, y, w, h, value=GT_MOTION):
    masks[frame - 1][y:y + h, x:x + w] = value


class EventTests(WatchdogTestCase):
    def test_object_entering_and_walking_is_one_event(self):
        masks = blank(60)
        for frame in range(10, 41):
            draw(masks, frame, 5 + 2 * (frame - 10), 40, 8, 20)  # person-like, moves right
        events = derive_events(masks, fps=15.0)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event['first_object_frame'], 10)
        self.assertEqual(event['last_frame'], 40)
        self.assertEqual(event['kind'], 'person')
        self.assertGreaterEqual(event['motion_start_frame'], 10)
        self.assertLessEqual(event['motion_start_frame'], 12)
        self.assertEqual(event['first_box'], [5, 40, 13, 60])

    def test_object_present_at_temporal_roi_start_is_not_new(self):
        masks = blank(40)
        for frame in range(1, 41):
            draw(masks, frame, 5 + 2 * frame, 40, 30, 12)
        self.assertEqual(derive_events(masks, fps=15.0), [])

    def test_temporal_roi_start_is_respected(self):
        masks = blank(40)
        for frame in range(5, 41):
            draw(masks, frame, 2 * frame, 40, 30, 12)
        # Temporal ROI starts at frame 8: the object is already there.
        self.assertEqual(derive_events(masks, fps=15.0, first_frame=8), [])
        self.assertEqual(len(derive_events(masks, fps=15.0, first_frame=1)), 1)

    def test_short_or_tiny_instances_are_not_events(self):
        masks = blank(60)
        for frame in range(10, 16):                         # 6 frames = 0.4 s
            draw(masks, frame, 4 * frame, 40, 8, 20)
        for frame in range(20, 50):                         # 3 px tall
            draw(masks, frame, 2 * frame, 90, 6, 3)
        self.assertEqual(derive_events(masks, fps=15.0), [])

    def test_large_compact_mover_is_a_vehicle(self):
        masks = blank(40)
        for frame in range(10, 41):                         # head-on, 24x24
            draw(masks, frame, 60, 2 * frame, 24, 24)
        self.assertEqual([e['kind'] for e in derive_events(masks, fps=15.0)], ['vehicle'])

    def test_static_object_is_not_an_event(self):
        masks = blank(40)
        for frame in range(10, 41):
            draw(masks, frame, 60, 40, 10, 22)
        self.assertEqual(derive_events(masks, fps=15.0), [])

    def test_approaching_object_moves_by_monotonic_growth(self):
        masks = blank(40)
        for frame in range(10, 41):
            side = 6 + (frame - 10)          # 6 -> 36 px, centre fixed
            draw(masks, frame, 80 - side // 2, 60 - side // 2, side, side)
        events = derive_events(masks, fps=15.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['first_object_frame'], 10)

    def test_pulsing_object_is_not_moving(self):
        masks = blank(40)
        for frame in range(10, 41):
            side = 10 if frame % 4 < 2 else 16   # grows and shrinks, no trend
            draw(masks, frame, 80 - side // 2, 60 - side // 2, side, side)
        self.assertEqual(derive_events(masks, fps=15.0), [])

    def test_two_objects_give_two_events_and_a_split_gives_none(self):
        masks = blank(60)
        for frame in range(10, 50):
            draw(masks, frame, 5 + 2 * (frame - 10), 10, 20, 10)     # car-like, row 1
            draw(masks, frame, 150 - 2 * (frame - 10) - 20, 80, 20, 10)  # row 2
        events = derive_events(masks, fps=15.0)
        self.assertEqual(sorted(e['first_object_frame'] for e in events), [10, 10])
        self.assertTrue(all(e['kind'] == 'vehicle' for e in events))

        masks = blank(60)
        for frame in range(10, 30):
            draw(masks, frame, 40 + 2 * (frame - 10), 40, 24, 24)
        for frame in range(30, 50):                         # splits in two
            offset = 2 * (frame - 10)
            draw(masks, frame, 40 + offset, 40, 10, 24)
            draw(masks, frame, 40 + offset + 14 + (frame - 30), 40, 10, 24)
        self.assertEqual(len(derive_events(masks, fps=15.0)), 1)

    def test_outside_roi_and_unknown_are_ignored_for_events(self):
        masks = blank(40)
        roi = np.ones((H, W), bool)
        roi[:, :40] = False
        for frame in range(10, 41):
            draw(masks, frame, 2, 40, 8, 20 + (frame % 2))   # 255 outside the ROI
            draw(masks, frame, 60 + frame, 40, 8, 20, GT_UNKNOWN)
        self.assertEqual(derive_events(masks, fps=15.0, roi=roi), [])

    def test_object_entering_next_to_another_is_its_own_event(self):
        masks = blank(60)
        for frame in range(5, 60):
            draw(masks, frame, 2 * frame, 40, 8, 20)               # A walks right
        for frame in range(20, 60):
            draw(masks, frame, 2 * frame + 12, 66, 8, 20)          # B appears beside A
        events = derive_events(masks, fps=15.0)
        self.assertEqual([e['first_object_frame'] for e in events], [5, 20])

    def test_object_entering_where_another_just_left_is_new(self):
        masks = blank(60)
        for frame in range(5, 25):
            draw(masks, frame, 60 + 4 * (frame - 5), 40, 24, 12)    # car 1 exits right
        for frame in range(28, 60):
            draw(masks, frame, 150 - 4 * (frame - 28), 44, 24, 12)  # car 2 enters right
        events = derive_events(masks, fps=15.0)
        self.assertEqual([e['first_object_frame'] for e in events], [5, 28])

    def test_initial_object_hidden_for_a_while_stays_initial(self):
        masks = blank(60)
        for frame in range(1, 61):
            x = 10 + frame
            if 20 <= frame < 32:
                draw(masks, frame, x, 40, 10, 22, GT_UNKNOWN)       # labelled unknown
            else:
                draw(masks, frame, x, 40, 10, 22)
        self.assertEqual(derive_events(masks, fps=15.0), [])


class NegativeTests(WatchdogTestCase):
    def test_negatives_exclude_objects_and_a_margin_unknown_is_dont_care(self):
        masks = blank(100)
        for frame in range(40, 51):
            draw(masks, frame, 20 + frame, 40, 8, 20)
        draw(masks, 80, 10, 10, 5, 5, GT_UNKNOWN)
        draw(masks, 20, 0, 0, 160, 120, GT_OUTSIDE_ROI)    # outside ROI: still negative
        segments = negative_segments(masks, fps=10.0, min_seconds=1.0, margin_seconds=0.5)
        # 1-39 clean; object 40-50 plus a 5-frame margin; unknown 80 stays negative.
        self.assertEqual(segments, [(1, 39), (56, 100)])
        self.assertEqual(unknown_boxes(masks), {80: [[10, 10, 15, 15]]})

    def test_short_runs_are_dropped(self):
        masks = blank(30)
        draw(masks, 10, 0, 0, 4, 4)
        draw(masks, 20, 0, 0, 4, 4)
        self.assertEqual(
            negative_segments(masks, fps=10.0, min_seconds=1.0, margin_seconds=0.0),
            [(21, 30)],
        )


if __name__ == '__main__':
    unittest.main()
