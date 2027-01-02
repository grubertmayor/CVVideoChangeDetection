"""S22, gate 8: the row «our whole pipeline» gives the numbers of the program's own bench."""
import tempfile
import unittest
from pathlib import Path

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools import track_bench, track_real
from tools.acontrario import clips, pipeline, truth


def frames(count=70):
    """A man-sized dark box crosses a plain wall with a little noise."""
    rng = np.random.default_rng(0)
    for index in range(count):
        picture = np.clip(rng.normal(150, 2, (120, 160, 3)), 0, 255).astype(np.uint8)
        if index >= 35:
            x = 3 * (index - 35)
            picture[40:100, x:x + 20] = 40
        yield picture


class Whole(WatchdogTestCase):
    def test_same_steps_as_the_bench(self):
        with tempfile.TemporaryDirectory() as folder:
            clip = clips.Clip('made', 15.0, False, (160, 120), 70, frames, None)
            path = Path(folder) / 'masks.pkl'
            sights, alerts, costs = pipeline.whole(clip, path)
            settings = track_bench.settings_for('subsense', 'simple', 15.0)
            self.assertEqual(len(track_real.recorded_masks(path, 'subsense', settings, 15.0, frames)), 70)
        self.assertEqual(len(alerts), 1)
        number, index = next(iter(alerts.items()))
        self.assertTrue(36 <= index <= 50, index)
        mine = sights.tracks()[number]
        self.assertEqual(sights.frame[mine][0], index)                          # the program shows a box from its alert on
        self.assertEqual(len(costs), 70)

    def test_found_by_the_same_rules(self):
        box = {f: [3 * (f - 36), 40, 3 * (f - 36) + 20, 100] for f in range(36, 71)}
        about = clips.truth_of_boxes('made', 15.0, 70, (160, 120), {'s1': ('person', box)})
        with tempfile.TemporaryDirectory() as folder:
            sights, alerts, _costs = pipeline.whole(clips.Clip('made', 15.0, False, (160, 120), 70, frames, about), Path(folder) / 'masks.pkl')
        got = truth.judge(sights, about).score(alerts)
        self.assertEqual((len(got['false']), [o['shown'] for o in got['objects']]), (0, [True]))


if __name__ == '__main__':
    unittest.main()
