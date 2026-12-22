"""Corrupted-frame filter (P0.9): module, eval pipeline and CaptureWorker."""

import unittest

from tests import WatchdogTestCase

import cv2
import numpy as np

from app import DEFAULT_SETTINGS, CaptureWorker
from corruption import CORRUPTED, DEGRADED, RECOVERED, CorruptionFilter
from frame_processor import (
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    SubsenseFrameProcessor,
)
from tests.test_stabilizer import textured_scene, view


ONLINE = (SubsenseFrameProcessor, GSOCFrameProcessor, MOG2FrameProcessor)
SIZES = ((320, 180), (640, 360))
KINDS = ('black', 'gray', 'green', 'smear')


def scene_frames(count, size=(320, 180), seed=3):
    """Static textured scene with sensor noise, BGR frames of ``size``."""
    width, height = size
    scene = cv2.resize(textured_scene(), (width + 80, height + 80))
    rng = np.random.default_rng(seed)
    for _ in range(count):
        frame = view(scene, 0, 0, width=width, height=height, margin=40)
        noise = rng.integers(-2, 3, size=frame.shape)
        yield np.clip(frame.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def corrupt(frame, kind):
    frame = frame.copy()
    half = frame.shape[0] // 2
    if kind == 'black':
        frame[:] = 0
    elif kind == 'gray':
        frame[:] = 128
    elif kind == 'green':
        frame[:] = (0, 135, 0)  # all-zero YUV decoded as BGR
    elif kind == 'smear':
        frame[half:] = frame[half - 1]  # lower half: last good row streaked down
    else:
        raise ValueError(kind)
    return frame


def warmed_filter(size=(320, 180), frames=30, **settings):
    corruption_filter = CorruptionFilter(settings)
    for frame in scene_frames(frames, size):
        assert corruption_filter.process(frame).accepted
    return corruption_filter


class FilterTests(WatchdogTestCase):
    def test_each_injected_corruption_is_rejected(self):
        for size in SIZES:
            for kind in KINDS:
                with self.subTest(size=size, kind=kind):
                    corruption_filter = warmed_filter(size)
                    frame = next(scene_frames(1, size, seed=9))
                    result = corruption_filter.process(corrupt(frame, kind))
                    self.assertFalse(result.accepted, result.metrics)
                    self.assertIsNotNone(result.reason)

    def test_bursts_are_rejected_whole_because_baselines_skip_rejected_frames(self):
        for length in (1, 3, 10):
            with self.subTest(length=length):
                corruption_filter = warmed_filter()
                frames = list(scene_frames(length + 1, seed=11))
                results = [
                    corruption_filter.process(corrupt(frame, 'smear'))
                    for frame in frames[:length]
                ]
                self.assertEqual([r.accepted for r in results], [False] * length)
                self.assertTrue(corruption_filter.process(frames[-1]).accepted)

    def test_brightness_step_with_texture_is_accepted(self):
        for gain in (1.5, 0.5, 2.0):
            with self.subTest(gain=gain):
                corruption_filter = warmed_filter()
                for frame in scene_frames(10, seed=5):
                    lit = np.clip(frame.astype(np.float32) * gain, 0, 255)
                    result = corruption_filter.process(lit.astype(np.uint8))
                    self.assertTrue(result.accepted, result.reason)

    def test_generated_eval_clips_reject_exactly_the_injected_frames(self):
        """Clean clips: 0 rejections; P0.9 clips: exactly the labelled ones."""
        from tools.make_eval_clips import build_specs, corrupted_frame_numbers
        from tools.make_eval_clips import iter_spec_frames

        for spec in build_specs():
            with self.subTest(clip=spec['name']):
                corruption_filter = CorruptionFilter({})
                rejected = [
                    number
                    for number, frame in enumerate(iter_spec_frames(spec), start=1)
                    if not corruption_filter.process(frame).accepted
                ]
                expected = corrupted_frame_numbers(
                    spec.get('corruptions', ()), spec['frames']
                )
                self.assertEqual(rejected, expected)

    def test_safety_valve_accepts_the_frame_after_m_rejections_exactly_once(self):
        corruption_filter = warmed_filter(corruption_valve_frames=25)
        black = np.zeros((180, 320, 3), dtype=np.uint8)
        results = [corruption_filter.process(black) for _ in range(60)]
        accepted = [r.accepted for r in results]
        self.assertEqual(accepted[:25], [False] * 25)
        self.assertEqual(accepted[25:], [True] * 35)
        events = [r.event for r in results]
        self.assertEqual(events.count(DEGRADED), 1)
        self.assertEqual(events[25], DEGRADED)
        self.assertEqual(events.count(CORRUPTED), 1)
        self.assertEqual(corruption_filter.rejected_total, 25)

        textured = [corruption_filter.process(f) for f in scene_frames(5, seed=8)]
        self.assertTrue(all(r.accepted for r in textured))
        self.assertEqual([r.event for r in textured].count(RECOVERED), 1)

    def test_events_are_reported_only_on_state_changes(self):
        corruption_filter = warmed_filter()
        good = list(scene_frames(4, seed=12))
        sequence = [good[0], corrupt(good[1], 'black'), corrupt(good[1], 'gray'),
                    good[2], good[3]]
        events = [corruption_filter.process(frame).event for frame in sequence]
        self.assertEqual(events, [None, CORRUPTED, None, RECOVERED, None])

    def test_large_dark_object_close_to_the_camera_is_accepted_at_once(self):
        corruption_filter = warmed_filter()
        for frame in scene_frames(10, seed=6):
            frame[18:162, 60:220] = 30  # a dark coat over 40% of the frame
            result = corruption_filter.process(frame)
            self.assertTrue(result.accepted, result.reason)

    def test_degraded_state_recovers_only_when_the_old_normal_returns(self):
        corruption_filter = warmed_filter(corruption_valve_frames=5)
        smeared = [corrupt(f, 'smear') for f in scene_frames(30, seed=13)]
        events = [corruption_filter.process(frame).event for frame in smeared]
        self.assertEqual(events.count(DEGRADED), 1)
        self.assertNotIn(RECOVERED, events)  # still smeared: no false recovery
        clean = [corruption_filter.process(f).event for f in scene_frames(3, seed=14)]
        self.assertEqual(clean[0], RECOVERED)
        self.assertFalse(corruption_filter.degraded)

    def test_repeated_valve_while_degraded_reports_degraded_once(self):
        corruption_filter = warmed_filter(corruption_valve_frames=3)
        frames = list(scene_frames(40, seed=15))
        events = []
        for index, frame in enumerate(frames):
            # Alternating corruption kinds keep tripping the valve.
            kind = ('black', 'smear')[(index // 6) % 2]
            events.append(corruption_filter.process(corrupt(frame, kind)).event)
        self.assertEqual(events.count(DEGRADED), 1, events)
        self.assertEqual(events.count(CORRUPTED), 1, events)
        self.assertNotIn(RECOVERED, events)

    def test_processing_size_change_restarts_the_baseline(self):
        corruption_filter = warmed_filter(size=(160, 160))
        frame = next(scene_frames(1, size=(120, 160)))
        self.assertTrue(corruption_filter.process(frame).accepted)

    def test_defocused_object_filling_the_view_is_delayed_at_most_two_frames(self):
        corruption_filter = warmed_filter()
        accepted = []
        for frame in scene_frames(6, seed=16):
            blurred = cv2.GaussianBlur(frame, (0, 0), 8)
            accepted.append(corruption_filter.process(blurred).accepted)
        self.assertEqual(accepted, [False, False, True, True, True, True])

    def test_smear_runs_are_not_capped_like_texture_only_rejections(self):
        corruption_filter = warmed_filter()
        frames = [corrupt(f, 'smear') for f in scene_frames(10, seed=17)]
        self.assertFalse(any(corruption_filter.process(f).accepted for f in frames))

    def test_disabled_filter_accepts_everything(self):
        corruption_filter = CorruptionFilter({'corruption_filter_enabled': False})
        black = np.zeros((180, 320, 3), dtype=np.uint8)
        self.assertTrue(all(corruption_filter.process(black).accepted for _ in range(5)))


def object_frames(count, enter=40, corrupted=(), kind='black'):
    """A bright box drifting across the textured scene; some frames corrupted."""
    for index, frame in enumerate(scene_frames(count, seed=21), start=1):
        if index >= enter:
            x = 20 + (index - enter) * 2
            frame[60:110, x:x + 30] = 230
        if index in corrupted:
            frame = corrupt(frame, kind)
        yield frame


class EvalPipelineTests(WatchdogTestCase):
    """tools.eval_events order: filter -> stabilizer -> exposure guard -> model."""

    def _run(self, processor_class, filter_on, corrupted, kind):
        from tools.eval_events import make_clip_transform

        settings = dict(
            DEFAULT_SETTINGS, _capture_fps=25.0, corruption_filter_enabled=filter_on
        )
        processor = processor_class(settings)
        processor.start_detection()
        transform = make_clip_transform(settings, 0, processor)
        alerts, reached, active_after_alert = [], [], []
        for index, frame in enumerate(
            object_frames(110, corrupted=corrupted, kind=kind), start=1
        ):
            frame = transform(frame) if transform is not None else frame
            if frame is None:
                continue
            reached.append(index)
            result = processor.process_frame(frame, frame_idx=index)
            alerts.extend(index for _ in result['new_tracks'])
            if alerts:
                active_after_alert.append(bool(result['active_ids']))
        return processor, alerts, reached, active_after_alert

    def test_injected_corruption_is_skipped_without_reset_or_alert_gap(self):
        corrupted = {70, 80, 81, 82, *range(90, 100)}
        for processor_class in ONLINE:
            for kind in KINDS:
                with self.subTest(processor=processor_class.__name__, kind=kind):
                    processor, alerts, reached, active = self._run(
                        processor_class, True, corrupted, kind
                    )
                    self.assertFalse(corrupted & set(reached))
                    self.assertEqual(processor.scene_resets, 0)
                    self.assertTrue(alerts and alerts[0] < 70, alerts)
                    self.assertTrue(all(active), 'alert gap after a skipped frame')

    def test_without_the_filter_one_black_frame_resets_the_model(self):
        processor, _, reached, _ = self._run(MOG2FrameProcessor, False, {70}, 'black')
        self.assertIn(70, reached)
        self.assertEqual(processor.scene_resets, 1)


class WorkerTests(WatchdogTestCase):
    def _worker(self, **overrides):
        settings = dict(DEFAULT_SETTINGS, processing_max_dimension=320, **overrides)
        worker = CaptureWorker('rtsp', 'rtsp://example', '', settings)
        statuses = []
        worker.statusChanged.connect(statuses.append)
        return worker, settings, statuses

    def test_old_absolute_check_is_gone(self):
        self.assertFalse(hasattr(CaptureWorker, '_is_frame_corrupted'))

    def test_corrupted_frame_is_skipped_and_status_emitted_on_changes_only(self):
        worker, settings, statuses = self._worker()
        processor = MOG2FrameProcessor(settings)
        good = list(scene_frames(14, seed=4))
        frames = good[:10] + [np.zeros_like(good[0])] * 3 + good[10:]
        reasons = [
            worker._stabilized_detection_frame(frame, settings, processor).corruption_reason
            for frame in frames
        ]
        self.assertEqual([r is not None for r in reasons], [False] * 10 + [True] * 3 + [False] * 4)
        self.assertEqual(len(statuses), 2, statuses)
        self.assertTrue(statuses[0].startswith('Биті кадри · пропускаю'))
        self.assertEqual(statuses[1], 'Сигнал відновлено')
        self.assertEqual(worker.take_metrics()['corrupted_frames'], 3)

    def test_signal_degraded_status_is_emitted_once(self):
        worker, settings, statuses = self._worker(corruption_valve_frames=5)
        processor = MOG2FrameProcessor(settings)
        for frame in scene_frames(10, seed=4):
            worker._stabilized_detection_frame(frame, settings, processor)
        black = np.zeros((180, 320, 3), dtype=np.uint8)
        for _ in range(30):
            worker._stabilized_detection_frame(black, settings, processor)
        self.assertEqual(
            statuses.count('Сигнал погіршено · прийнято як нову норму'), 1, statuses
        )


class RegistryTests(WatchdogTestCase):
    def test_filter_settings_are_registered_and_old_keys_still_load(self):
        from params import PARAM_SPECS, PIPELINE_ORDER, sanitize_settings

        expected = {
            'corruption_filter_enabled': True,
            'corruption_laplacian_ratio': 0.35,
            'corruption_gradient_ratio': 0.35,
            'corruption_smear_share': 0.2,
            'corruption_changed_fraction': 0.25,
            'corruption_uniform_ratio': 0.15,
            'corruption_valve_frames': 25,
        }
        for key, default in expected.items():
            with self.subTest(key=key):
                spec = PARAM_SPECS[key]
                self.assertEqual(spec.default, default)
                self.assertEqual(spec.section, PIPELINE_ORDER[1])
                self.assertTrue(spec.ui)
                self.assertTrue(spec.tooltip.startswith('[NEW] [ПРИПУЩЕННЯ] '))
        from params import LEGACY_ONLY_KEYS
        for key in ('corruption_laplacian_threshold', 'corruption_gradient_std_threshold'):
            # read only by the removed CVVideoChange: no longer registered, ignored on load
            self.assertNotIn(key, PARAM_SPECS)
            self.assertIn(key, LEGACY_ONLY_KEYS)
        loaded = sanitize_settings({'corruption_laplacian_threshold': 40.0})
        self.assertTrue(loaded['corruption_filter_enabled'])


if __name__ == '__main__':
    unittest.main()
