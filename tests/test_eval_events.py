import json
import tempfile
import unittest

from tests import WatchdogTestCase
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from frame_processor import MOG2FrameProcessor
from tools.eval_events import (
    BASE_SETTINGS,
    ClipResult,
    Label,
    evaluate_clip,
    format_summary,
    load_labels,
    main,
    summarize_combination,
)


class FakeProcessor:
    def __init__(self, alert_frames):
        self.alert_frames = set(alert_frames)
        self.calls = []

    def process_frame(self, frame, use_artifact_filter=False, frame_idx=None):
        self.calls.append(frame_idx)
        return {
            'new_tracks': [1] if frame_idx in self.alert_frames else [],
            'timings': {'blur': 1.0},
        }


def synthetic_frames(total_frames=43, first_visible=13):
    rng = np.random.default_rng(20261128)
    background = rng.integers(40, 60, size=(120, 160), dtype=np.uint8)
    for frame_number in range(1, total_frames + 1):
        noise = rng.integers(-2, 3, size=background.shape).astype(np.int16)
        gray = np.clip(background.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        frame = np.dstack((gray, gray, gray))
        x = -12 + (frame_number - (first_visible - 1)) * 4
        if 0 <= x < 148:
            frame[54:70, x:x + 12] = 220
        yield frame


class EvalEventsTests(WatchdogTestCase):
    def test_load_labels_supports_json_mapping_and_list(self):
        with tempfile.TemporaryDirectory() as directory:
            mapping_path = Path(directory) / 'labels.json'
            mapping_path.write_text(
                json.dumps({
                    'a.mp4': 12,
                    'b.mp4': {'first_frame': 7, 'fps': 25},
                }),
                encoding='utf-8',
            )
            loaded = load_labels(mapping_path)
            self.assertEqual([label.clip for label in loaded], ['a.mp4', 'b.mp4'])
            self.assertEqual([label.first_frame for label in loaded], [12, 7])
            self.assertEqual(loaded[1].fps, 25)

            list_path = Path(directory) / 'labels_list.json'
            list_path.write_text(
                json.dumps([
                    {'clip': 'c.mp4', 'first_object_frame': 9},
                ]),
                encoding='utf-8',
            )
            loaded = load_labels(list_path)
            self.assertEqual(loaded[0].clip, 'c.mp4')
            self.assertEqual(loaded[0].first_frame, 9)

    def test_load_labels_supports_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'labels.csv'
            path.write_text(
                'clip,first_object_frame,fps\na.mp4,11,30\n',
                encoding='utf-8',
            )
            loaded = load_labels(path)
            self.assertEqual(loaded[0].clip, 'a.mp4')
            self.assertEqual(loaded[0].first_frame, 11)
            self.assertEqual(loaded[0].fps, 30)

    def test_evaluate_clip_reports_false_alarms_and_time_to_alert(self):
        frames = [np.zeros((8, 8, 3), dtype=np.uint8) for _ in range(6)]
        processor = FakeProcessor(alert_frames=(3, 5))

        result = evaluate_clip(
            processor,
            frames,
            Label('clip.mp4', first_frame=4),
            fps=10,
            artifact_filter=False,
        )

        self.assertEqual(result.alerts, [(3, 1), (5, 1)])
        self.assertEqual(result.false_alarms, 1)
        self.assertEqual(result.first_alert_frame, 5)
        self.assertEqual(result.time_to_alert_frames, 2)
        self.assertEqual(result.time_to_alert_ms, 200.0)
        self.assertFalse(result.missed)
        self.assertEqual(processor.calls, list(range(1, 7)))

    def test_summarize_combination_aggregates_metrics_and_stage_timings(self):
        results = [
            ClipResult(
                name='a.mp4',
                first_frame=10,
                fps=10,
                frame_count=100,
                alerts=[(8, 1), (12, 1), (13, 2)],
                timings={'blur': [1.0, 3.0]},
            ),
            ClipResult(
                name='b.mp4',
                first_frame=5,
                fps=20,
                frame_count=200,
                alerts=[],
                timings={'blur': [2.0]},
            ),
        ]

        summary = summarize_combination('mog2', 'simple', results)

        self.assertEqual(summary.algorithm, 'mog2')
        self.assertEqual(summary.tracker, 'simple')
        self.assertEqual(summary.detected, 1)
        self.assertEqual(summary.missed, 1)
        self.assertEqual(summary.false_alarms, 1)
        self.assertEqual(summary.mean_tta_frames, 3.0)
        self.assertEqual(summary.mean_tta_ms, 300.0)
        self.assertAlmostEqual(summary.false_alarms_per_hour, 180.0)
        self.assertEqual(summary.stage_timings['blur'], 2.0)
        self.assertIn('MOG2 + simple', format_summary(summary))
        self.assertIn('false alarms/h', format_summary(summary))

    def test_evaluate_clip_uses_real_processing_core(self):
        settings = dict(
            BASE_SETTINGS,
            warmup_frames=6,
            preprocessing_blur_size=0,
            mog2_detect_shadows=False,
            morph_open_size=1,
            morph_close_size=3,
            min_area=20,
            signal_frames=2,
            tracker_confirm_n=2,
            tracker_confirm_m=3,
            tracker_displacement_pct=0.5,
            ocsort_min_hits=2,
            tracker_max_age=10,
            ocsort_max_age=10,
            alert_cooldown_s=2.0,
        )
        processor = MOG2FrameProcessor(settings)
        processor.start_detection()
        processor.mask_pipe = Mock(side_effect=lambda image: image)

        result = evaluate_clip(
            processor,
            synthetic_frames(),
            Label('synthetic.mp4', first_frame=13),
            fps=30,
            artifact_filter=False,
        )

        self.assertTrue(result.alerts, 'expected at least one real alert')
        self.assertEqual(result.false_alarms, 0)
        self.assertFalse(result.missed)
        self.assertGreaterEqual(result.time_to_alert_frames, 1)
        self.assertLessEqual(result.time_to_alert_frames, 6)
        self.assertIn('blur', result.timings)

    def test_main_prints_one_table_per_combination(self):
        with tempfile.TemporaryDirectory() as directory:
            clips = Path(directory) / 'clips'
            clips.mkdir()
            labels_path = Path(directory) / 'labels.json'
            labels_path.write_text(
                json.dumps({'a.mp4': 4}),
                encoding='utf-8',
            )
            frames = [np.zeros((8, 8, 3), dtype=np.uint8) for _ in range(6)]
            with patch('tools.eval_events.iter_frames', return_value=iter(frames)), \
                 patch(
                     'tools.eval_events.create_processor',
                     return_value=FakeProcessor(alert_frames=(3, 5)),
                 ):
                with patch('sys.argv', [
                    'eval_events.py',
                    str(clips),
                    str(labels_path),
                    '--algorithms', 'mog2',
                    '--trackers', 'simple',
                    '--fps', '10',
                    '--no-artifact-filter',
                ]):
                    from contextlib import redirect_stdout
                    from io import StringIO

                    output = StringIO()
                    with redirect_stdout(output):
                        exit_code = main()

        self.assertEqual(exit_code, 0)
        self.assertIn('MOG2 + simple', output.getvalue())
        self.assertIn('a.mp4', output.getvalue())
        self.assertIn('Per-stage timing', output.getvalue())


if __name__ == '__main__':
    unittest.main()
