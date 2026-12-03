"""tools.opt.evaluate: attribution on a clip and aggregation per preset."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.opt.evaluate import ClipRun, aggregate, score_clip


def cdnet_row(source='cdnet', night=False):
    return {
        'clip': 'c.mp4', 'source': source, 'night': night, 'fps': 15.0, 'negative': False,
        'first_object_frame': 20, 'eval_first': 10, 'eval_last': 909,          # 1 minute
        'events': [
            {'object_id': 's1', 'tier': 'required', 'class': 'person', 'kind': 'person',
             'first_object_frame': 20, 'motion_start_frame': 22, 'last_frame': 60},
            {'object_id': 's2', 'tier': 'desired_high', 'class': 'bird', 'kind': 'bird_approaching',
             'first_object_frame': 100, 'motion_start_frame': 100, 'last_frame': 115},
            {'object_id': 's3', 'tier': 'desired', 'class': 'bird', 'kind': 'bird_passing',
             'first_object_frame': 200, 'motion_start_frame': 200, 'last_frame': 205},
        ],
    }


def gt():
    objects = {str(f): [[50, 50, 70, 100, 's1']] for f in range(20, 61)}
    for f in range(100, 116):
        objects[str(f)] = [[150, 20, 170, 40, 's2']]
    for f in range(300, 320):
        objects.setdefault(str(f), []).append([10, 10, 30, 30, 'c7'])       # filtered fragment
    roi = np.ones((180, 320), bool)
    roi[:, 300:] = False
    return {'objects': objects, 'dontcare': {'400': [[200, 100, 240, 140]]}, 'roi_mask': roi}


class ScoreTests(WatchdogTestCase):
    def test_alerts_are_attributed_and_events_scored(self):
        run = ClipRun('c.mp4', alerts=[
            (5, 1, (0, 0, 10, 10)),               # warm-up: ignored
            (25, 2, (52, 55, 72, 105)),           # person, 6 frames after first visible
            (27, 3, (50, 50, 70, 100)),           # duplicate on the person
            (108, 4, (150, 20, 170, 40)),         # approaching bird
            (310, 5, (12, 12, 28, 28)),           # filtered fragment: not a false alarm
            (400, 6, (210, 110, 230, 130)),       # unknown zone only: ignored
            (500, 7, (100, 100, 120, 120)),       # empty area: false alarm
            (510, 8, (305, 10, 315, 20)),         # centre outside ROI: ignored
            (62, 9, (52, 55, 72, 105)),           # 2 frames after the person left: slack
        ])
        score = score_clip(cdnet_row(), gt(), run)
        person, approaching, passing = score['events']
        self.assertTrue(person['detected'])
        self.assertAlmostEqual(person['tta_first_ms'], 6 * 1000 / 15.0)
        self.assertAlmostEqual(person['tta_motion_ms'], 4 * 1000 / 15.0)
        self.assertEqual(person['duplicates'], 2)
        self.assertTrue(approaching['detected'])
        self.assertFalse(passing['detected'])
        self.assertEqual(score['false_alarms'], 1)
        self.assertEqual(score['ignored'], 2)
        self.assertEqual(score['other_object_alerts'], 1)

    def test_procedural_clip_without_gt(self):
        row = {'clip': 'p.avi', 'source': 'procedural', 'night': False, 'fps': 10.0, 'negative': False,
               'first_object_frame': 20, 'eval_first': 1, 'eval_last': 100,
               'events': [{'tier': 'required', 'class': 'person', 'kind': 'person_walker',
                           'first_object_frame': 20, 'motion_start_frame': 20}]}
        run = ClipRun('p.avi', alerts=[(10, 1, None), (25, 2, None)])
        score = score_clip(row, None, run)
        self.assertEqual(score['false_alarms'], 1)
        self.assertTrue(score['events'][0]['detected'])


class CdnetIdTests(WatchdogTestCase):
    def test_cdnet_event_with_integer_id_is_detected_via_c_prefixed_objects(self):
        row = dict(cdnet_row(), events=[{'object_id': 5, 'tier': 'required', 'class': 'vehicle',
                                         'kind': 'vehicle', 'first_object_frame': 20,
                                         'motion_start_frame': 20, 'last_frame': 40}])
        truth = {'objects': {str(f): [[10, 10, 50, 30, 'c5']] for f in range(20, 41)},
                 'dontcare': {}, 'roi_mask': None}
        score = score_clip(row, truth, ClipRun('c.mp4', alerts=[(24, 1, (12, 12, 48, 28))]))
        self.assertTrue(score['events'][0]['detected'])
        self.assertEqual(score['other_object_alerts'], 0)


class AggregateTests(WatchdogTestCase):
    def test_metrics_split_real_and_synthetic_false_alarms(self):
        real = score_clip(cdnet_row(), gt(), ClipRun('c.mp4', alerts=[(500, 1, (100, 100, 120, 120))]))
        synthetic = score_clip(cdnet_row('composite_night', night=True), gt(),
                               ClipRun('n.mp4', alerts=[(25, 2, (52, 55, 72, 105)),
                                                         (108, 3, (150, 20, 170, 40)),
                                                         (600, 4, (100, 100, 120, 120)),
                                                         (700, 5, (100, 100, 120, 120))]))
        runs = [ClipRun('c.mp4', frame_ms=[10.0] * 95 + [50.0] * 5),
                ClipRun('n.mp4', frame_ms=[12.0] * 100, stage_ms={'apply': [5.0, 7.0]})]
        summary, metrics = aggregate([real, synthetic], runs, 'test')
        self.assertEqual(summary['required_total'], 2)
        self.assertEqual(metrics.required_misses, 1)
        self.assertEqual(metrics.desired_weighted, 2)
        self.assertEqual(summary['desired_weighted_max'], 6)
        self.assertAlmostEqual(metrics.fa_per_hour_real, 60.0)       # 1 in 1 minute
        self.assertAlmostEqual(metrics.fa_per_hour_synthetic, 120.0)
        self.assertLessEqual(summary['frame_ms_p95'], 50.0)
        self.assertGreaterEqual(summary['frame_ms_p95'], 12.0)
        self.assertEqual(summary['required_misses_by_class'], {'person': 1})


if __name__ == '__main__':
    unittest.main()
