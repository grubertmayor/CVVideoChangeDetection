"""S22, section 5: counting over clips, the first step that decided wrongly, the border missed / false."""
import unittest

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import bare, clips, evaluate, rows, store, truth
from tools.acontrario.learner import Options
from tools.acontrario.scene import SceneOptions, Seen

SIZE, COUNT = (320, 240), 200


def sights(*tracks):
    """Tracks of (number, first frame from 0, count, box)."""
    table = sorted((first + i, number, *box) for number, first, count, box in tracks for i in range(count))
    table = np.array(table)
    return bare.Sights(table[:, 0], table[:, 1], table[:, 2:], np.full(len(table), 400), np.arange(len(table) + 1), np.zeros((len(table), 2), int),
                       15.0, (60, 80), COUNT)


def seen(given, **by_track):
    """x and U of every sight: {'t1': (x, U)}."""
    values = np.array([by_track['t{}'.format(t)] for t in given.track], float)
    return Seen(values[:, 0], values[:, 1], np.full((len(given), 4), .6), np.full(len(given), 500))


class Why(WatchdogTestCase):
    """Objects at the left, one cause each."""

    def test_an_alert_that_comes_after_the_track_has_left(self):
        """Two sights on the object, then the track jumps to an empty place and only there becomes an alert; at last it touches the object
        again, with a box that hardly covers it."""
        x1, y1, _x2, _y2 = self.boxes['s1']
        given = sights((1, 110, 2, self.boxes['s1']), (1, 112, 5, (200, 150, 240, 190)), (1, 117, 1, (x1 - 8, y1 - 8, x1 + 5, y1 + 5)))
        masks = np.full((COUNT, 240, 320), 255, np.uint8)
        judged = truth.judge(given, self.truth)
        self.assertEqual((judged.hit[-1], judged.covers[-1]), ('s1', ()))
        self.assertEqual(evaluate.why_missed('s1', given, seen(given, t1=(9, 1)), judged, lambda i: masks[i], rows.Rule(), 1.0, 'D'), 'track broke')

    def setUp(self):
        boxes = {n: (10, 10 + 45 * i, 50, 50 + 45 * i) for i, n in enumerate(('s1', 's2', 's3', 's4', 's5'))}
        self.truth = clips.truth_of_boxes('made', 15.0, COUNT, SIZE, {n: ('person', {f: b for f in range(101, 131)}) for n, b in boxes.items()})
        self.boxes = boxes

    def test_first_step_that_lost_the_object(self):
        given = sights((3, 110, 2, self.boxes['s3']), (4, 110, 20, self.boxes['s4']), (5, 110, 20, self.boxes['s5']))
        found = seen(given, t3=(9, 1), t4=(1, .5), t5=(9, .5))
        masks = np.zeros((COUNT, 240, 320), np.uint8)
        x1, y1, x2, y2 = self.boxes['s2']
        masks[110:120, y1 + 5:y1 + 10, x1 + 5:x1 + 10] = 255
        for name, _box in list(self.boxes.items())[2:]:
            a, b, c, d = self.boxes[name]
            masks[110:112, b:d, a:c] = 255
        judged = truth.judge(given, self.truth)
        got = {name: evaluate.why_missed(name, given, found, judged, lambda i: masks[i], rows.Rule(), 1.0, 'D') for name in self.boxes}
        self.assertEqual(got, {'s1': 'not in the mask', 's2': 'blob too small', 's3': 'track broke', 's4': 'a contrario', 's5': 'CUSUM'})


class Border(WatchdogTestCase):
    def test_fewest_false_alerts_for_every_number_of_missed(self):
        points = [('a', 5, 10), ('b', 5, 8), ('c', 3, 20), ('d', 4, 30), ('e', 7, 8), ('f', 9, 1)]          # name, missed, false
        self.assertEqual(evaluate.border(points), [('c', 3, 20), ('b', 5, 8), ('f', 9, 1)])

    def test_walk_stops_where_a_percentage_point_costs_too_much(self):
        """One percentage point fewer missed may cost 20 false alerts an hour: 100 objects, 0.1 h -> 2 alerts per object."""
        points = [('few', 10, 0), ('better', 8, 3), ('dear', 7, 9), ('dearest', 1, 40)]
        self.assertEqual(evaluate.proposed(points, objects=100, hours=0.1)[0], 'better')
        self.assertEqual(evaluate.proposed(points, objects=100, hours=0.1, most_missed=7)[0], 'dear')


