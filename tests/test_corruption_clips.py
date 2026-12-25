"""P0.9 C: deterministic corrupted-frame clips and the OFF vs ON evaluator."""

import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import numpy as np

from tools.make_eval_clips import (
    build_labels,
    build_specs,
    iter_spec_frames,
    write_clip,
)


def spec_named(name):
    return next(spec for spec in build_specs() if spec['name'] == name)


class CorruptionClipTests(WatchdogTestCase):
    def test_clips_and_labels_mark_every_injected_frame(self):
        labels = {label.clip: label for label in build_labels(build_specs())}
        expected = {
            'corrupt_static.avi': [50, 80, 110, 140, 170, 171, 172, *range(200, 210)],
            'corrupt_shadows.avi': [50, 80, 110, 140, 170, 171, 172, *range(200, 210)],
            'person_corrupt.avi': [25, 50, 65, 80, 95, 96, 97, *range(110, 120)],
            'vehicle_corrupt.avi': [25, 50, 65, 80, 95, 96, 97, *range(110, 120)],
            'small_corrupt.avi': [25, 50, 65, 80, 95, 96, 97, *range(110, 120)],
            'lights_on.avi': [],
        }
        for clip, frames in expected.items():
            with self.subTest(clip=clip):
                self.assertEqual(list(labels[clip].corrupted_frames), frames)
        self.assertTrue(labels['corrupt_static.avi'].negative)
        self.assertFalse(labels['person_corrupt.avi'].negative)

    def test_injected_frames_have_the_scheduled_content(self):
        frames = list(iter_spec_frames(spec_named('person_corrupt.avi')))
        self.assertEqual(int(frames[25 - 1].max()), 0)                 # black
        self.assertTrue(np.all(frames[50 - 1] == 128))                 # gray
        self.assertTrue(np.all(frames[65 - 1] == (0, 135, 0)))         # green
        smear = frames[80 - 1]
        half = smear.shape[0] // 2
        self.assertTrue(np.all(smear[half:] == smear[half - 1]))       # smear
        self.assertFalse(np.all(frames[81 - 1][half:] == frames[81 - 1][half - 1]))

    def test_generation_is_deterministic(self):
        spec = spec_named('corrupt_static.avi')
        first = list(iter_spec_frames(spec))
        second = list(iter_spec_frames(spec))
        for a, b in zip(first, second):
            np.testing.assert_array_equal(a, b)


class LabelParsingTests(WatchdogTestCase):
    def test_corrupted_frames_load_from_json_and_csv_cells(self):
        import csv
        import json

        from tools.eval_events import load_labels

        with tempfile.TemporaryDirectory() as folder:
            json_path = Path(folder) / 'labels.json'
            json_path.write_text(json.dumps([
                {'clip': 'a.avi', 'first_object_frame': 1, 'corrupted_frames': [50, 80]},
                {'clip': 'b.avi', 'first_object_frame': 1, 'corrupted_frames': 7},
            ]), encoding='utf-8')
            csv_path = Path(folder) / 'labels.csv'
            with csv_path.open('w', newline='', encoding='utf-8') as stream:
                writer = csv.writer(stream)
                writer.writerow(['clip', 'first_object_frame', 'corrupted_frames'])
                writer.writerow(['a.avi', 1, '50,80'])
                writer.writerow(['b.avi', 1, '[50 80]'])
                writer.writerow(['c.avi', 1, ''])
            from_json = load_labels(json_path)
            from_csv = load_labels(csv_path)
            zero_based = load_labels(csv_path, zero_based=True)
        self.assertEqual(from_json[0].corrupted_frames, (50, 80))
        self.assertEqual(from_json[1].corrupted_frames, (7,))
        self.assertEqual([label.corrupted_frames for label in from_csv],
                         [(50, 80), (50, 80), ()])
        self.assertEqual(zero_based[0].corrupted_frames, (51, 81))


class EvaluatorTests(WatchdogTestCase):
    def test_filter_on_rejects_every_injection_and_avoids_model_resets(self):
        from tools.eval_corruption import compare
        from tools.make_eval_clips import labels_payload
        from tools.eval_events import load_labels
        import json

        specs = [spec_named('corrupt_static.avi'), spec_named('lights_on.avi')]
        with tempfile.TemporaryDirectory() as folder:
            for spec in specs:
                write_clip(spec, folder)
            labels_path = Path(folder) / 'labels.json'
            labels_path.write_text(json.dumps(labels_payload(specs)), encoding='utf-8')
            rows = compare(folder, load_labels(labels_path), ['mog2'], ['simple'])
        by_clip = {row['clip']: row for row in rows}

        static = by_clip['corrupt_static.avi']
        self.assertEqual(static['on']['true_rej'], static['on']['labelled'])
        self.assertEqual(static['on']['false_rej'], 0)
        self.assertEqual(static['on']['resets'], 0)
        self.assertEqual(static['off']['true_rej'], 0)
        self.assertGreater(static['off']['resets'], 0)

        lights = by_clip['lights_on.avi']
        self.assertEqual(lights['on']['false_rej'], 0)
        self.assertEqual(lights['on']['resets'], 0)  # the step is evened out before the model (S13 T6)


if __name__ == '__main__':
    unittest.main()
