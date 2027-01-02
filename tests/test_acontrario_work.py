"""S22, section 6: the sums over the work data and the four targets."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import clips, work


def score(false, shown):
    return {'false': [(1, i) for i in range(false)], 'shadow': [], 'objects': [{'id': str(i), 'shown': s, 'tta_s': .4} for i, s in enumerate(shown)]}


def scores(**rows):
    return {row: score(*each) for row, each in rows.items()}


class Plain(WatchdogTestCase):
    def test_who_is_seen_three_times_alerts(self):
        """A dark box from frame 61 on; a scratch of two frames elsewhere."""
        def pictures():
            rng = np.random.default_rng(0)
            for index in range(90):
                picture = np.clip(rng.normal(150, 2, (120, 160, 3)), 0, 255).astype(np.uint8)
                if index >= 60:
                    picture[40:80, 60:90] = 40
                if index in (40, 41):
                    picture[90:110, 120:150] = 230
                yield picture
        truth = clips.truth_of_boxes('box', 15.0, 90, (160, 120), {'s1': ('person', {f: [60, 40, 90, 80] for f in range(61, 91)})}, 31)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, mock.patch.object(clips, 'WORK', Path(folder)), \
                mock.patch.object(clips, 'any_clip', lambda name: clips.Clip('box', 15.0, False, (160, 120), 90, pictures, truth)):
            three, one = work.plain('box', work.USUAL), work.plain('box', work.USUAL, 1)
        self.assertEqual(([o['shown'] for o in three['objects']], three['objects'][0]['tta_s'], len(three['false'])), ([True], .2, 0))
        self.assertEqual(len(one['false']), 1)


class OurProof(WatchdogTestCase):
    def test_it_follows_the_same_tracks(self):
        """Row F. Somebody is seen for 2 frames, hidden for 12, and then walks on: one track if it lives for 30 frames, two with the preset."""
        def pictures():
            rng = np.random.default_rng(0)
            for index in range(120):
                picture = np.clip(rng.normal(150, 2, (120, 160, 3)), 0, 255).astype(np.uint8)
                if 60 <= index < 62 or index >= 74:
                    left = 2 * (index - 60)
                    picture[40:80, left:left + 20] = 40
                yield picture
        truth = clips.truth_of_boxes('goes', 15.0, 120, (160, 120), {'s1': ('person', {f: [2 * (f - 61), 40, 2 * (f - 61) + 20, 80] for f in range(61, 121)})}, 31)
        setting = work.USUAL.but(tracker=(('tracker_max_age', 30),))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, mock.patch.object(clips, 'WORK', Path(folder)), \
                mock.patch.object(clips, 'any_clip', lambda name: clips.Clip('goes', 15.0, False, (160, 120), 120, pictures, truth)):
            got = work.scored('goes', setting, ('A', 'F'))
        self.assertEqual([o['shown'] for o in got['A']['objects'] + got['F']['objects']], [True, True])


class Reasons(WatchdogTestCase):
    def test_a_line_for_every_false_alert_and_every_missed_object(self):
        """A dark box where nobody is marked, and somebody who is marked and cannot be seen."""
        def pictures():
            rng = np.random.default_rng(0)
            for index in range(90):
                picture = np.clip(rng.normal(150, 2, (120, 160, 3)), 0, 255).astype(np.uint8)
                if index >= 60:
                    picture[40:80, 60:90] = 40
                yield picture
        truth = clips.truth_of_boxes('two', 15.0, 90, (160, 120), {'s1': ('person', {f: [10, 90, 20, 110] for f in range(61, 91)})}, 31)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, mock.patch.object(clips, 'WORK', Path(folder)), \
                mock.patch.object(clips, 'any_clip', lambda name: clips.Clip('two', 15.0, False, (160, 120), 90, pictures, truth)):
            false, missed = work.reasons('two', work.USUAL)
        self.assertTrue(false.startswith('false') and "'frame': 63" in false and "'phase': 'no model'" in false, false)
        self.assertTrue(missed.startswith('missed s1') and 'not in the mask' in missed, missed)


class Targets(WatchdogTestCase):
    def results(self, **changed):
        out = {'shadow/cubicle': scores(A=(40, [1, 1]), E=(1, [1, 1]), G=(3, [1, 1])), 'S': scores(A=(100, []), E=(2, []), G=(2, [])),
               'S_v1': scores(A=(9, [1, 0]), E=(9, [1, 0]), G=(9, [0, 0])), 'hand': scores(A=(0, [1]), E=(0, [1]), G=(0, [1])),
               'light': scores(A=(50, []), E=(50, []), G=(0, []))}
        out.update(changed)
        return out

    def test_groups_are_counted_apart(self):
        sums = work.sums(self.results())
        self.assertEqual(sums['E'], {'false': 3, 'missed': {'CDnet': 0, 'pasted': 1, 'hands': 0}, 'objects': {'CDnet': 2, 'pasted': 2, 'hands': 1}, 'light': 50})

    def test_all_three_met(self):
        """Light is counted apart; false alerts of a piece with objects do not count, those of the clean one do."""
        self.assertEqual([t.met for t in work.targets(self.results())], [True, True, True])

    def test_each_one_can_fail(self):
        lost = work.targets(self.results(hand=scores(A=(0, [1]), E=(0, [0]), G=(0, [1]))))
        self.assertEqual([t.met for t in lost], [False, True, True])         # E loses 2 in all, as many as G
        one_video = work.targets(self.results(**{'shadow/cubicle': scores(A=(10, [1, 1]), E=(3, [1, 1]), G=(9, [1, 1]))}))
        self.assertEqual([t.met for t in one_video], [True, False, True])       # 3 of 10 on one video


if __name__ == '__main__':
    unittest.main()
