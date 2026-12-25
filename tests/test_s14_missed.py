"""S14 M: an object is missed when the alarm never went off on it, not when it had no alert of its own."""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import numpy as np

from tests import WatchdogTestCase

from tools import eval_events, missed, track_bench


class CoversTests(WatchdogTestCase):
    def test_a_box_around_two_people_covers_both(self):
        pair = (100, 50, 140, 110)
        self.assertTrue(missed.covers(pair, (102, 52, 118, 108)))
        self.assertTrue(missed.covers(pair, (122, 52, 138, 108)))

    def test_a_box_on_the_legs_is_on_the_person(self):
        self.assertTrue(missed.covers((102, 85, 118, 108), (100, 50, 120, 108)))

    def test_a_box_that_only_touches_does_not_count(self):
        self.assertFalse(missed.covers((100, 50, 140, 110), (136, 50, 156, 110)))
        self.assertFalse(missed.covers((100, 50, 140, 110), (200, 50, 220, 110)))


class CoveredObjectsTests(WatchdogTestCase):
    GT = {'objects': {str(f): [[100, 50, 120, 110, 'c1'], [122, 50, 142, 110, 'c2'], [250, 50, 270, 110, 'c3']]
                      for f in range(10, 40)}}

    def test_who_was_ever_inside_an_alerted_box(self):
        shown = [(f, 7, (98, 48, 144, 112)) for f in range(20, 25)]
        self.assertEqual(missed.covered_objects(shown, self.GT), {'c1', 'c2'})

    def test_a_box_before_the_object_came_does_not_count(self):
        self.assertEqual(missed.covered_objects([(5, 7, (98, 48, 144, 112))], self.GT), set())


class TrackBenchTests(WatchdogTestCase):
    INFO = {'name': 'two', 'seed': 0, 'fps': 16, 'objects': 2}

    def test_the_companion_of_an_alerted_person_is_not_missed(self):
        # truth is in 640 px, boxes in 320 px; both walk side by side inside one box, only one id alerts
        truth = [[(0, 200, 100, 240, 220, 1.0), (1, 244, 100, 284, 220, 1.0)] for _ in range(20)]
        steps = [(i, [(98, 48, 144, 112)] if i >= 5 else [], [3] if i >= 5 else [], [3] if i == 5 else [])
                 for i in range(20)]
        row = track_bench.score(steps, truth, self.INFO)
        self.assertEqual([o['shown'] for o in row['objects']], [True, True])
        self.assertEqual(sum(o['delay_s'] is None for o in row['objects']), 1)
        row.update(algorithm='gsoc', tracker='simple', lost='all', ms_p95=1.0)
        text = track_bench.tables([row])
        self.assertRegex(text, r'\*\*пропущено\*\* \| 0 ')
        self.assertRegex(text, r'\*\*без власної тривоги\*\* \| 1 ')
        self.assertIn('день 2, ніч 0', text)

    def test_nobody_saw_it(self):
        truth = [[(0, 200, 100, 240, 220, 1.0), (1, 500, 100, 540, 220, 1.0)] for _ in range(20)]
        steps = [(i, [(98, 48, 122, 112)], [3], [3] if i == 0 else []) for i in range(20)]
        row = track_bench.score(steps, truth, self.INFO)
        self.assertEqual([o['shown'] for o in row['objects']], [True, False])


class Script:
    """A processor that shows what the test tells it to: {frame: ({id: box}, [new ids])}."""

    def __init__(self, frames):
        self.frames, self.alert_details = frames, []

    def process_frame(self, _frame, use_artifact_filter=False, frame_idx=None, timestamp=None):
        boxes, new = self.frames.get(frame_idx, ({}, []))
        return {'new_tracks': new, 'timings': {}, 'confirmed_boxes': list(boxes.values()), 'confirmed_ids': list(boxes),
                'alert_details': [{'frame': frame_idx, 'id': i, 'box': boxes[i]} for i in new]}


