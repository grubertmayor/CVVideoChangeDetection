"""Synthetic exposure clips for the P0.6 guard evaluation."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.make_eval_clips import NEGATIVE_KINDS, build_specs, iter_spec_frames


def by_name():
    return {spec['name']: spec for spec in build_specs()}


def mean_of(frame):
    return float(frame.mean())


class ExposureClipTests(WatchdogTestCase):
    def test_brightness_steps_change_mean_by_the_requested_fraction(self):
        specs = by_name()
        for name, gain in (
            ('exposure_step_up25.avi', 1.25), ('exposure_step_down25.avi', 0.75),
            ('exposure_step_up50.avi', 1.5), ('exposure_step_down50.avi', 0.5),
        ):
            with self.subTest(clip=name):
                spec = specs[name]
                self.assertTrue(spec['negative'])
                self.assertIn('exposure_step', NEGATIVE_KINDS)
                frames = list(iter_spec_frames(spec))
                step = spec['step_frame']
                before = np.mean([mean_of(f) for f in frames[step - 11:step - 1]])
                after = np.mean([mean_of(f) for f in frames[step - 1:step + 9]])
                self.assertAlmostEqual(after / before, gain, delta=0.03)

    def test_ir_switch_turns_the_frame_grayscale_with_new_contrast(self):
        specs = by_name()
        for name in ('ir_switch.avi', 'ir_switch_same_mean.avi'):
            with self.subTest(clip=name):
                spec = specs[name]
                self.assertTrue(spec['negative'])
                frames = list(iter_spec_frames(spec))
                step = spec['step_frame']
                color = frames[step - 2].astype(np.int16)
                infrared = frames[step].astype(np.int16)
                self.assertGreater(np.abs(color[..., 0] - color[..., 2]).mean(), 10)
                self.assertEqual(np.abs(infrared[..., 0] - infrared[..., 2]).max(), 0)
                # Contrast of the luminance image (channel mean) rises.
                self.assertGreater(infrared.mean(axis=2).std(), 1.3 * color.mean(axis=2).std())
                ratio = mean_of(frames[step]) / mean_of(frames[step - 2])
                if name == 'ir_switch_same_mean.avi':
                    self.assertAlmostEqual(ratio, 1.0, delta=0.05)
                else:
                    self.assertGreater(ratio, 1.25)

    def test_person_clips_step_half_a_second_around_entry(self):
        specs = by_name()
        for name, offset in (
            ('person_step_before.avi', -13), ('person_step_after.avi', 13),
        ):
            with self.subTest(clip=name):
                spec = specs[name]
                self.assertFalse(spec['negative'])
                self.assertEqual(spec['fps'], 25.0)
                self.assertEqual(spec['step_frame'] - spec['first_frame'], offset)


if __name__ == '__main__':
    unittest.main()
