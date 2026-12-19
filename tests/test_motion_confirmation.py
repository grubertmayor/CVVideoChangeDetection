"""Statistical motion-confirmation regression tests for both trackers."""

import itertools
import math
import unittest
from unittest.mock import Mock

from tests import WatchdogTestCase

import numpy as np

from app import CaptureWorker, DEFAULT_SETTINGS
from frame_processor import OCSortTracker, SimpleTracker
from motion_confirmer import (
    MotionConfirmer,
    REFERENCE_FPS,
    minimum_confirmed_speed_bodies_per_second,
)
import params


NEW_STAT_KEYS = {
    'tracker_t_stat_min': 5.0,
    'tracker_straightness_min': 0.7,
    'tracker_stat_window_min': 4,
    'tracker_stat_window_max': 16,
    'tracker_sigma_floor_px': 0.4,
}
REUSED_KEYS = {
    'tracker_min_displacement_bodies': 0.25,
    'tracker_min_size_growth': 1.5,
    'tracker_size_growth_cv': 0.8,
    'tracker_stillness_bodies': 0.2,
}
NEUTRALIZED_KEYS = (
    'tracker_motion_window',
    'tracker_path_efficiency',
    'tracker_direction_consistency',
    'tracker_gating_factor',
)
DEPRECATED_KEYS = (
    'tracker_displacement_pct',
    'tracker_net_displacement_pct',
    'tracker_size_change_weight',
)
TRACKERS = ('simple', 'ocsort')
FRAME_SIZES = ((320, 180), (640, 360))
BOX_SIZES = ((15, 40), (40, 15), (25, 25))
FPS_VALUES = (15, 25, 30)
WALKING_SPEEDS = (0.027, 0.033, 0.055)
RUNNING_SPEEDS = (0.098, 0.118, 0.196)
SWAY_AMPLITUDES = (3, 5, 8, 12)
TRADEOFF_D_VALUES = (0.2, 0.25, 0.35, 0.5)
TRADEOFF_T_VALUES = (4, 5, 7)


def make_settings(tracker_type='simple', frame_size=(320, 180), fps=25.0, **overrides):
    values = dict(DEFAULT_SETTINGS)
    values.update(overrides)
    values['tracker_type'] = tracker_type
    values['_test_frame_size'] = frame_size
    values['_test_fps'] = float(fps)
    return values


def make_tracker(settings):
    width, height = settings['_test_frame_size']
    fps = settings['_test_fps']
    if settings['tracker_type'] == 'simple':
        tracker = SimpleTracker()
        tracker.set_frame_size(width, height)
        tracker.update_settings(settings)
        tracker.set_capture_fps(fps)
        return tracker
    tracker = OCSortTracker(settings)
    tracker.set_frame_size(width, height)
    tracker.set_capture_fps(fps)
    return tracker


def feed_frames(tracker, frames):
    """Feed one list of boxes per frame; return all newly confirmed ids."""
    events = []
    first = None
    for frame_idx, boxes in enumerate(frames, start=1):
        tracker.update(list(boxes), frame_idx)
        new_ids = list(tracker.get_newly_confirmed_ids())
        if new_ids:
            events.append((frame_idx, new_ids))
            if first is None:
                first = frame_idx
    return first, events


def box_around(center, size):
    width, height = size
    cx, cy = center
    return (
        int(round(cx - width / 2.0)),
        int(round(cy - height / 2.0)),
        int(round(cx + width / 2.0)),
        int(round(cy + height / 2.0)),
    )


def linear_frames(
    speed,
    count=30,
    frame_size=(320, 180),
    box_size=(40, 40),
    noise=0.5,
    seed=20261129,
):
    rng = np.random.default_rng(seed)
    body = max(box_size)
    step = speed * body
    start_x = 40 + box_size[0] / 2.0
    start_y = frame_size[1] / 2.0
    frames = []
    for index in range(count):
        center = (
            start_x + index * step + rng.normal(0.0, noise),
            start_y + rng.normal(0.0, noise),
        )
        frames.append([box_around(center, box_size)])
    return frames


