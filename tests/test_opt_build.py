"""tools.opt.build_datasets helpers and tools.opt.manifest."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.opt.build_datasets import finish_frames, label_row, processing_size, schedule
from tools.opt.compose import ir_params
from tools.opt.manifest import object_free_frames, summarize


class FakeSprite:
    def __init__(self, kind, width, height):
        self.kind = kind
        self.faces_right = True
        self.meta = {'height': float(height), 'width': float(width)}
        frame = np.zeros((height + 4, width + 4, 4), np.uint8)
        frame[2:-2, 2:-2] = (0, 0, 0, 255)
        self.frames = [frame] * 3


BANK = [FakeSprite('person', 14, 40), FakeSprite('vehicle', 60, 24), FakeSprite('vehicle', 30, 25)]


class BuildTests(WatchdogTestCase):
    def test_processing_size_matches_the_app_and_is_even(self):
        self.assertEqual(processing_size((480, 720)), (320, 214))
        self.assertEqual(processing_size((240, 320)), (320, 240))
        self.assertEqual(processing_size((245, 595)), (320, 132))

    def test_scenarios_fit_inside_the_evaluated_range_and_do_not_overlap_groups(self):
        rng = np.random.default_rng(11)
        tracks = schedule(BANK, 320, 180, 15.0, rng, first=100, last=3000, night=False)
        self.assertGreater(len(tracks), 10)
        for track in tracks:
            self.assertGreaterEqual(track.start, 100 - 1 + 30)
            self.assertLessEqual(track.start + len(track.positions), 3000)
        kinds = {track.kind for track in tracks}
        self.assertTrue({'person', 'car'} <= kinds)
        scenarios = {track.scenario for track in tracks}
        self.assertTrue(len(scenarios) >= 3)

    def test_crossing_partner_faces_its_own_direction(self):
        import tools.opt.build_datasets as build
        person = FakeSprite('person', 14, 40)
        front = person.frames[0].copy()
        front[:, front.shape[1] // 2:, 3] = 0          # opaque only on the left half
        person.frames = [front] * 3                     # faces right: drawn as is
        bank = [person, FakeSprite('vehicle', 60, 24)]

        def opaque_left(image):
            alpha = image[..., 3].astype(int)
            half = alpha.shape[1] // 2
            return alpha[:, :half].sum() > alpha[:, half:].sum()

        checked = 0
        for seed in range(20):
            picks = iter(['crossing', 'person'])
            original = build._choice
            build._choice = lambda r, w: next(picks)
            try:
                first, second = build.plan_scenario(bank, 320, 180, 15.0, np.random.default_rng(seed),
                                                    10, False)
            finally:
                build._choice = original
            self.assertEqual(second.positions, list(reversed(first.positions)))
            for track in (first, second):
                dx = track.positions[-1][0] - track.positions[0][0]
                if abs(dx) > 1:
                    self.assertEqual(opaque_left(track.images(0)), dx > 0, seed)
                    checked += 1
        self.assertGreater(checked, 10)

    def test_night_finishing_is_gray(self):
        rng = np.random.default_rng(3)
        frames = [np.full((40, 60, 3), (30, 140, 60), np.uint8)] * 2
        ir = ir_params(frames[0].shape, rng)
        out = list(finish_frames(frames, ir, np.random.default_rng(1)))
        self.assertTrue(np.array_equal(out[1][..., 0], out[1][..., 2]))

    def test_label_row_is_eval_events_compatible(self):
        payload = {'events': [], 'eval_first': 50, 'eval_last': 200}
        row = label_row('cdnet/x.mp4', payload, 15.0, 'tune', False, 'cdnet')
        self.assertTrue(row['negative'])
        self.assertEqual(row['first_object_frame'], 50)
        self.assertEqual(row['gt'], 'cdnet/x.gt.json')


class ManifestTests(WatchdogTestCase):
    def test_object_free_frames_need_a_margin_and_a_minimum_run(self):
        busy = [False] * 30 + [True] + [False] * 30
        # fps 10: margin 2 s = 20 frames, min run 1 s = 10 frames
        self.assertEqual(object_free_frames(busy, 10.0, min_seconds=1.0, margin_seconds=2.0), 30 + 10)
        self.assertEqual(object_free_frames([False] * 5, 10.0, min_seconds=1.0), 0)

    def test_summary_separates_day_night_and_robustness(self):
        rows = [
            {'clip': 'p.avi', 'split': 'tune', 'night': False, 'fps': 10.0, 'eval_first': 1,
             'eval_last': 600, 'source': 'procedural', 'negative': True, 'events': []},
            {'clip': 'q.avi', 'split': 'tune', 'night': False, 'fps': 25.0, 'eval_first': 1,
             'eval_last': 300, 'source': 'procedural', 'negative': False, 'robustness': True,
             'events': [{'tier': 'required', 'class': 'person', 'kind': 'person_walker'}]},
            {'clip': 'n.mp4', 'split': 'validation', 'night': True, 'fps': 15.0, 'eval_first': 1,
             'eval_last': 900, 'source': 'composite_night', 'negative': False,
             'events': [{'tier': 'desired_high', 'class': 'bird', 'kind': 'bird_approaching',
                         'max_size': 60, 'speed_mps': 0.0}]},
        ]
        report = summarize(rows, '.')
        self.assertEqual(report['tune/day']['synthetic_negative_minutes'], 1.0)
        self.assertEqual(report['tune/day']['robustness_minutes'], 0.2)
        self.assertEqual(report['validation/night']['events'], {'desired_high:bird': 1})


if __name__ == '__main__':
    unittest.main()
