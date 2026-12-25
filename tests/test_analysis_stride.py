"""Adaptive analysis frame skipping: stride with hysteresis against the per-algorithm budget."""

import os
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from unittest.mock import patch

from PySide6.QtWidgets import QApplication

import app
from analysis_stride import AnalysisStride
from params import PARAM_SPECS
from tests import WatchdogTestCase
from tests.test_reconnect import LiveRun, ScriptedCapture


def feed(controller, cost_ms, frames):
    for _ in range(frames):
        controller.record(cost_ms)


class StrideControllerTests(WatchdogTestCase):
    # 15 FPS: one frame period is 66.7 ms

    def test_a_pipeline_over_budget_that_still_keeps_up_analyses_every_frame(self):
        controller = AnalysisStride(max_stride=3, window=10, dwell=10, capture_fps=15.0)
        feed(controller, 60.0, 50)                        # above SuBSENSE's 50 ms, below 66.7 ms
        self.assertEqual(controller.stride, 1)

    def test_real_overload_raises_the_stride_one_step_per_window(self):
        controller = AnalysisStride(max_stride=3, window=10, dwell=10, capture_fps=15.0)
        feed(controller, 90.0, 9)
        self.assertEqual(controller.stride, 1)            # a window is needed first
        feed(controller, 90.0, 1)
        self.assertEqual(controller.stride, 2)            # 90 > 66.7
        feed(controller, 90.0, 20)
        self.assertEqual(controller.stride, 2)            # 90 <= 133.3: keeps up now

    def test_the_stride_never_exceeds_the_maximum(self):
        controller = AnalysisStride(max_stride=3, window=10, dwell=10, capture_fps=15.0)
        feed(controller, 500.0, 100)
        self.assertEqual(controller.stride, 3)

    def test_it_comes_back_only_well_below_one_frame_period(self):
        controller = AnalysisStride(max_stride=3, window=10, dwell=10, capture_fps=15.0)
        feed(controller, 90.0, 10)
        self.assertEqual(controller.stride, 2)
        feed(controller, 60.0, 30)                        # 60 > 0.8 x 66.7: stay (hysteresis)
        self.assertEqual(controller.stride, 2)
        feed(controller, 40.0, 10)                        # 40 < 53.3: back to every frame
        self.assertEqual(controller.stride, 1)

    def test_max_stride_one_turns_skipping_off(self):
        controller = AnalysisStride(max_stride=1, window=10, dwell=10, capture_fps=15.0)
        feed(controller, 500.0, 100)
        self.assertEqual(controller.stride, 1)

    def test_the_frame_period_follows_the_capture_fps(self):
        controller = AnalysisStride(max_stride=3, window=10, dwell=10, capture_fps=30.0)
        feed(controller, 40.0, 10)
        self.assertEqual(controller.stride, 2)            # 40 > 33.3
        self.assertAlmostEqual(controller.analysis_fps, 15.0)


class StrideSettingTests(WatchdogTestCase):
    def test_max_stride_is_a_registered_new_guessed_setting(self):
        spec = PARAM_SPECS['analysis_max_stride']
        self.assertEqual((spec.default, spec.min, spec.max), (2, 1, 4))
        self.assertTrue(spec.new and spec.guessed)


class WorkerStrideTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_an_overloaded_worker_skips_frames_and_tells_the_processor_the_analysis_fps(self):
        processed = []
        with LiveRun([ScriptedCapture()], analysis_max_stride=3, tracker_max_age=5) as run:
            original = run.worker._stabilized_detection_frame

            def slow(frame, settings, processor):
                # a pipeline that needs 150 ms per frame at 15 FPS (2.25 frame periods)
                processed.append(run.worker._reader.read_display(0)['sequence'])
                time.sleep(0.15)
                return original(frame, settings, processor)
            run.worker._stabilized_detection_frame = slow
            self.assertTrue(run.wait_for(
                lambda: run.worker.take_metrics().get('analysis_stride') == 3, 30))
            time.sleep(1.0)
            metrics = run.worker.take_metrics()
            processor_fps = run.worker._last_processor_fps
        self.assertEqual(metrics['analysis_stride'], 3)
        self.assertAlmostEqual(metrics['analysis_fps'], 5.0, places=1)
        self.assertAlmostEqual(processor_fps, 5.0, places=1)
        self.assertAlmostEqual(metrics['max_age_s'], 1.0, places=1)      # 5 frames at 5 FPS
        tail = processed[-4:]
        gaps = [b - a for a, b in zip(tail, tail[1:])]
        self.assertTrue(all(gap >= 3 for gap in gaps), gaps)

    def test_a_worker_that_keeps_up_analyses_every_frame(self):
        with LiveRun([ScriptedCapture()], analysis_max_stride=3) as run:
            self.assertTrue(run.wait_for(lambda: 'analysis_stride' in run.worker.take_metrics(), 10))
            time.sleep(3.0)
            metrics = run.worker.take_metrics()
        self.assertEqual(metrics['analysis_stride'], 1)
        self.assertAlmostEqual(metrics['analysis_fps'], 15.0, places=1)


class EvalStrideTests(WatchdogTestCase):
    def test_eval_stride_keeps_source_frame_numbers_and_sets_the_analysis_fps(self):
        from tools import eval_events

        class Processor:
            def __init__(self):
                self.frames = []

            def process_frame(self, frame, use_artifact_filter=True, frame_idx=None, timestamp=None):
                self.frames.append(frame_idx)
                return {'new_tracks': [1]} if frame_idx == 3 else {}

        processor = Processor()
        frames = iter([object()] * 10)
        result = eval_events.evaluate_clip(processor, eval_events.strided(frames, 3), _label(), 15.0)
        self.assertEqual(processor.frames, [1, 2, 3, 4])      # analysed frames, contiguous like live
        self.assertEqual(result.frame_count, 10)
        self.assertEqual(result.alerts, [(7, 1)])             # the 3rd analysed frame is source frame 7             # source frames, for the hours of video
        self.assertEqual(eval_events.analysis_settings({'a': 1}, 15.0, 3), {'a': 1, '_capture_fps': 5.0})


def _label():
    from types import SimpleNamespace
    return SimpleNamespace(clip='clip.avi', first_frame=5, motion_start_frame=None, negative=False)


class StrideMetricUiTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_the_processing_fps_shows_the_stride_and_the_track_hold_time(self):
        import tempfile
        from pathlib import Path
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as folder:
            store = QSettings(str(Path(folder) / 's.ini'), QSettings.IniFormat)
            with patch.object(app.MainWindow, '_start_gstreamer_probe'), \
                    patch.object(app, 'QSettings', return_value=store):
                window = app.MainWindow(None, None)
            try:
                metrics = {'processing_fps': 7.4, 'analysis_stride': 2, 'analysis_fps': 7.5, 'max_age_s': 2.0}
                window._set_latency_labels({'captured_at': 0.0}, metrics)
                self.assertEqual(window.processing_fps_label.text(), '1/2 · 7.4')   # fits, not elided
                tip = window.processing_fps_label.toolTip()
                self.assertIn('кожен 2-й', tip)
                self.assertIn('7.5', tip)
                self.assertIn('2.0 с', tip)
                window._set_latency_labels({'captured_at': 0.0}, dict(metrics, analysis_stride=1))
                self.assertEqual(window.processing_fps_label.text(), '7.4 к/с')
            finally:
                window.close()