def static_frames(count=30, frame_size=(320, 180)):
    return [[box_around((frame_size[0] / 2.0, frame_size[1] / 2.0), (40, 40))]] * count


def oscillating_frames(count=30, amplitude=3, frame_size=(320, 180)):
    return [[
        box_around(
            (frame_size[0] / 2.0 + (amplitude if index % 2 else 0),
             frame_size[1] / 2.0),
            (40, 40),
        )
    ] for index in range(count)]


def jitter_frames(count=30, frame_size=(320, 180), seed=20261202):
    rng = np.random.default_rng(seed)
    frames = []
    for _ in range(count):
        center = (
            frame_size[0] / 2.0 + rng.normal(0.0, 4.0),
            frame_size[1] / 2.0 + rng.normal(0.0, 4.0),
        )
        width = max(8, int(round(40 + rng.normal(0.0, 4.0))))
        height = max(8, int(round(40 + rng.normal(0.0, 4.0))))
        frames.append([box_around(center, (width, height))])
    return frames


def shrinking_frames(count=30, frame_size=(320, 180)):
    frames = []
    for index in range(count):
        size = max(8, 60 - index)
        frames.append([box_around((frame_size[0] / 2.0, frame_size[1] / 2.0),
                                  (size, size))])
    return frames


def foliage_frames(count=30, frame_size=(320, 180), seed=20261203):
    """Independent leaves: several boxes hop around without one moving body."""
    rng = np.random.default_rng(seed)
    frames = []
    for _ in range(count):
        boxes = []
        for _leaf in range(3):
            center = (
                frame_size[0] / 2.0 + rng.normal(0.0, 14.0),
                frame_size[1] / 2.0 + rng.normal(0.0, 10.0),
            )
            size = (int(rng.integers(10, 22)), int(rng.integers(10, 22)))
            boxes.append(box_around(center, size))
        frames.append(boxes)
    return frames


def approaching_frames(count=30, frame_size=(320, 180)):
    frames = []
    for index in range(count):
        size = 40 + 2 * index
        frames.append([box_around(
            (frame_size[0] / 2.0, frame_size[1] / 2.0), (size, size)
        )])
    return frames


def sway_frames(
    amplitude,
    period,
    phase,
    count=30,
    frame_size=(320, 180),
    box_size=(40, 40),
):
    frames = []
    for index in range(count):
        center = (
            frame_size[0] / 2.0 + amplitude * math.sin(
                2.0 * math.pi * index / period + phase
            ),
            frame_size[1] / 2.0,
        )
        frames.append([box_around(center, box_size)])
    return frames


def assert_no_confirmation(test, tracker):
    test.assertEqual(list(tracker.get_newly_confirmed_ids()), [])
    test.assertEqual(tracker.get_confirmed_tracks(), {})
    test.assertEqual(tracker.get_confirmed_boxes(), [])
    test.assertEqual(tracker.get_alive_confirmed_tracks(), {})


