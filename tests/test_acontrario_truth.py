"""S22: what an alert hits, judged once per sight; the same answers as the bench of the program."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools import track_real
from tools.acontrario import bare, truth

COUNT = 300


def event(number, first, last, tier='required'):
    return {'object_id': number, 'first_object_frame': first, 'motion_start_frame': first, 'last_frame': last, 'kind': 'person',
            'tier': tier, 'class': 'person'}


def made(rng):
    """(row, gt): six objects that walk through at different times, an unknown patch."""
    objects, events = {}, []
    for number in range(1, 7):
        first, length, y = int(rng.integers(40, 220)), int(rng.integers(20, 70)), int(rng.integers(20, 180))
        for frame in range(first, first + length):
            x = 4 * (frame - first)
            objects.setdefault(str(frame), []).append([x, y, x + 20, y + 40, 'c{}'.format(number)])
        events.append(event(number, first, first + length - 1, 'other' if number == 6 else 'required'))
    row = {'clip': 'cdnet/made.mp4', 'fps': 15.0, 'night': False, 'split': 'tune', 'negative': False, 'source': 'cdnet',
           'eval_first': 50, 'eval_last': 280, 'events': events, 'gt': 'made.gt.json'}
    return row, {'objects': objects, 'dontcare': {str(f): [[300, 0, 320, 30]] for f in range(1, COUNT)}, 'size': [320, 240]}


def sights_of(rng, gt):
    """Tracks on objects, beside them, on the patch, one that covers most of the picture."""
    rows = []
    for track in range(40):
        first = int(rng.integers(30, 250))
        x, y, w, h = int(rng.integers(0, 260)), int(rng.integers(0, 180)), int(rng.integers(8, 60)), int(rng.integers(8, 60))
        if track == 7:
            x, y, w, h = 0, 0, 300, 220
        for frame in range(first, min(COUNT, first + int(rng.integers(1, 40)))):
            near = gt['objects'].get(str(frame + 1), [])
            box = near[track % len(near)][:4] if near and track % 3 == 0 and track != 7 else (x, y, x + w, y + h)
            rows.append((frame, track, *box))
    rows = np.array(sorted(rows))
    return bare.Sights(rows[:, 0], rows[:, 1], rows[:, 2:], np.ones(len(rows), int), np.arange(len(rows) + 1), np.zeros((len(rows), 2), int),
                       15.0, (60, 80), COUNT)


class Judged(WatchdogTestCase):
    def test_same_numbers_as_the_bench(self):
        for seed in range(5):
            rng = np.random.default_rng(seed)
            row, gt = made(rng)
            sights = sights_of(rng, gt)
            alerts = bare.counted(sights, 3)
            with tempfile.TemporaryDirectory() as folder, mock.patch.object(track_real, 'CLIPS', Path(folder)):
                (Path(folder) / 'made.gt.json').write_text(json.dumps(gt), encoding='utf-8')
                wanted = track_real.score(row, bare.steps(sights, alerts), (320, 240))
            got = truth.judge(sights, truth.Truth(row, dict(gt, roi_mask=None), (320, 240))).score(alerts)
            with self.subTest(seed=seed):
                self.assertEqual(len(got['false']), wanted['false'])
                self.assertEqual([frame for frame, _track in got['false']], wanted['false_frames'])
                self.assertEqual([(o['id'], o['shown'], o['own'], o['tta_s']) for o in got['objects']],
                                 [(o['id'], o['shown'], o['own'], o['tta_s']) for o in wanted['objects']])

    def test_the_shadow_of_a_moving_object_is_not_false(self):
        row, gt = made(np.random.default_rng(1))
        row['events'], gt['objects'] = [], {}
        sights = bare.Sights(np.array([100, 101, 102]), np.ones(3, int), np.tile([10, 10, 30, 30], (3, 1)), np.ones(3, int), np.arange(4),
                             np.zeros((3, 2), int), 15.0, (60, 80), COUNT)
        mask = np.zeros((240, 320), np.uint8)
        mask[10:30, 10:30] = 255
        for level, count in ((0, 1), (50, 0)):
            picture = np.full((240, 320), level, np.uint8)
            about = truth.Truth(row, dict(gt, roi_mask=None), (320, 240), lambda index, picture=picture: picture)
            got = truth.judge(sights, about, lambda index: mask).score({1: 102})
            self.assertEqual((len(got['false']), len(got['shadow'])), (count, 1 - count))

    def test_who_is_shown_by_an_older_alert_only(self):
        """One track that sits on somebody, alerts, and hops to the next one when that one comes: nobody is told about the second."""
        boxes = {'s1': [10, 10, 40, 60], 's2': [200, 10, 230, 60]}
        known = truth.Truth({'clip': 'made', 'fps': 15.0, 'night': False, 'eval_first': 31, 'eval_last': 200, 'events': [event('s1', 41, 80), event('s2', 81, 120)]},
                            {'objects': {str(f): [[*boxes['s1' if f < 81 else 's2'], 's1' if f < 81 else 's2']] for f in range(41, 121)}, 'dontcare': {}}, (320, 240))
        frames = np.arange(40, 120)
        given = bare.Sights(frames, np.ones(80, int), np.array([boxes['s1' if f < 80 else 's2'] for f in frames]), np.ones(80, int), np.arange(81),
                            np.zeros((80, 2), int), 15.0, (60, 80), 200)
        judged = truth.judge(given, known)
        self.assertEqual([(o['shown'], o['own']) for o in judged.score({1: 42})['objects']], [(True, True), (True, False)])
        self.assertEqual([o['inherited'] for o in judged.score({1: 42})['objects']], [False, True])
        self.assertEqual([o['inherited'] for o in judged.score({1: 85})['objects']], [False, False])          # its own alert, nobody saw s1

    def test_objects_of_another_time(self):
        """The same alerts against the objects moved by 30 s, around the end: who would be «found» by chance."""
        row, gt = made(np.random.default_rng(1))
        row.update(eval_first=1, eval_last=COUNT, events=[event(1, 10, 30)])
        gt['objects'] = {str(f): [[0, 0, 20, 20, 'c1']] for f in range(10, 31)}
        moved = truth.Truth(row, dict(gt, roi_mask=None), (320, 240)).moved(20)
        self.assertEqual(sorted(int(f) for f in moved.gt['objects'])[0], (10 + 300 - 1) % COUNT + 1)
        self.assertEqual(moved.row['events'][0]['first_object_frame'], 10)


if __name__ == '__main__':
    unittest.main()
