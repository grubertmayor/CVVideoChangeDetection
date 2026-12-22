"""tools.opt.gt_events.analyze and estimate_fps."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.opt.gt_events import GT_MOTION, GT_UNKNOWN, analyze, estimate_fps

H, W = 120, 200


def blank(count):
    return [np.zeros((H, W), np.uint8) for _ in range(count)]


def draw(masks, frame, x, y, w, h, value=GT_MOTION):
    masks[frame - 1][y:y + h, x:x + w] = value


class AnalyzeTests(WatchdogTestCase):
    def test_objects_per_frame_include_fragments_and_events_point_to_them(self):
        masks = blank(40)
        for frame in range(10, 40):
            draw(masks, frame, 5 + 2 * frame, 40, 8, 20)          # event
        for frame in range(12, 14):
            draw(masks, frame, 150, 90, 6, 6)                      # 2-frame fragment
        draw(masks, 20, 150, 10, 5, 5, GT_UNKNOWN)
        result = analyze(masks, fps=15.0)
        self.assertEqual(len(result['events']), 1)
        event = result['events'][0]
        first_objects = result['objects'][event['first_object_frame']]
        self.assertIn(event['object_id'], [obj[4] for obj in first_objects])
        fragment_ids = {obj[4] for obj in result['objects'][12]} - {event['object_id']}
        self.assertEqual(len(fragment_ids), 1)                     # fragment kept as an object
        self.assertEqual(result['dontcare'], {20: [[150, 10, 155, 15]]})

    def test_analyze_accepts_a_numpy_stack(self):
        masks = blank(40)
        for frame in range(10, 40):
            draw(masks, frame, 5 + 2 * frame, 40, 8, 20)
        draw(masks, 15, 150, 10, 5, 5, GT_UNKNOWN)
        result = analyze(np.stack(masks), fps=15.0)
        self.assertEqual(len(result['events']), 1)
        self.assertIn(15, result['dontcare'])

    def test_boxes_are_scaled_to_the_processing_size(self):
        masks = blank(40)
        for frame in range(10, 40):
            draw(masks, frame, 4 + 2 * frame, 40, 8, 20)
        result = analyze(masks, fps=15.0, scale=0.5)
        self.assertEqual(result['events'][0]['first_box'], [12, 20, 16, 30])
        self.assertEqual(result['objects'][10][0][:4], [12, 20, 16, 30])

    def test_events_report_speed_and_length(self):
        masks = blank(40)
        for frame in range(5, 35):
            draw(masks, frame, 3 * frame, 60, 45, 15)              # vehicle, 3 px/frame
        event = analyze(masks, fps=30.0)['events'][0]
        self.assertAlmostEqual(event['speed_px'], 3.0, places=1)
        self.assertEqual(event['length_px'], 45)


class FpsTests(WatchdogTestCase):
    def vehicles(self, speed, count=4):
        return [
            {'kind': 'vehicle', 'speed_px': speed, 'length_px': 45, 'horizontal': True}
            for _ in range(count)
        ]

    def test_estimate_from_vehicle_length_and_speed(self):
        # 45 px car = 4.5 m -> 10 px/m; 12 m/s = 120 px/s; 4 px/frame -> 30 fps
        self.assertAlmostEqual(estimate_fps(self.vehicles(4.0)), 30.0, places=1)
        self.assertAlmostEqual(estimate_fps(self.vehicles(8.0)), 15.0, places=1)

    def test_no_estimate_without_enough_lateral_vehicles(self):
        self.assertIsNone(estimate_fps(self.vehicles(4.0, count=2)))
        people = [{'kind': 'person', 'speed_px': 2, 'length_px': 8, 'horizontal': True}] * 5
        self.assertIsNone(estimate_fps(people))


if __name__ == '__main__':
    unittest.main()