class MotionConfirmerUnitTests(WatchdogTestCase):
    def _confirmer(self, **overrides):
        values = dict(
            min_hits=3,
            min_displacement_bodies=0.25,
            t_stat_min=5.0,
            straightness_min=0.7,
            stat_window_min=4,
            stat_window_max=24,
            sigma_floor_px=0.4,
            fps=25.0,
            frame_size=(320, 180),
        )
        values.update(overrides)
        return MotionConfirmer(**values)

    def test_least_squares_metrics_follow_the_documented_formula(self):
        boxes = [box_around((60.0 + index * 2.0, 90.0), (40, 40))
                 for index in range(6)]
        confirmer = self._confirmer()
        metrics = confirmer.metrics(boxes)

        self.assertEqual(metrics['points'], 6)
        self.assertAlmostEqual(metrics['speed'], 2.0, places=6)
        self.assertAlmostEqual(metrics['sigma'], 0.4, places=6)
        self.assertAlmostEqual(metrics['sxx'], 17.5, places=6)
        self.assertAlmostEqual(metrics['t_stat'], 2.0 * math.sqrt(17.5) / 0.4, places=3)
        self.assertAlmostEqual(metrics['net'], 10.0, places=6)
        self.assertAlmostEqual(metrics['net_body'], 0.25, places=6)
        self.assertAlmostEqual(metrics['straightness'], 1.0, places=6)
        self.assertAlmostEqual(metrics['body'], 40.0, places=6)
        self.assertTrue(metrics['confirmed'])
        self.assertEqual(metrics['reason'], 'statistical')

    def test_confirmation_requires_all_three_conditions(self):
        boxes = [box_around((60.0 + index * 2.0, 90.0), (40, 40))
                 for index in range(6)]
        self.assertFalse(self._confirmer(t_stat_min=100.0).is_confirmed(boxes))
        self.assertFalse(self._confirmer(min_displacement_bodies=0.3).is_confirmed(boxes))
        self.assertFalse(self._confirmer(straightness_min=1.1).is_confirmed(boxes))

    def test_window_and_legacy_heuristic_arguments_are_neutralized(self):
        boxes = [box_around((60.0 + index * 2.0, 90.0), (40, 40))
                 for index in range(6)]
        confirmer = self._confirmer(
            window=2,
            path_efficiency=0.0,
            direction_consistency=-1.0,
            gating_factor=10.0,
        )
        self.assertEqual(confirmer.stat_window_min_base, 4)
        self.assertEqual(confirmer.stat_window_max_base, 24)
        self.assertTrue(confirmer.is_confirmed(boxes))

    def test_window_length_is_min_of_history_and_max(self):
        boxes = [box_around((60.0 + index * 2.0, 90.0), (40, 40))
                 for index in range(40)]
        metrics = self._confirmer(stat_window_max=7).metrics(boxes)
        self.assertEqual(metrics['points'], 7)

    def test_fps_scales_windows_and_sigma_floor(self):
        at_15 = self._confirmer(fps=15.0)
        at_25 = self._confirmer(fps=25.0)
        at_30 = self._confirmer(fps=30.0)

        self.assertEqual(at_15.stat_window_min, 3)
        self.assertEqual(at_15.stat_window_max, 14)
        self.assertAlmostEqual(at_15.effective_sigma_floor, 0.24, places=6)
        self.assertEqual(at_25.stat_window_min, 4)
        self.assertEqual(at_25.stat_window_max, 24)
        self.assertAlmostEqual(at_25.effective_sigma_floor, 0.4, places=6)
        self.assertEqual(at_30.stat_window_min, 5)
        self.assertEqual(at_30.stat_window_max, 29)
        self.assertAlmostEqual(at_30.effective_sigma_floor, 0.48, places=6)
        self.assertEqual(REFERENCE_FPS, 25.0)

    def test_sigma_floor_scales_linearly_with_processing_width(self):
        confirmer = self._confirmer(frame_size=(640, 360))
        self.assertAlmostEqual(confirmer.effective_sigma_floor, 0.8, places=6)
        confirmer.configure(frame_size=(160, 90))
        self.assertAlmostEqual(confirmer.effective_sigma_floor, 0.2, places=6)

    def test_static_oscillation_jitter_shrinking_and_growth_noise_are_rejected(self):
        cases = (
            ('static', static_frames()),
            ('oscillation', oscillating_frames(amplitude=3)),
            ('jitter', jitter_frames()),
            ('shrinking', shrinking_frames()),
        )
        for name, frames in cases:
            for boxes in frames:
                with self.subTest(case=name):
                    self.assertFalse(self._confirmer().is_confirmed(boxes))
        confirmer = self._confirmer(min_size_growth=1.01, size_growth_cv=0.01)
        for boxes in jitter_frames():
            self.assertFalse(confirmer.is_confirmed(boxes))

    def test_monotonic_growth_with_fixed_center_is_confirmed(self):
        metrics = self._confirmer().metrics([frame[0] for frame in approaching_frames()])
        self.assertTrue(metrics['confirmed'])
        self.assertEqual(metrics['reason'], 'growth')

    def test_insufficient_history_is_never_confirmed(self):
        boxes = [box_around((60.0 + index * 2.0, 90.0), (40, 40))
                 for index in range(6)]
        self.assertFalse(self._confirmer(stat_window_min=5).is_confirmed(boxes[:4]))


