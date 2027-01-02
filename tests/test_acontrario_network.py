"""S22, gate 6: the second light variant of the features, the first blocks of a small network."""
import unittest

import mkl_compat  # noqa: F401
import cv2
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import features


class Axes(WatchdogTestCase):
    def test_keeps_the_directions_of_the_largest_spread(self):
        """Three directions with spreads of 30, 10 and 1 in a space of 5: two are kept, scaled to a mean variance of 100."""
        rng = np.random.default_rng(0)
        turn = np.linalg.qr(rng.normal(size=(5, 5)))[0]
        points = (rng.normal(size=(20000, 5)) * (30, 10, 1, 0, 0)) @ turn + 7
        axes = features.Axes.of(points, 2, variance=100.0)
        got = axes(points)
        self.assertEqual(got.shape, (20000, 2))
        np.testing.assert_allclose(got.mean(0), 0, atol=1e-3)
        np.testing.assert_allclose(got.var(0), (180, 20), rtol=0.05)            # 900 : 100, together 200

    def test_directions_of_the_light_are_made_small(self):
        """Direction 0 moves most when only the light changes; the scene differs in 0 and 1 alike. What is kept answers to 1."""
        rng = np.random.default_rng(0)
        points = rng.normal(size=(20000, 3)) * (20, 20, 1)
        light = rng.normal(size=(5000, 3)) * (30, .5, .5)
        axes = features.Axes.of(points, 2, variance=100.0, light=light)
        by_light, by_scene = np.abs(axes(np.array([[10., 0, 0]])) - axes(np.zeros((1, 3)))), np.abs(axes(np.array([[0, 10., 0]])) - axes(np.zeros((1, 3))))
        self.assertGreater(by_scene.max(), 8 * by_light.max())
        self.assertAlmostEqual(axes(points).var(0).mean(), 100, delta=3)


class Light(WatchdogTestCase):
    def test_another_light_on_the_same_picture(self):
        """Smooth, somewhere darker and somewhere brighter, never more than asked."""
        picture = np.full((240, 320, 3), 100, np.uint8)
        got = features.other_light(picture, np.random.default_rng(3), .5).astype(float)
        self.assertTrue(got.min() >= 49 and got.max() <= 201)
        self.assertGreater(got.max() - got.min(), 20)
        self.assertLess(np.abs(np.diff(got[..., 0], axis=1)).max(), 25)


@unittest.skipUnless(features.NETWORK.exists(), 'the weights are kept out of git')
class Network(WatchdogTestCase):
    def test_cells_of_eight_pixels(self):
        net = features.Network()
        self.assertEqual(net(np.zeros((214, 320, 3), np.uint8)).shape, (27, 40, 12))

    def test_an_earlier_stage_in_cells_of_four(self):
        net = features.Network(axes=lambda numbers: numbers, cell=4)
        self.assertEqual(net(np.zeros((214, 320, 3), np.uint8)).shape, (54, 80, 16))

    def test_light_axes_answer_less_to_another_light(self):
        """A picture with edges and colours, in its own light and in another one; a changed patch must still be seen."""
        rng = np.random.default_rng(0)
        picture = cv2.resize(rng.integers(40, 200, (12, 16, 3), np.uint8), (320, 240), interpolation=cv2.INTER_NEAREST)
        usual = features.Network()
        light = features.Network(features.light_axes([picture, picture[::-1].copy()], 500.0))
        other = features.other_light(picture, np.random.default_rng(9))
        patch = picture.copy()
        patch[96:144, 160:200] = picture[40:88, 20:60]

        def moved(net, changed):
            return np.abs(net(changed) - net(picture)).sum(2).mean()
        self.assertLess(moved(light, other) / moved(light, patch), .8 * moved(usual, other) / moved(usual, patch))

    def test_a_change_stays_near_its_place(self):
        picture = np.full((240, 320, 3), 90, np.uint8)
        changed = picture.copy()
        changed[96:144, 160:200] = (200, 60, 30)
        net = features.Network()
        far = np.abs(net(changed) - net(picture)).max(2)
        self.assertGreater(far[12:18, 20:25].min(), 5)
        far[9:21, 17:28] = 0
        self.assertLess(far.max(), 1e-3)


@unittest.skipUnless(features.RESNET.exists(), 'the weights are kept out of git')
class ResNet(WatchdogTestCase):
    def test_two_stages_of_a_stretched_picture(self):
        """The reference of the paper: 256 x 256, stage 1 in cells of 4 and stage 2 in cells of 8, 24 numbers each."""
        picture = np.zeros((240, 320, 3), np.uint8)
        self.assertEqual([features.ResNet(stage)(picture).shape for stage in (1, 2)], [(64, 64, 24), (32, 32, 24)])


if __name__ == '__main__':
    unittest.main()
