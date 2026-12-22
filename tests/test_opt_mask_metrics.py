"""tools.opt.mask_metrics: stage-1 mask-level metric on hand-made masks."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.opt.mask_metrics import ClipScorer, aggregate, prepare
from tools.opt.object_masks import DONTCARE, OTHER

SHAPE = (60, 80)
FPS = 10.0          # detection window 1.5 s = 15 frames
PERSON = {'id': 's1', 'class': 'person', 'tier': 'required', 'kind': 'person'}


def labels_with(box, label=1):
    labels = np.zeros(SHAPE, np.uint8)
    x1, y1, x2, y2 = box
    labels[y1:y2, x1:x2] = label
    return labels


def foreground(*boxes):
    mask = np.zeros(SHAPE, bool)
    for x1, y1, x2, y2 in boxes:
        mask[y1:y2, x1:x2] = True
    return mask


OBJECT = (10, 10, 15, 30)          # 100 px, 20 px tall (above the 16 px person minimum)
COVER_60 = (10, 10, 15, 22)        # 60 px of the object
COVER_40 = (10, 10, 15, 18)        # 40 px


def run(pattern, first_frame=1, start=1, instances=None):
    """pattern: per frame 'C' covered, 'N' not covered, '.' object absent."""
    scorer = ClipScorer(instances or {1: PERSON}, FPS, first_frame)
    for offset, mark in enumerate(pattern):
        frame = start + offset
        if mark == '.':
            scorer.add(frame, foreground(), np.zeros(SHAPE, np.uint8))
        else:
            scorer.add(frame, foreground(COVER_60 if mark == 'C' else COVER_40), labels_with(OBJECT))
    return scorer.result()


class CoverageTests(WatchdogTestCase):
    def test_half_of_the_pixels_cover_an_object_frame(self):
        result = run('CCN')
        obj = result['instances'][0]
        self.assertEqual((obj['covered_frames'], obj['counted_frames']), (2, 3))

    def test_frames_with_a_tiny_visible_object_are_ignored(self):
        scorer = ClipScorer({1: PERSON}, FPS, 1)
        scorer.add(1, foreground(), labels_with((0, 0, 4, 4)))            # 16 px < 20
        scorer.add(2, foreground(COVER_60), labels_with(OBJECT))
        obj = scorer.result()['instances'][0]
        self.assertEqual((obj['counted_frames'], obj['first_visible']), (1, 2))


class DetectionTests(WatchdogTestCase):
    def test_three_consecutive_covered_frames_detect(self):
        self.assertTrue(run('NCCC')['instances'][0]['detected'])

    def test_a_gap_breaks_the_run(self):
        self.assertFalse(run('CCNCCN')['instances'][0]['detected'])

    def test_only_the_first_1_5_s_of_visibility_count(self):
        # 15 frames window: frames 1..15 not covered, the run starts at frame 16
        self.assertFalse(run('N' * 15 + 'CCC')['instances'][0]['detected'])
        self.assertTrue(run('N' * 12 + 'CCC')['instances'][0]['detected'])

    def test_an_object_visible_during_warm_up_gets_its_window_from_the_first_scored_frame(self):
        # frames 1-10 are warm-up; the window is frames 11-25
        obj = run('N' * 20 + 'CCC', first_frame=11)['instances'][0]
        self.assertTrue(obj['detected'])
        self.assertEqual((obj['first_visible'], obj['window_start'], obj['counted_frames']), (1, 11, 13))
        self.assertFalse(run('N' * 25 + 'CCC', first_frame=11)['instances'][0]['detected'])

    def test_required_and_weighted_desired_detection(self):
        bird = {'id': 's2', 'class': 'bird', 'tier': 'desired_high', 'kind': 'bird_approaching'}
        passing = {'id': 's3', 'class': 'bird', 'tier': 'desired', 'kind': 'bird_passing'}
        scorer = ClipScorer({1: PERSON, 2: bird, 3: passing}, FPS, 1)
        for frame in range(1, 5):
            labels = labels_with(OBJECT, 1)
            labels[30:40, 30:40] = 2
            labels[30:40, 50:60] = 3
            scorer.add(frame, foreground(COVER_60, (30, 30, 40, 40)), labels)
        summary = aggregate([scorer.result()])
        self.assertEqual((summary['required_detected'], summary['required_total']), (1, 1))
        self.assertEqual((summary['desired_weighted'], summary['desired_weighted_max']), (2, 3))
        self.assertEqual(summary['required_by_class'], {'person': [1, 1]})
        self.assertAlmostEqual(summary['coverage'], 1.0)


class NoiseTests(WatchdogTestCase):
    def test_false_components_split_small_and_large_and_respect_objects_and_dontcare(self):
        labels = labels_with(OBJECT)
        labels[40:60, 60:80] = DONTCARE
        labels[0:6, 70:80] = OTHER                       # an unscored real object
        fg = foreground(
            (40, 5, 45, 10),        # 25 px, far from objects: SMALL
            (40, 30, 46, 36),       # 36 px: LARGE
            (16, 12, 19, 15),       # 1 px gap from the object (within 2 px): not false
            (62, 42, 72, 52),       # inside don't-care: excluded
            (72, 2, 76, 4),         # on the OTHER object: not false
        )
        scorer = ClipScorer({1: PERSON}, FPS, 1)
        for frame in range(1, 601):                       # one minute at 10 FPS
            scorer.add(frame, fg, labels)
        summary = aggregate([scorer.result()])
        self.assertAlmostEqual(summary['small_per_min'], 600.0)
        self.assertAlmostEqual(summary['large_per_min'], 600.0)
        self.assertAlmostEqual(summary['minutes'], 1.0)
        # false pixels per frame: 25 + 36, plus the 2 x 3 px of the near component beyond the
        # 2 px margin; background = 4800 - 400 don't-care - 9 x 24 near the object
        # - 8 x 12 near the OTHER object
        self.assertAlmostEqual(summary['false_pixel_ratio'], 67 / (4800 - 400 - 216 - 96))

    def test_prepared_labels_score_exactly_like_raw_labels(self):
        rng = np.random.default_rng(4)
        instances = {1: PERSON, 2: dict(PERSON, id='s2'), 3: dict(PERSON, id='b1', tier='desired',
                                                                   kind='bird_passing', **{'class': 'bird'})}
        plain = ClipScorer(instances, FPS, 3, 25)
        shared = ClipScorer(instances, FPS, 3, 25)
        for frame in range(1, 31):
            labels = np.zeros(SHAPE, np.uint8)
            labels[10:20, frame:frame + 12] = 1
            labels[30:36, 40:44 + frame % 5] = 2
            labels[40:50, 60:70] = 3 if frame % 2 else OTHER
            labels[0:5, 0:30] = DONTCARE
            fg = rng.random(SHAPE) < 0.3
            fg[10:20, frame:frame + 8] = True
            plain.add(frame, fg, labels)
            shared.add(frame, fg, prepared=prepare(labels))
        self.assertEqual(plain.result(), shared.result())

    def test_frames_after_the_last_scored_frame_are_not_scored(self):
        scorer = ClipScorer({}, FPS, 1, last_frame=10)
        for frame in range(1, 21):
            scorer.add(frame, foreground((40, 30, 46, 36)), np.zeros(SHAPE, np.uint8))
        summary = aggregate([scorer.result()])
        self.assertAlmostEqual(summary['minutes'], 10 / FPS / 60.0)
        self.assertAlmostEqual(summary['large_per_min'], 10 / summary['minutes'])

    def test_frames_before_the_first_scored_frame_are_warm_up(self):
        scorer = ClipScorer({}, FPS, 11)
        for frame in range(1, 21):
            scorer.add(frame, foreground((40, 30, 46, 36)), np.zeros(SHAPE, np.uint8))
        summary = aggregate([scorer.result()])
        self.assertAlmostEqual(summary['minutes'], 10 / FPS / 60.0)
        self.assertAlmostEqual(summary['large_per_min'], 10 / summary['minutes'])


if __name__ == '__main__':
    unittest.main()