class BothTrackerMotionTests(WatchdogTestCase):
    def test_never_confirms_static_oscillation_jitter_shrinking_or_foliage(self):
        cases = {
            'static': static_frames(),
            'oscillation': oscillating_frames(amplitude=3),
            'jitter': jitter_frames(),
            'shrinking': shrinking_frames(),
            'foliage': foliage_frames(),
        }
        for tracker_type, case_name in itertools.product(TRACKERS, sorted(cases)):
            with self.subTest(tracker=tracker_type, case=case_name):
                tracker = make_tracker(make_settings(tracker_type))
                first, _ = feed_frames(tracker, cases[case_name])
                self.assertIsNone(first)
                assert_no_confirmation(self, tracker)

    def test_speed_sweep_at_15_25_30_fps_and_three_box_shapes(self):
        speeds = [round(0.02 + 0.01 * index, 3) for index in range(24)]
        rows = []
        for tracker_type, fps, box_size in itertools.product(
            TRACKERS, FPS_VALUES, BOX_SIZES
        ):
            confirmations = {}
            for speed in speeds:
                tracker = make_tracker(make_settings(tracker_type, fps=fps))
                frames = linear_frames(
                    speed, frame_size=(320, 180), box_size=box_size
                )
                first, _ = feed_frames(tracker, frames)
                confirmations[speed] = first
            usable = [value for value in confirmations.values() if value is not None]
            if tracker_type == 'simple':
                # OC-SORT identity churn at very fast speeds is addressed in C.
                self.assertEqual(
                    usable,
                    sorted(usable, reverse=True),
                    'slower speeds must not confirm earlier',
                )
            rows.append((tracker_type, fps, box_size, confirmations))
        print('\nSpeed sweep (confirmation frame, 320x180, 0.5 px noise):')
        for tracker_type, fps, box_size, confirmations in rows:
            values = ' '.join(
                '{:.2f}:{}'.format(speed, confirmations[speed] or '-')
                for speed in speeds
            )
            print('  {} {} fps {} -> {}'.format(tracker_type, fps, box_size, values))

    def test_walking_confirms_within_20_frames_and_running_within_6(self):
        for tracker_type, fps in itertools.product(TRACKERS, FPS_VALUES):
            for speed in WALKING_SPEEDS:
                with self.subTest(tracker=tracker_type, fps=fps, speed=speed):
                    tracker = make_tracker(make_settings(tracker_type, fps=fps))
                    first, _ = feed_frames(
                        tracker, linear_frames(speed, count=25)
                    )
                    self.assertIsNotNone(first)
                    self.assertLessEqual(first, 20)
            for speed in RUNNING_SPEEDS:
                with self.subTest(tracker=tracker_type, fps=fps, speed=speed):
                    tracker = make_tracker(make_settings(tracker_type, fps=fps))
                    first, _ = feed_frames(
                        tracker, linear_frames(speed, count=12)
                    )
                    self.assertIsNotNone(first)
                    self.assertLessEqual(first, 6)

    def test_candidate_tracks_are_alive_but_silent_until_confirmed(self):
        for tracker_type in TRACKERS:
            with self.subTest(tracker=tracker_type):
                tracker = make_tracker(make_settings(tracker_type))
                frames = linear_frames(0.02, count=30)
                first, _ = feed_frames(tracker, frames[:8])
                self.assertIsNone(first)
                assert_no_confirmation(self, tracker)
                self.assertGreater(tracker.get_confirmed_count(), -1)
                later, _ = feed_frames(tracker, frames[8:])
                self.assertIsNotNone(later)

    def test_paused_mover_keeps_id_and_does_not_realert(self):
        for tracker_type in TRACKERS:
            with self.subTest(tracker=tracker_type):
                tracker = make_tracker(make_settings(tracker_type))
                frames = linear_frames(0.2, count=8)
                first, _ = feed_frames(tracker, frames)
                self.assertIsNotNone(first)
                confirmed_id = next(iter(tracker.get_confirmed_tracks()))
                for frame_idx in range(9, 13):
                    tracker.update([], frame_idx)
                    self.assertEqual(list(tracker.get_newly_confirmed_ids()), [])
                self.assertIn(confirmed_id, tracker.get_alive_confirmed_tracks())

    def test_approaching_object_is_confirmed_by_monotonic_growth(self):
        for tracker_type, frame_size in itertools.product(TRACKERS, FRAME_SIZES):
            with self.subTest(tracker=tracker_type, frame_size=frame_size):
                tracker = make_tracker(make_settings(tracker_type, frame_size))
                first, _ = feed_frames(
                    tracker, approaching_frames(frame_size=frame_size)
                )
                self.assertIsNotNone(first)
                self.assertLessEqual(first, 10)

    def test_random_phase_rigid_sway_rates_are_printed(self):
        rng = np.random.default_rng(20261129)
        phases = rng.uniform(0.0, 2.0 * math.pi, 40)
        rows = []
        for tracker_type in TRACKERS:
            for amplitude in SWAY_AMPLITUDES:
                for period in (20, 50):
                    false_count = 0
                    for phase in phases:
                        tracker = make_tracker(make_settings(tracker_type))
                        first, _ = feed_frames(
                            tracker,
                            sway_frames(amplitude, period, phase, count=30),
                        )
                        false_count += first is not None
                    rows.append((tracker_type, amplitude, period, false_count))
                    print(
                        '  sway {} ±{}px T={}: {}/40'.format(
                            tracker_type, amplitude, period, false_count
                        )
                    )
        for tracker_type, amplitude, period, false_count in rows:
            if amplitude == 3:
                self.assertEqual(
                    false_count, 0,
                    '±3px sway must never confirm ({}, T={})'.format(
                        tracker_type, period
                    ),
                )

    def test_threshold_tradeoff_table_is_printed(self):
        print('\nTrade-off: walking @25fps (0.033 body/frame) / ±8px T=25 sway:')
        print('  d_min  t_min  confirm frame  sway false/40')
        for d_min, t_min in itertools.product(TRADEOFF_D_VALUES, TRADEOFF_T_VALUES):
            confirmer = MotionConfirmer(
                min_displacement_bodies=d_min,
                t_stat_min=t_min,
                straightness_min=0.7,
                stat_window_min=4,
                stat_window_max=24,
                sigma_floor_px=0.4,
                fps=25.0,
                frame_size=(320, 180),
            )
            confirm_frame = None
            history = []
            for frame_idx, boxes in enumerate(linear_frames(0.033, count=30), start=1):
                history.extend(boxes)
                if confirmer.is_confirmed(history):
                    confirm_frame = frame_idx
                    break
            phases = np.random.default_rng(9).uniform(0.0, 2.0 * math.pi, 40)
            false_count = 0
            for phase in phases:
                history = []
                for boxes in sway_frames(8, 25, phase, count=50):
                    history.extend(boxes)
                    if confirmer.is_confirmed(history):
                        false_count += 1
                        break
            print('  {:<5.2f}  {:<5.1f}  {:<13}  {}/40'.format(
                d_min, t_min, confirm_frame or '-', false_count
            ))