class Exam(WatchdogTestCase):
    def recorded(self, *tracks):
        """A clip whose cells look like 0 with noise 2; track 9 looks like 40, all others like their surroundings."""
        rng = np.random.default_rng(0)
        given = sights(*tracks)
        cells = np.array([(r, c) for r in range(5) for c in range(5)], np.int16)
        given.count, given.grid = 900, (30, 40)
        given.begin, given.cells = np.arange(len(given) + 1) * 25, np.tile(cells, (len(given), 1))
        looks = rng.normal(0, 2, (len(given) * 25, 3)) + np.repeat(np.where(given.track == 9, 40, 0), 25)[:, None]
        clip = clips.Clip('made', 15.0, False, (160, 120), 900, None, None)
        return store.Recorded.of(clip, given, looks, lambda index: np.random.default_rng(index).normal(0, 2, (30, 40, 3)))

    def test_learned_on_one_clip_and_asked_on_another(self):
        box = (0, 0, 20, 20)
        leaves = [(n, 30 + 20 * n, 12, box) for n in range(10, 50)]
        known, seen = evaluate.learn(self.recorded(*leaves), evaluate.Setting(), 0, (30, 55), 900)
        self.assertEqual(sorted(known), [30, 55])
        self.assertGreater(len(known[55].scene.noise), len(known[30].scene.noise))
        self.assertEqual(len(seen.x), 33 * 12 + 10)                           # the run went on to frame 900
        piece = self.recorded((8, 100, 30, box), (9, 300, 30, box))
        found = evaluate.ask(piece, known[55])
        self.assertGreater(found.x[piece.sights.track == 9].min(), 5)
        self.assertLess(found.x[piece.sights.track == 8].max(), 1)
        alerts = rows.decide(piece.sights, found, rows.Rule(), known[55].factor(rows.Rule()))
        self.assertEqual((set(alerts['A']), set(alerts['E'])), ({8, 9}, {9}))


class LongClips(WatchdogTestCase):
    def test_marks_of_the_street_in_the_numbers_of_the_piece(self):
        marks = {'real1': {'kind': 'car', 'boxes': {'12590': [0, 0, 9, 9], '12601': [1, 1, 9, 9], '12700': [2, 2, 9, 9]}},
                 'real2': {'kind': 'bird', 'boxes': {'100': [0, 0, 9, 9]}}}
        self.assertEqual(clips._between(marks, 12601, 16200), {'real1': ('car', {1: [1, 1, 9, 9], 100: [2, 2, 9, 9]})})


class Key(WatchdogTestCase):
    def test_names_only_what_differs_from_the_usual(self):
        """Records of a long search stay valid when an option is added."""
        usual, rule = evaluate.Setting(), evaluate.Setting().but(soft=1.5)
        self.assertEqual(usual.key(), rule.key())                                        # the rule acts behind the scores
        self.assertEqual(usual.spoken(), "colour=25 smallest=80 looks='hand'")
        other = usual.but(scene=SceneOptions(gmm=Options(components=96), wait_s=4.0))
        with self.assertRaises(ValueError):                     # the scene and the factor of CUSUM would not mean the same noise
            usual.but(scene=SceneOptions(side='smaller'))
        self.assertEqual(other.spoken(), "colour=25 smallest=80 looks='hand' wait_s=4.0 gmm.components=96")
        self.assertNotEqual(other.key(), usual.key())
        self.assertEqual(usual.but(tracker=(('tracker_max_age', 15),)).spoken(), "colour=25 smallest=80 looks='hand' tracker_max_age=15")


if __name__ == '__main__':
    unittest.main()