class EvalEventsTests(WatchdogTestCase):
    FRAMES = [np.zeros((8, 24, 3), np.uint8)] * 12          # wide: a box around both people is a third of it (S15 D5)

    def run_clip(self, script, label, **more):
        return eval_events.evaluate_clip(Script(script), self.FRAMES, label, fps=10, artifact_filter=False, **more)

    def test_an_id_that_alerted_earlier_and_still_has_a_box_counts(self):
        box = (1, 1, 5, 5)
        result = self.run_clip({2: ({4: box}, [4]), 8: ({4: box}, [])}, eval_events.Label('a.mp4', first_frame=6))
        self.assertTrue(result.no_own_alert)
        self.assertFalse(result.missed)
        summary = eval_events.summarize_combination('mog2', 'simple', [result])
        self.assertEqual((summary.missed, summary.no_own_alert, summary.false_alarms), (0, 1, 1))

    def test_objects_with_boxes_are_counted_one_by_one_by_day_and_by_night(self):
        gt = {'objects': {str(f): [[0, 0, 4, 8, 'c1'], [4, 0, 8, 8, 'c2'], [40, 0, 44, 8, 'c3']] for f in range(3, 11)},
              'dontcare': {}}
        events = [{'object_id': 'c%d' % i, 'first_object_frame': 3, 'last_frame': 10, 'tier': 'required',
                   'kind': 'person'} for i in (1, 2, 3)]
        script = {5: ({9: (0, 0, 8, 8)}, [9]), 6: ({9: (0, 0, 8, 8)}, [])}
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'b.gt.json').write_text(json.dumps(gt), encoding='utf-8')
            rows = [{'clip': 'b.mp4', 'first_object_frame': 3, 'fps': 10, 'gt': 'b.gt.json', 'events': events,
                     'eval_first': 1, 'eval_last': 12, 'night': night, 'source': 'cdnet'} for night in (False, True)]
            Path(folder, 'labels.json').write_text(json.dumps(rows), encoding='utf-8')
            labels = eval_events.load_labels(Path(folder, 'labels.json'))
            results = [self.run_clip(script, label, clips_dir=folder) for label in labels]
        summary = eval_events.summarize_combination('gsoc', 'simple', results)
        self.assertEqual((summary.events, summary.missed, summary.no_own_alert, summary.false_alarms), (6, 2, 4, 0))
        text = eval_events.format_summary(summary)
        self.assertIn('пропущено', text)
        self.assertIn('без власної тривоги', text)
        self.assertIn('день 3, ніч 3', text)
        self.assertIn('33 %', text)

    def test_the_table_of_the_program(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'labels.json').write_text(json.dumps({'a.mp4': 4}), encoding='utf-8')
            out = StringIO()
            with patch.object(eval_events, 'iter_frames', return_value=iter(self.FRAMES)), \
                    patch.object(eval_events, 'create_processor', return_value=Script({})), redirect_stdout(out):
                eval_events.main([folder, str(Path(folder, 'labels.json')), '--algorithms', 'mog2', '--trackers',
                                  'simple', '--no-artifact-filter'])
        self.assertIn('день 1, ніч 0', out.getvalue())


class RecordedMasksTests(WatchdogTestCase):
    def test_another_model_setting_is_never_answered_from_old_masks(self):
        from unittest.mock import patch
        from tools import track_real
        row, asked = {'clip': 'cdnet/baseline_office.mp4', 'night': False, 'fps': 15.0}, []
        with patch.object(track_real, 'recorded_masks',
                          lambda path, algorithm, settings, *_a: asked.append((path.name, settings['gsoc_replace_rate']))):
            for extra in (None, {'gsoc_replace_rate': 0.01}, {'tracker_max_age': 9}):
                track_real.masks(row, 'gsoc', 'cache', extra)
        self.assertNotEqual(asked[0], asked[1])
        self.assertEqual(asked[1][1], 0.01)
        self.assertEqual(asked[0], asked[2])                 # the tracker does not change the masks


if __name__ == '__main__':
    unittest.main()