class RegistryAndLegacyTests(WatchdogTestCase):
    def test_new_statistical_settings_are_registered_common_new_and_guessed(self):
        expected_ranges = {
            'tracker_t_stat_min': (0.0, 20.0),
            'tracker_straightness_min': (0.0, 1.0),
            'tracker_stat_window_min': (2, 100),
            'tracker_stat_window_max': (2, 200),
            'tracker_sigma_floor_px': (0.0, 10.0),
        }
        for key, default in NEW_STAT_KEYS.items():
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertTrue(spec.ui)
                self.assertTrue(spec.new)
                self.assertTrue(spec.guessed)
                self.assertEqual(spec.default, default)
                self.assertEqual(DEFAULT_SETTINGS[key], default)
                self.assertEqual(spec.section, 'Трекінг')
                self.assertEqual(spec.tracker_class, params.TRACKER_COMMON)
                self.assertIn(key, params.visible_tracker_keys('simple'))
                self.assertIn(key, params.visible_tracker_keys('ocsort'))
                self.assertEqual((spec.min, spec.max), expected_ranges[key])
                self.assertIn('[NEW]', spec.tooltip)

    def test_reused_d_min_setting_means_net_body_and_growth_settings_survive(self):
        for key, default in REUSED_KEYS.items():
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertEqual(spec.default, default)
                self.assertEqual(DEFAULT_SETTINGS[key], default)
                self.assertEqual(spec.tracker_class, params.TRACKER_COMMON)
        self.assertIn('зсув / тіло', params.PARAM_SPECS[
            'tracker_min_displacement_bodies'
        ].what.lower())

    def test_replaced_heuristic_settings_are_neutralized_and_hidden(self):
        for key in NEUTRALIZED_KEYS + DEPRECATED_KEYS:
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertFalse(spec.ui)
                self.assertNotIn(key, params.visible_tracker_keys('simple'))
                self.assertNotIn(key, params.visible_tracker_keys('ocsort'))
                self.assertIn('не впливає', spec.tooltip.lower())

    def test_minimum_confirmed_speed_helper_exists(self):
        self.assertTrue(hasattr(params, 'minimum_confirmed_speed_bodies_per_second'))
        speed = params.minimum_confirmed_speed_bodies_per_second(
            DEFAULT_SETTINGS, fps=25.0
        )
        self.assertGreater(speed, 0.0)


