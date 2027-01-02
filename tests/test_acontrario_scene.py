"""S22: what the scene teaches live: the GMM 5 s behind, the history of the noise, the rank by place and c_f."""
import unittest
from dataclasses import replace

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario.learner import Options
from tools.acontrario.scene import Batch, Noise, Part, Scene, SceneOptions, went_through

GRID = (30, 40)                                                     # 160 x 120 px
SMALL = SceneOptions(gmm=Options(components=4))


def batch(frame, track, box, value, grid=GRID):
    """One sight whose cells all look like ``value``."""
    x1, y1, x2, y2 = (v // 4 for v in box)
    cells = np.array([(r, c) for r in range(y1, max(y2, y1 + 1)) for c in range(x1, max(x2, x1 + 1))
                      if 0 <= r < grid[0] and 0 <= c < grid[1]], np.int16)
    return Batch(np.array([frame]), np.array([track]), np.array([box]), (Part(np.array([0, len(cells)]), cells, np.full((len(cells), 3), float(value))),))


class WentThrough(WatchdogTestCase):
    def test_six_sights_and_one_and_a_half_times_its_longer_side(self):
        def boxes(step, count):
            return np.array([(step * i, 10, step * i + 10, 30) for i in range(count)])
        self.assertEqual(went_through(boxes(4, 20)), 8)                  # 32 px > 1.5 x 20 px at sight 8 (from 0)
        self.assertEqual(went_through(boxes(40, 20)), 5)                 # far enough at once, but the sixth sight decides
        self.assertIsNone(went_through(boxes(1, 30)))                    # 29 px
        there_and_back = np.array([(10 + 9 * (i % 2), 10, 20 + 9 * (i % 2), 30) for i in range(100)])
        self.assertIsNone(went_through(there_and_back))


class NoiseHistory(WatchdogTestCase):
    def filled(self):
        """Place (0, 0): 0.00 ... 0.39, another one: 1.00 ... 1.59, a third one: five times 5; ten a second each."""
        noise = Noise(SMALL)
        entries = [(0.1 * i, (0, 0), i / 100) for i in range(40)] + [(0.1 * i, (2, 2), 1 + i / 100) for i in range(60)]
        for when, place, x in sorted(entries + [(0.1 * i, (1, 1), 5.0) for i in range(5)]):
            noise.add(when, place, x, None)
        return noise

    def test_rank_among_the_noise_of_the_same_place(self):
        noise = self.filled()
        self.assertAlmostEqual(noise.rank((0, 0), 0.205), (1 + 21) / 41)
        self.assertAlmostEqual(noise.rank((0, 0), 0.20), (1 + 20 + 0.5) / 41)        # an equal one counts half
        self.assertAlmostEqual(noise.rank((0, 0), 9), 41 / 41)

    def test_a_place_with_a_short_history_uses_the_whole_picture(self):
        noise = self.filled()
        self.assertAlmostEqual(noise.rank((1, 1), 2.0), (1 + 100) / 106)
        self.assertAlmostEqual(noise.rank((3, 0), 0.05), (1 + 5 + 0.5) / 106)

    def test_forgets_after_fifteen_minutes(self):
        noise = self.filled()
        noise.forget(900 + 2.0)
        self.assertEqual(len(noise), 105 - 20 - 20 - 5)

    def test_limit_of_the_scene(self):
        noise = Noise(SMALL)
        for i in range(99):
            noise.add(0, (0, 0), 0.8, None)
        self.assertEqual(noise.limit(5), 3)                              # fewer than 100: 3
        noise.add(0, (0, 0), 0.8, None)
        self.assertAlmostEqual(noise.limit(5), 4.0)
        self.assertEqual(noise.limit(1), 1.5)
        self.assertEqual(noise.limit(50), 6)

    def test_a_few_real_objects_do_not_move_the_limit(self):
        noise = Noise(SMALL)
        for i in range(300):
            noise.add(0, (0, 0), 0.6 + 0.001 * (i % 100), None)
        before = noise.limit(5)
        for _ in range(9):
            noise.add(0, (0, 0), 40.0, None)
        self.assertAlmostEqual(noise.limit(5), before, delta=0.05)


class Live(WatchdogTestCase):
    def run_scene(self, seconds, sights=None, strange=None, options=SMALL):
        """A plain scene of value 0 with noise 2; ``strange(t)`` may put a value into part of the picture."""
        rng, scene, seen = np.random.default_rng(1), Scene((GRID,), (160, 120), 15.0, options), []
        for index in range(int(seconds * 15)):
            now = index / 15
            for each in (sights(index) if sights else []):
                seen.append((index, scene.see(now, each)))
            if scene.wants(now):
                picture = rng.normal(0, 2, GRID + (3,))
                if strange:
                    strange(now, picture)
                scene.picture(now, (picture,))
        return scene, seen

    def test_no_score_before_the_model_is_there(self):
        _scene, seen = self.run_scene(9, lambda i: [batch(i, 1, (40, 40, 60, 60), 30)] if i >= 30 else [])
        scored = [index / 15 for index, got in seen if not np.isnan(got.x[0])]
        self.assertAlmostEqual(scored[0], 5.0, delta=0.3)

    def test_strange_blobs_score_high_and_usual_ones_low(self):
        _scene, seen = self.run_scene(12, lambda i: [batch(i, 1, (40, 40, 60, 60), 30), batch(i, 2, (80, 40, 100, 60), 0)] if i >= 30 else [])
        last = [got for index, got in seen if index == 179]
        self.assertGreater(last[0].x[0], 6)
        self.assertLess(last[1].x[0], 1)

    def test_noise_is_known_five_seconds_later_and_twice_a_second(self):
        sizes = []
        for seconds in (9, 11, 13):
            scene, _seen = self.run_scene(seconds, lambda i: [batch(i, 1, (40, 40, 60, 60), 0)] if i >= 90 else [])
            sizes.append(len(scene.noise))
        self.assertEqual(sizes[0], 0)                                    # seen from 6 s on, known from 11 s on
        self.assertTrue(0 <= sizes[1] <= 1 and 3 <= sizes[2] <= 5, sizes)

    def test_who_went_through_is_neither_learned_nor_noise(self):
        """Somebody of value 60 walks through from 8 s to 12 s; the same one who stands is learned."""
        def walk(i, speed):
            left = int(10 + speed * (i - 120))
            return (left, 40, left + 20, 80)
        scores = {}
        for name, speed in (('walks', 2.0), ('stands', 0.0)):
            def strange(now, picture, speed=speed):
                i = int(round(now * 15))
                if 120 <= i < 180:
                    x1, y1, x2, y2 = walk(i, speed)
                    picture[y1 // 4:y2 // 4, x1 // 4:x2 // 4] = 60
            scene, _seen = self.run_scene(20, lambda i, speed=speed: [batch(i, 7, walk(i, speed), 60)] if 120 <= i < 180 else [], strange)
            probe = batch(0, 99, walk(140, speed), 60)
            scores[name] = scene.see(20.0, probe).x[0], len(scene.noise)
        self.assertGreater(scores['walks'][0], 3 * scores['stands'][0])
        self.assertEqual(scores['walks'][1], 0)
        self.assertGreater(scores['stands'][1], 4)

    def test_gate_7_the_same_person_every_fifteen_seconds(self):
        """Somebody of value 60 takes the same way every 15 s for 3 min. The next one scores at least 70 % of what they would if
        nobody had come before; learning everything would take much more away."""
        def where(i):
            step = (i - 120) % 225                                       # 4 s of every 15 s
            return (10 + 2 * step, 40, 30 + 2 * step, 80) if i >= 120 and step < 60 else None

        def strange(now, picture):
            box = where(int(round(now * 15)))
            if box:
                picture[box[1] // 4:box[3] // 4, box[0] // 4:box[2] // 4] = 60

        def sights(i):
            return [batch(i, 1 + (i - 120) // 225, where(i), 60)] if where(i) else []
        scores = {}
        for name, seen, shown in (('nobody', None, None), ('left out', sights, strange), ('learned', None, strange)):
            scene, _seen = self.run_scene(180, seen, shown)
            scores[name] = scene.see(180.0, batch(2700, 99, where(150), 60)).x[0]
        self.assertGreaterEqual(scores['left out'], 0.7 * scores['nobody'])
        self.assertLess(scores['learned'], 0.5 * scores['nobody'])

    def test_a_frozen_scene_stays_as_it_is(self):
        scene, _seen = self.run_scene(12, lambda i: [batch(i, 1, (40, 40, 60, 60), 1)] if i >= 30 else [])
        frozen = scene.frozen()
        probe = batch(0, 99, (80, 40, 100, 60), 12)
        before = frozen.see(12.0, probe)
        for k in range(40):
            scene.picture(12 + k / 2, (np.full(GRID + (3,), 12.0),))
        after = frozen.see(40.0, probe)
        self.assertEqual((before.x[0], before.rank[0]), (after.x[0], after.rank[0]))
        self.assertLess(scene.see(40.0, probe).x[0], 0.7 * before.x[0])


class ComesNearer(WatchdogTestCase):
    """A car drives away 90 px and its box shrinks from 80 to 20 px; the same film backwards is a car that comes."""

    def setUp(self):
        self.leaves = [(40 + 9 * k, 40, 40 + 9 * k + 80 - 6 * k, 60) for k in range(11)]

    def test_coming_counts_as_much_as_leaving(self):
        self.assertIsNotNone(went_through(self.leaves))
        self.assertIsNone(went_through(self.leaves[::-1]))                                # its large last box hides the way
        self.assertIsNotNone(went_through(self.leaves[::-1], 'smaller'))

    def test_somebody_who_only_grows_in_place_has_not_gone_through(self):
        self.assertIsNone(went_through([(100 - 2 * k, 100 - 4 * k, 110 + 2 * k, 120) for k in range(12)], 'smaller'))

    def test_the_scene_goes_by_it(self):
        for side, noise in (('now', 2), ('smaller', 0)):
            rng, scene = np.random.default_rng(0), Scene((GRID,), (160, 120), 15.0, replace(SMALL, side=side))
            for frame in range(16 * 15):
                if 90 <= frame < 101:
                    scene.see(frame / 15, batch(frame, 1, self.leaves[::-1][frame - 90], 90))
                if scene.wants(frame / 15):
                    scene.picture(frame / 15, (rng.normal(10, 1, GRID + (3,)),))
            self.assertEqual(len(scene.noise), noise, side)


class TwoViews(WatchdogTestCase):
    """The same blob in fine cells and in coarse ones of another kind: one NFA out of both, as the paper joins two stages."""

    def test_geometric_mean_of_both(self):
        fine, coarse = (30, 40), (15, 20)
        rng = np.random.default_rng(0)
        pictures = [(rng.normal(0, 2, fine + (3,)), rng.normal(5, 1, coarse + (2,))) for _ in range(12)]
        scenes = [Scene(grids, (160, 120), 15.0, SMALL) for grids in ((fine,), (coarse,), (fine, coarse))]
        cells = [np.array([(r, c) for r in range(5, 9) for c in range(5, 9)], np.int16), np.array([(2, 2), (2, 3), (3, 2), (3, 3)], np.int16)]
        looks = [rng.normal(6, 2, (16, 3)), rng.normal(5, 1, (4, 2))]
        parts = [Part(np.array([0, len(c)]), c, look) for c, look in zip(cells, looks)]
        found = []
        for scene, mine in zip(scenes, ((0,), (1,), (0, 1))):
            for k, each in enumerate(pictures):
                scene.picture(k * 5 / 11, tuple(each[v] for v in mine))
            found.append(scene.see(5.0, Batch(np.array([75]), np.array([1]), np.array([[20, 20, 36, 36]]), tuple(parts[v] for v in mine))).x[0])
        chance = [2 * np.log(x * y) + np.log(.317) + n * np.log(4.06) - np.log(n) for x, y, n in ((40, 30, 16), (20, 15, 4))]
        self.assertGreater(found[0], 2 * found[1])
        self.assertAlmostEqual(found[2], (found[0] * chance[0] + found[1] * chance[1]) / sum(chance), places=9)


if __name__ == '__main__':
    unittest.main()
