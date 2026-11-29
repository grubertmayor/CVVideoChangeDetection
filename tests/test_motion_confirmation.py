"""Parametrized motion-confirmation regression tests for both trackers."""

import itertools
import unittest

from tests import WatchdogTestCase

import numpy as np

from app import DEFAULT_SETTINGS
from frame_processor import OCSortTracker, SimpleTracker
from motion_confirmer import MotionConfirmer
import params


SHARED_MOTION_KEYS = (
    'tracker_motion_window',
    'tracker_min_displacement_bodies',
    'tracker_path_efficiency',
    'tracker_direction_consistency',
    'tracker_min_size_growth',
    'tracker_size_growth_cv',
    'tracker_stillness_bodies',
    'tracker_gating_factor',
)
DEPRECATED_KEYS = (
    'tracker_displacement_pct',
    'tracker_net_displacement_pct',
    'tracker_size_change_weight',
)
TRACKERS = ('simple', 'ocsort')
FRAME_SIZES = ((320, 180), (640, 360))
SPEEDS = (0.05, 0.1, 0.15, 0.2, 0.3, 0.5)


def make_settings(tracker_type='simple', frame_size=(320, 180), **overrides):
    values = dict(DEFAULT_SETTINGS)
    values.update(overrides)
    values['tracker_type'] = tracker_type
    values['_test_frame_size'] = frame_size
    return values


def make_tracker(settings):
    width, height = settings['_test_frame_size']
    tracker_type = settings['tracker_type']
    if tracker_type == 'simple':
        tracker = SimpleTracker()
        tracker.set_frame_size(width, height)
        tracker.update_settings(settings)
        return tracker
    tracker = OCSortTracker(settings)
    tracker.set_frame_size(width, height)
    return tracker


def feed(tracker, boxes):
    """Feed one box (or no box) per frame and return newly confirmed ids."""
    first_confirmation = None
    new_id_frames = []
    for frame_idx, box in enumerate(boxes, start=1):
        tracker.update([box] if box is not None else [], frame_idx)
        new_ids = list(tracker.get_newly_confirmed_ids())
        if new_ids:
            new_id_frames.append((frame_idx, new_ids))
            if first_confirmation is None:
                first_confirmation = frame_idx
    return first_confirmation, new_id_frames


