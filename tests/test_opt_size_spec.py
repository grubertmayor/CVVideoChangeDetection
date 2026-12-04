"""tools.opt.size_spec: required objects below the minimum size are don't care."""

import json
import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import numpy as np

from tools.opt import evaluate, size_spec
from tools.opt.mask_metrics import aggregate
from tools.opt.object_masks import MaskWriter


def write_masks(path):
    """Person 1: 15 px tall at most (small); person 2: 16 px; car 3: 13 x 6 (small);
    car 4: 4 x 14 (long enough); bird 5: tiny but desired."""
    writer = MaskWriter((60, 80))
    metas = {1: {'class': 'person', 'tier': 'required', 'kind': 'person'},
             2: {'class': 'person', 'tier': 'required', 'kind': 'person'},
             3: {'class': 'vehicle', 'tier': 'required', 'kind': 'car'},
             4: {'class': 'vehicle', 'tier': 'required', 'kind': 'car'},
             5: {'class': 'bird', 'tier': 'desired_high', 'kind': 'bird_approaching'}}
    labels = {k: writer.label('o{}'.format(k), m) for k, m in metas.items()}
    for frame, grow in ((1, 0), (2, 1)):
        image = np.zeros((60, 80), np.uint8)
        image[0:14 + grow, 0:4] = labels[1]            # 14 then 15 px tall
        image[0:16, 10:14] = labels[2]
        image[30:36, 0:13] = labels[3]
        image[40:44, 20:34] = labels[4]
        image[50:52, 50:52] = labels[5]
        writer.add(frame, image)
    writer.save(path)


class SizeSpecTests(WatchdogTestCase):
    def test_minimum_sizes_measured_for_an_80_px_mask(self):
        self.assertEqual(size_spec.REQUIRED_MIN_SIZE, {'person': 16, 'vehicle': 14})
        self.assertEqual(size_spec.main_size('person', 20, 50), 20)
        self.assertEqual(size_spec.main_size('vehicle', 5, 14), 14)

    def test_small_required_instances_are_found_from_the_masks(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'clip.masks.npz'
            write_masks(path)
            sizes = size_spec.instance_sizes(path)
            self.assertEqual(sizes['o1'], 15)
            self.assertEqual(size_spec.small_ids(sizes, size_spec.classes(path)), {'o1', 'o3'})

    def test_restamped_instances_leave_the_required_counts(self):
        result = {'instances': [{'id': 'o1', 'tier': 'required', 'class': 'person', 'kind': 'person',
                                 'detected': False, 'covered_frames': 0, 'counted_frames': 3},
                                {'id': 'o2', 'tier': 'required', 'class': 'person', 'kind': 'person',
                                 'detected': True, 'covered_frames': 3, 'counted_frames': 3}],
                  'minutes': 1.0, 'small': 0, 'large': 0, 'false_px': 0, 'background_px': 1}
        stamped = size_spec.restamp(result, {'o1'})
        self.assertEqual(aggregate([stamped])['required_total'], 1)
        self.assertEqual(aggregate([result])['required_total'], 2)          # the input is not modified
        self.assertEqual(stamped['instances'][0]['tier'], size_spec.DONTCARE_TIER)

    def test_event_scoring_turns_small_required_events_into_dont_care(self):
        row = {'clip': 'c', 'fps': 15, 'eval_first': 1, 'eval_last': 10, 'source': 'x', 'night': False,
               'events': [{'object_id': 'o1', 'tier': 'required', 'kind': 'person', 'first_object_frame': 2},
                          {'object_id': 'o2', 'tier': 'required', 'kind': 'person', 'first_object_frame': 2}]}
        run = evaluate.ClipRun('c')
        score = evaluate.score_clip(row, {}, run, small={'o1'})
        tiers = {e['object_id']: e['tier'] for e in score['events']}
        self.assertEqual(tiers, {'o1': size_spec.DONTCARE_TIER, 'o2': 'required'})
        self.assertEqual(json.loads(json.dumps(score))['events'][1]['detected'], False)



class FrameLevelTests(WatchdogTestCase):
    """Frames where a required object is below its minimum size are not scored:
    the detection window starts when it first reaches the size."""

    def frames(self):
        from tools.opt.mask_metrics import prepare
        out = []
        for height in (8, 8, 8, 8, 8, 20, 20, 20, 20):         # small for 5 frames, then 20 px tall
            labels = np.zeros((40, 40), np.uint8)
            labels[2:2 + height, 2:8] = 1
            out.append((labels, prepare(labels)))
        return out

    def test_mask_and_blob_scorers_start_the_window_at_the_minimum_size(self):
        from tools.opt.blob_metrics import BlobClipScorer, Point
        from tools.opt.mask_metrics import ClipScorer
        instances = {1: {'id': 'p', 'class': 'person', 'tier': 'required', 'kind': 'person'}}
        frames = self.frames()
        mask_scorer = ClipScorer(instances, 2, 1, None)              # window = 3 frames
        blob_scorer = BlobClipScorer(instances, 2, 1, None, [Point(0, 0, 0.0)])
        for number, (labels, prepared) in enumerate(frames, start=1):
            foreground = labels > 0 if number >= 6 else np.zeros_like(labels, bool)   # seen once it is 20 px
            mask_scorer.add(number, foreground, prepared=prepared)
            blob_scorer.add(number, foreground.astype(np.uint8) * 255, prepared)
        for result in (mask_scorer.result(), blob_scorer.results()[Point(0, 0, 0.0)]):
            instance = result['instances'][0]
            self.assertEqual(instance['window_start'], 6)
            self.assertTrue(instance['detected'])
            self.assertEqual(instance['counted_frames'], 4)
        blob = blob_scorer.results()[Point(0, 0, 0.0)]['instances'][0]
        self.assertEqual((blob['detected_frame'], blob['run_frame']), (8, 8))    # 3rd covered frame


if __name__ == '__main__':
    unittest.main()