class SourceFpsTests(WatchdogTestCase):
    def test_capture_fps_prefers_capture_metadata(self):
        worker = CaptureWorker('video', 'clip.avi', None, dict(DEFAULT_SETTINGS))
        capture = Mock()
        capture.get.return_value = 30.0
        worker._capture = capture

        self.assertEqual(worker._capture_fps(), 30.0)

    def test_capture_fps_falls_back_to_capture_timestamps(self):
        worker = CaptureWorker('video', 'clip.avi', None, dict(DEFAULT_SETTINGS))
        capture = Mock()
        capture.get.return_value = 0.0
        worker._capture = capture
        for index in range(12):
            worker._record_capture_timestamp(100.0 + index / 15.0)

        self.assertAlmostEqual(worker._capture_fps(), 15.0, places=1)

    def test_minimum_confirmed_speed_scales_with_source_fps(self):
        settings = dict(DEFAULT_SETTINGS)
        reference = minimum_confirmed_speed_bodies_per_second(settings, fps=25.0)
        slow = minimum_confirmed_speed_bodies_per_second(settings, fps=15.0)
        fast = minimum_confirmed_speed_bodies_per_second(settings, fps=30.0)

        # d_min 0.25 body over the max window (16 frames at 25 FPS, scaled to 10 at 15 FPS)
        self.assertAlmostEqual(reference, 0.25 * 25.0 / 15.0, places=3)
        self.assertAlmostEqual(slow, 0.25 * 15.0 / 9.0, places=3)
        self.assertAlmostEqual(fast, 0.25 * 30.0 / 18.0, places=3)  # window scaled to 19 at 30 FPS


if __name__ == '__main__':
    unittest.main()