def static_boxes(size=40, count=40, frame_size=(320, 180)):
    x = max(0, (frame_size[0] - size) // 2)
    y = max(0, (frame_size[1] - size) // 2)
    return [(x, y, x + size, y + size) for _ in range(count)]


def oscillating_boxes(size=40, count=40, amplitude=3, frame_size=(320, 180)):
    x = max(0, (frame_size[0] - size) // 2)
    y = max(0, (frame_size[1] - size) // 2)
    return [
        (x + (amplitude if index % 2 else 0), y,
         x + (amplitude if index % 2 else 0) + size, y + size)
        for index in range(count)
    ]


def jitter_boxes(count=40, frame_size=(320, 180), center=(140, 70), size=40):
    rng = np.random.default_rng(20261202)
    boxes = []
    for _ in range(count):
        dx = int(rng.integers(-6, 7))
        dy = int(rng.integers(-6, 7))
        dw = int(rng.integers(-6, 7))
        dh = int(rng.integers(-6, 7))
        x = center[0] + dx
        y = center[1] + dy
        w = max(8, size + dw)
        h = max(8, size + dh)
        boxes.append((x, y, x + w, y + h))
    return boxes


def shrinking_boxes(count=40, frame_size=(320, 180)):
    x = max(0, (frame_size[0] - 60) // 2)
    y = max(0, (frame_size[1] - 60) // 2)
    boxes = []
    for index in range(count):
        size = max(8, 60 - index)
        boxes.append((x, y, x + size, y + size))
    return boxes


def mover_boxes(speed, size=40, count=10, frame_size=(320, 180)):
    step = speed * size
    x0 = 40
    y = max(0, (frame_size[1] - size) // 2)
    return [
        (int(round(x0 + index * step)), y,
         int(round(x0 + index * step)) + size, y + size)
        for index in range(count)
    ]


def approaching_boxes(count=12, frame_size=(320, 180)):
    cx = frame_size[0] / 2.0
    cy = frame_size[1] / 2.0
    sizes = (40, 42, 44, 46, 48, 50, 52, 54, 56, 58, 60, 62)
    boxes = []
    for size in sizes[:count]:
        half = size / 2.0
        boxes.append((
            int(round(cx - half)), int(round(cy - half)),
            int(round(cx + half)), int(round(cy + half)),
        ))
    return boxes


class MotionConfirmerUnitTests(WatchdogTestCase):
    def _confirmer(self, **overrides):
        values = dict(
            min_hits=3,
            window=6,
            min_displacement_bodies=0.4,
            path_efficiency=0.6,
            direction_consistency=0.3,
            min_size_growth=1.5,
            size_growth_cv=0.8,
            stillness_bodies=0.2,
        )
        values.update(overrides)
        return MotionConfirmer(**values)

    def test_static_box_is_never_confirmed(self):
        confirmer = self._confirmer()
        self.assertFalse(confirmer.is_confirmed(static_boxes(count=6)))

    def test_oscillation_and_jitter_are_rejected_by_path_and_direction(self):
        confirmer = self._confirmer()
        self.assertFalse(confirmer.is_confirmed(oscillating_boxes(count=6)))
        self.assertFalse(confirmer.is_confirmed(jitter_boxes(count=6)))

    def test_shrinking_in_place_is_not_growth(self):
        confirmer = self._confirmer()
        self.assertFalse(confirmer.is_confirmed(shrinking_boxes(count=6)))

    def test_monotonic_growth_with_fixed_center_is_confirmed(self):
        confirmer = self._confirmer()
        self.assertTrue(confirmer.is_confirmed(approaching_boxes(count=6)))

    def test_size_noise_alone_does_not_confirm(self):
        confirmer = self._confirmer(min_size_growth=1.01, size_growth_cv=0.01)
        self.assertFalse(confirmer.is_confirmed(jitter_boxes(count=6)))

    def test_window_must_be_full_before_motion_is_accepted(self):
        confirmer = self._confirmer()
        fast = mover_boxes(0.5, count=6)
        self.assertFalse(confirmer.is_confirmed(fast[:5]))
        self.assertTrue(confirmer.is_confirmed(fast))


class BothTrackerMotionTests(WatchdogTestCase):
    def test_never_confirms_static_oscillation_jitter_or_shrinking(self):
        cases = {
            'static': static_boxes,
            'oscillation': oscillating_boxes,
            'jitter': jitter_boxes,
            'shrinking': shrinking_boxes,
        }
        for tracker_type, (case_name, generator) in itertools.product(
            TRACKERS, sorted(cases.items())
        ):
            with self.subTest(tracker=tracker_type, case=case_name):
                tracker = make_tracker(make_settings(tracker_type))
                first, events = feed(tracker, generator(frame_size=(320, 180)))
                self.assertIsNone(first, events)
                self.assertEqual(tracker.get_confirmed_tracks(), {})

    def test_movers_confirm_monotonically_at_both_processing_sizes(self):
        for tracker_type, frame_size in itertools.product(TRACKERS, FRAME_SIZES):
            with self.subTest(tracker=tracker_type, frame_size=frame_size):
                frames = {}
                for speed in SPEEDS:
                    tracker = make_tracker(make_settings(tracker_type, frame_size))
                    first, _ = feed(
                        tracker,
                        mover_boxes(speed, frame_size=frame_size, count=12),
                    )
                    frames[speed] = first
                    if speed >= 0.1:
                        self.assertIsNotNone(first, 'speed {} never confirmed'.format(speed))
                        self.assertLessEqual(first, 12)
                usable = [frames[speed] for speed in SPEEDS if frames[speed] is not None]
                self.assertEqual(usable, sorted(usable, reverse=True))

    def test_approaching_object_is_confirmed_by_monotonic_growth(self):
        for tracker_type, frame_size in itertools.product(TRACKERS, FRAME_SIZES):
            with self.subTest(tracker=tracker_type, frame_size=frame_size):
                tracker = make_tracker(make_settings(tracker_type, frame_size))
                first, _ = feed(
                    tracker, approaching_boxes(count=12, frame_size=frame_size)
                )
                self.assertIsNotNone(first)
                self.assertLessEqual(first, 10)

    def test_pause_mid_motion_keeps_id_and_confirmation(self):
        for tracker_type in TRACKERS:
            with self.subTest(tracker=tracker_type):
                tracker = make_tracker(make_settings(tracker_type))
                moving = mover_boxes(0.2, count=8)
                first, _ = feed(tracker, moving)
                self.assertIsNotNone(first)
                confirmed_id = next(iter(tracker.get_confirmed_tracks()))
                for frame_idx in range(9, 12):
                    tracker.update([], frame_idx)
                resumed = (
                    moving[-1][0] + 8, moving[-1][1],
                    moving[-1][2] + 8, moving[-1][3],
                )
                tracker.update([resumed], 12)
                self.assertIn(confirmed_id, tracker.get_confirmed_tracks())
                self.assertEqual(
                    list(tracker.get_newly_confirmed_ids()), []
                )

    def test_each_object_produces_one_confirmation(self):
        for tracker_type in TRACKERS:
            with self.subTest(tracker=tracker_type):
                tracker = make_tracker(make_settings(tracker_type))
                boxes = mover_boxes(0.3, count=8) + [
                    (box[0], box[1] + 60, box[2], box[3] + 60)
                    for box in mover_boxes(0.3, count=8)
                ]
                _, events = feed(tracker, boxes)
                confirmed_ids = [track_id for _, ids in events for track_id in ids]
                self.assertEqual(len(confirmed_ids), 2)
                self.assertEqual(len(set(confirmed_ids)), 2)


class RegistryAndLegacyTests(WatchdogTestCase):
    def test_shared_motion_settings_are_common_new_guessed_and_ranged(self):
        expected_ranges = {
            'tracker_motion_window': (1, 100),
            'tracker_min_displacement_bodies': (0.0, 5.0),
            'tracker_path_efficiency': (0.0, 1.0),
            'tracker_direction_consistency': (-1.0, 1.0),
            'tracker_min_size_growth': (1.0, 10.0),
            'tracker_size_growth_cv': (0.0, 5.0),
            'tracker_stillness_bodies': (0.0, 2.0),
            'tracker_gating_factor': (1.0, 10.0),
        }
        for key in SHARED_MOTION_KEYS:
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertEqual(spec.tracker_class, params.TRACKER_COMMON)
                self.assertTrue(spec.ui)
                self.assertTrue(spec.new)
                self.assertTrue(spec.guessed)
                self.assertIn(key, params.visible_tracker_keys('simple'))
                self.assertIn(key, params.visible_tracker_keys('ocsort'))
                self.assertEqual((spec.min, spec.max), expected_ranges[key])
                self.assertIn('[NEW]', spec.tooltip)

    def test_legacy_percent_of_diagonal_and_size_weight_are_hidden(self):
        for key in DEPRECATED_KEYS:
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertFalse(spec.ui)
                self.assertFalse(spec.new)
                self.assertNotIn(key, params.visible_tracker_keys('simple'))
                self.assertNotIn(key, params.visible_tracker_keys('ocsort'))

    def test_legacy_percent_of_diagonal_value_cannot_confirm_static_box(self):
        for tracker_type in TRACKERS:
            for legacy_value in (0.0, 100.0):
                with self.subTest(tracker=tracker_type, legacy_value=legacy_value):
                    tracker = make_tracker(make_settings(
                        tracker_type,
                        tracker_net_displacement_pct=legacy_value,
                        tracker_displacement_pct=legacy_value,
                    ))
                    first, _ = feed(tracker, static_boxes())
                    self.assertIsNone(first)

    def test_legacy_size_weight_cannot_confirm_random_size_noise(self):
        for tracker_type in TRACKERS:
            with self.subTest(tracker=tracker_type):
                tracker = make_tracker(make_settings(
                    tracker_type, tracker_size_change_weight=100.0,
                ))
                first, _ = feed(tracker, jitter_boxes())
                self.assertIsNone(first)


if __name__ == '__main__':
    unittest.main()
