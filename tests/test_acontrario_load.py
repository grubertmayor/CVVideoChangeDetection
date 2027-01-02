"""The learner as a process of its own beside the detector."""
import unittest
from unittest import mock

import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import evaluate, load


def street(count=150, size=(120, 160)):
    """A noisy picture; from frame 90 on a dark box goes through it."""
    rng = np.random.default_rng(0)
    for index in range(count):
        frame = np.clip(rng.normal(150, 2, (*size, 3)), 0, 255).astype(np.uint8)
        if index >= 90:
            left = 2 * (index - 90)
            frame[40:80, left:left + 20] = 40
        yield frame


def _dies(*_all):
    raise SystemExit(3)


class Beside(WatchdogTestCase):
    def test_the_detector_gets_what_the_other_process_learned(self):
        got = load.run(street(), 15.0, evaluate.Setting(looks='hand'), beside=True, real_time=False, patient=True)
        self.assertEqual(len(got.ms), 150 - load.NOT_COUNTED)
        self.assertGreater(got.renewed, 5)                          # models that came over
        self.assertGreater(got.scored, 20)                          # sights of the box that got a score
        self.assertGreater(got.x, 1.0)                              # the largest of them: nothing like it was learned
        self.assertGreater(got.learner_share, 0.0)

    def test_it_never_waits_for_the_other_process(self):
        """Large pictures one way, large models the other way: both once stood still on a full pipe."""
        got = load.run(street(150, (240, 320)), 15.0, evaluate.Setting(looks='hand'), beside=True, real_time=False)
        self.assertEqual(len(got.ms), 150 - load.NOT_COUNTED)
        self.assertGreater(got.renewed, 5)

    def test_a_learner_that_died_stops_nothing(self):
        with mock.patch.object(load, '_learn', _dies):
            got = load.run(street(60), 15.0, evaluate.Setting(looks='hand'), beside=True, real_time=False)
        self.assertEqual((len(got.ms), got.renewed), (60 - load.NOT_COUNTED, 0))

    def test_alone(self):
        got = load.run(street(60), 15.0, evaluate.Setting(looks='hand'), beside=False, real_time=False)
        self.assertEqual((got.renewed, got.scored), (0, 0))
        self.assertGreater(np.median(got.ms), 0)


if __name__ == '__main__':
    unittest.main()
