"""tools.opt.blob_metrics: the stage-3 metric on blobs (the app's grouping and filters)."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from library.Blob import extract_blobs
from library.utils import filter_blobs
from tools.opt.blob_metrics import BlobClipScorer, Point, aggregate, group_blobs
from tools.opt.mask_metrics import ClipScorer, aggregate as mask_aggregate, prepare


def random_mask(seed, shape=(60, 80)):
    rng = np.random.default_rng(seed)
    mask = np.zeros(shape, np.uint8)
    for _ in range(12):
        y, x = rng.integers(0, shape[0] - 8), rng.integers(0, shape[1] - 8)
        h, w = rng.integers(1, 8), rng.integers(1, 8)
        mask[y:y + h, x:x + w] = 255
    mask[rng.random(shape) < 0.02] = 255
    return mask


class GroupingTests(WatchdogTestCase):
    def test_groups_equal_the_apps_blobs_after_its_filters(self):
        for seed in range(6):
            mask = random_mask(seed)
            for distance in (0, 8, 16):
                groups = group_blobs(mask, distance)
                for min_area, fill in ((0, 0.0), (5, 0.0), (20, 0.3), (40, 0.4)):
                    with self.subTest(seed=seed, distance=distance, min_area=min_area, fill=fill):
                        app = filter_blobs(extract_blobs(mask, distance, min_area), 0, fill)
                        kept = groups.kept(min_area, fill)
                        ours = sorted(zip(groups.x0[kept], groups.y0[kept], groups.x1[kept], groups.y1[kept],
                                          groups.area[kept]))
                        theirs = sorted((b.minX, b.minY, b.maxX, b.maxY, b.area) for b in app)
                        self.assertEqual([tuple(int(v) for v in t) for t in ours], theirs)


def labels_frame(shape, objects):
    labels = np.zeros(shape, np.uint16)
    for label, (y0, y1, x0, x1) in objects.items():
        labels[y0:y1, x0:x1] = label
    return labels


INSTANCES = {1: {'tier': 'required', 'class': 'person', 'kind': 'person'},
             2: {'tier': 'required', 'class': 'person', 'kind': 'person'}}


class BlobScorerTests(WatchdogTestCase):
    def score(self, masks, labels, points, instances=INSTANCES):
        scorer = BlobClipScorer(instances, 10, 1, None, points)
        for number, (mask, frame_labels) in enumerate(zip(masks, labels), start=1):
            scorer.add(number, mask, prepare(frame_labels))
        return {p: aggregate([r]) for p, r in scorer.results().items()}, scorer.results()

    def test_one_blob_over_two_neighbouring_objects_is_a_merge(self):
        shape = (40, 60)
        objects = {1: (10, 30, 10, 20), 2: (10, 30, 24, 34)}          # 20 px tall people
        mask = np.zeros(shape, np.uint8)
        mask[10:30, 10:20] = 255
        mask[10:30, 24:34] = 255
        frames = [labels_frame(shape, objects)] * 5
        apart, near = Point(0, 0, 0.0), Point(8, 0, 0.0)
        summary, raw = self.score([mask] * 5, frames, [apart, near])
        self.assertEqual(summary[apart]['required_detected'], 2)
        self.assertEqual(raw[apart]['merged_blobs'], 0)
        self.assertEqual(raw[near]['merged_blobs'], 5)               # the 4 px gap is bridged by distance 8
        self.assertEqual(summary[near]['merge_rate'], 1.0)
        self.assertEqual(summary[apart]['merge_rate'], 0.0)

    def test_an_object_covered_by_two_blobs_is_split(self):
        shape = (40, 60)
        objects = {1: (10, 30, 10, 20)}
        mask = np.zeros(shape, np.uint8)
        mask[10:18, 10:20] = 255
        mask[24:30, 10:20] = 255
        frames = [labels_frame(shape, objects)] * 5
        apart, joined = Point(0, 0, 0.0), Point(8, 0, 0.0)
        summary, raw = self.score([mask] * 5, frames, [apart, joined], {1: INSTANCES[1]})
        self.assertEqual(raw[apart]['split_objects'], 5)
        self.assertEqual(summary[apart]['split_rate'], 1.0)
        self.assertEqual(raw[joined]['split_objects'], 0)

    def test_min_area_removes_small_false_blobs_and_can_lose_a_small_object(self):
        shape = (40, 60)
        objects = {1: (10, 28, 10, 12)}                               # 36 px object, 18 px tall
        mask = np.zeros(shape, np.uint8)
        mask[10:28, 10:12] = 255
        mask[30:33, 50:53] = 255                                      # 9 px false blob, far away
        frames = [labels_frame(shape, objects)] * 5
        keep, drop = Point(0, 5, 0.0), Point(0, 40, 0.0)
        summary, _ = self.score([mask] * 5, frames, [keep, drop], {1: INSTANCES[1]})
        self.assertEqual(summary[keep]['required_detected'], 1)
        self.assertGreater(summary[keep]['small_per_min'], 0)
        self.assertEqual(summary[drop]['required_detected'], 0)
        self.assertEqual(summary[drop]['small_per_min'], 0)

    def test_unfiltered_distance_0_equals_the_mask_metric(self):
        shape = (60, 80)
        objects = {1: (5, 25, 5, 20), 2: (30, 50, 40, 60)}
        frames = [labels_frame(shape, objects)] * 6
        masks = [random_mask(seed, shape) for seed in range(6)]
        point = Point(0, 0, 0.0)
        summary, _ = self.score(masks, frames, [point])
        mask_scorer = ClipScorer(INSTANCES, 10, 1, None)
        for number, (mask, labels) in enumerate(zip(masks, frames), start=1):
            mask_scorer.add(number, mask > 0, labels)
        expected = mask_aggregate([mask_scorer.result()])
        for key in ('required_detected', 'coverage', 'small_per_min', 'large_per_min', 'minutes'):
            self.assertAlmostEqual(summary[point][key], expected[key], msg=key)


if __name__ == '__main__':
    unittest.main()
