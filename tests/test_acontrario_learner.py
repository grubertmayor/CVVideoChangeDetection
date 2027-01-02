"""S22, gate 3: features of the cells and the GMM that learns beside the detection."""
import unittest

import mkl_compat  # noqa: F401
import numpy as np
from scipy.stats import chi2

from tests import WatchdogTestCase
from tools.acontrario import features
from tools.acontrario.learner import Learner, Options


def scene(rng, count=6, dim=6):
    """(weights, means, roots) of a mixture to draw from: some clusters near each other, some apart."""
    roots = np.tril(rng.normal(0, 2, (count, dim, dim)))
    roots[:, range(dim), range(dim)] = rng.uniform(3, 8, (count, dim))
    return rng.dirichlet(np.full(count, 4.0)), rng.normal(0, 25, (count, dim)), roots


def draw(rng, mixture, count):
    weights, means, roots = mixture
    which = rng.choice(len(weights), count, p=weights)
    return means[which] + np.einsum('nij,nj->ni', roots[which], rng.normal(size=(count, means.shape[1])))


def likelihood(learner, points):
    logw = np.log(learner.weights)[None]
    return learner.gaussians.log_density(points, logw).mean()


class Features(WatchdogTestCase):
    def test_a_plain_picture_has_colour_and_nothing_else(self):
        cells = features.hand_made(np.full((240, 320, 3), (0, 0, 255), np.uint8))               # red: Lab 136, 208, 195
        self.assertEqual(cells.shape, (60, 80, 6))
        np.testing.assert_allclose(cells[30, 40], [136, 416, 390, 0, 0, 0], atol=1)

    def test_upright_stripes_have_only_a_sideways_gradient(self):
        picture = np.zeros((240, 320, 3), np.uint8)
        picture[:, ::4] = 200
        cells = features.hand_made(picture)
        self.assertGreater(cells[30, 40, 3], 20)
        self.assertEqual(cells[30, 40, 4], 0)
        self.assertGreater(cells[30, 40, 5], 20)

    def test_a_picture_whose_side_is_no_multiple_of_the_cell(self):
        self.assertEqual(features.hand_made(np.zeros((214, 320, 3), np.uint8)).shape, (54, 80, 6))


class Online(WatchdogTestCase):
    def test_as_likely_as_learning_everything_at_once(self):
        for seed in (1, 2, 3):
            rng = np.random.default_rng(seed)
            mixture = scene(rng)
            unseen = draw(rng, mixture, 10000)
            frames = [draw(rng, mixture, 200).reshape(10, 20, 6) for _ in range(200)]
            options = Options(components=8)
            online = Learner(10, 20, options)
            online.start(frames[:12])
            for frame in frames[12:]:
                online.learn(frame, 0.5)
            batch = Learner(10, 20, options)
            batch.start(frames, steps=50)
            one, all_at_once = likelihood(online, unseen), likelihood(batch, unseen)
            with self.subTest(seed=seed):
                self.assertLess(abs(one - all_at_once), 0.01 * abs(all_at_once))
            print('\ngate 3: unseen drawn data, ln likelihood online {:.3f}, at once {:.3f}'.format(one, all_at_once))

    def test_a_place_gets_its_own_weights_and_a_new_cell_works_at_once(self):
        """Left half dark, right half bright: bright is common in the picture and still strange on the left."""
        rng = np.random.default_rng(4)

        def frame():
            out = rng.normal(0, 2, (30, 40, 3))
            out[:, 20:] += 50
            return out
        learner = Learner(30, 40, Options(components=4))
        learner.start([frame() for _ in range(12)])
        cells = np.array([[15, 5], [15, 35]])
        bright = np.full((2, 3), 50.0)
        early = learner.log_pvalue(bright, cells)
        for _ in range(120):
            learner.learn(frame(), 0.5)
        late = learner.log_pvalue(bright, cells)
        # by hand: 132 frames of its own against 20 of the picture, half of which is bright; two Gaussians of one shape
        foreign = 20 * 0.5 / (132 + 20)
        wanted = foreign + (1 - foreign) * chi2.sf(-2 * np.log(foreign / (1 - foreign)), 3)
        self.assertAlmostEqual(np.exp(late[0]), wanted, delta=0.1 * wanted)
        self.assertLess(late[0], early[0])                               # strange here, and ever more so
        self.assertGreater(late[1], np.log(0.9))                         # at home there

    def test_left_out_cells_teach_nothing(self):
        rng = np.random.default_rng(5)
        learners = []
        for spoiled in (False, True):
            rng = np.random.default_rng(5)
            learner = Learner(20, 30, Options(components=4))
            learner.start([rng.normal(0, 2, (20, 30, 3)) for _ in range(12)])
            left_out = np.zeros((20, 30), bool)
            left_out[5:10, 5:10] = True
            for _ in range(40):
                frame = rng.normal(0, 2, (20, 30, 3))
                if spoiled:
                    frame[left_out] = 90                                 # somebody stands there
                learner.learn(frame, 0.5, left_out)
            learners.append(learner)
        stranger = [each.log_pvalue(np.full((1, 3), 90.0), np.array([[7, 7]]))[0] for each in learners]
        self.assertAlmostEqual(stranger[0], stranger[1], places=6)
        self.assertLess(stranger[1], -50)

    def test_a_frozen_copy_does_not_learn(self):
        rng = np.random.default_rng(6)
        learner = Learner(20, 30, Options(components=4))
        learner.start([rng.normal(0, 2, (20, 30, 3)) for _ in range(12)])
        frozen, cells, point = learner.frozen(), np.array([[3, 3]]), np.array([[9.0, 9, 9]])
        before = frozen.log_pvalue(point, cells)[0]
        for _ in range(40):
            learner.learn(rng.normal(8, 2, (20, 30, 3)), 0.5)
        self.assertEqual(frozen.log_pvalue(point, cells)[0], before)
        self.assertGreater(learner.log_pvalue(point, cells)[0], before)


if __name__ == '__main__':
    unittest.main()
