"""S22, gate 6: the second light variant of the features, the first blocks of a small network."""
import unittest

import mkl_compat  # noqa: F401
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


@unittest.skipUnless(features.NETWORK.exists(), 'the weights are kept out of git')
class Network(WatchdogTestCase):
    def test_cells_of_eight_pixels(self):
        net = features.Network()
        self.assertEqual(net(np.zeros((214, 320, 3), np.uint8)).shape, (27, 40, 12))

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
