"""tools.eval_events --stabilize uses the same stabilizer as the app."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from frame_processor import MOG2FrameProcessor
from tools.eval_events import BASE_SETTINGS, build_parser, make_clip_transform
from tests.test_stabilizer import jitter_shifts, measured_residual, textured_scene, view


class EvalStabilizeTests(WatchdogTestCase):
    def test_stabilize_flag_is_parsed_and_off_by_default(self):
        parser = build_parser()
        self.assertFalse(parser.parse_args(['clips', 'labels.json']).stabilize)
        self.assertTrue(parser.parse_args(['clips', 'labels.json', '--stabilize']).stabilize)

    def test_transform_aligns_jittered_frames_when_stabilizing(self):
        settings = dict(BASE_SETTINGS, wind_stabilization=False)
        processor = MOG2FrameProcessor(settings)
        transform = make_clip_transform(settings, 0, processor, stabilize=True)
        scene = textured_scene()
        reference = view(scene, 0, 0)
        transform(reference.copy())
        residuals = [
            measured_residual(reference, transform(view(scene, dx, dy)))
            for dx, dy in jitter_shifts(30)
        ]
        self.assertLess(np.mean(residuals), 1.0)

    def test_transform_is_none_without_resize_stabilization_or_filter(self):
        settings = dict(BASE_SETTINGS, corruption_filter_enabled=False)
        processor = MOG2FrameProcessor(settings)
        self.assertIsNone(make_clip_transform(settings, 0, processor, stabilize=False))
        # The corrupted-frame filter is on by default (P0.9), so frames go
        # through a transform even without resize or stabilization.
        settings['corruption_filter_enabled'] = True
        self.assertIsNotNone(make_clip_transform(settings, 0, processor))


if __name__ == '__main__':
    unittest.main()
