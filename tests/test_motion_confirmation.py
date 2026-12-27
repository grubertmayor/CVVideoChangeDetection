"""S13 T1, T2: what counts as motion, in seconds, for both trackers."""

import math
import unittest
from unittest.mock import Mock, patch

import numpy as np

from tests import WatchdogTestCase

import params
from app import CaptureWorker, DEFAULT_SETTINGS
from frame_processor import OCSortTracker, SimpleTracker
from motion_confirmer import DEFAULTS, MotionConfirmer, minimum_confirmed_speed_bodies_per_second

TRACKERS = ('simple', 'ocsort')
SIZE = (320, 180)
LEGACY = ('tracker_min_displacement_bodies', 'tracker_t_stat_min', 'tracker_straightness_min', 'tracker_stat_window_min',
          'tracker_stat_window_max', 'tracker_min_size_growth', 'tracker_size_growth_cv', 'tracker_stillness_bodies',
          'tracker_identity_reuse_frames', 'ocsort_det_thresh', 'ocsort_use_byte', 'tracker_motion_window',
          'tracker_path_efficiency', 'tracker_direction_consistency', 'tracker_gating_factor', 'tracker_displacement_pct',
          'tracker_net_displacement_pct', 'tracker_size_change_weight')


def box(cx, cy, w=16, h=40):
    return cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0


def make_tracker(kind, fps, **settings):
    settings = dict(DEFAULT_SETTINGS, tracker_type=kind, **settings)
    tracker = SimpleTracker() if kind == 'simple' else OCSortTracker(settings)
    tracker.update_settings(settings)
    tracker.set_frame_size(*SIZE)
    tracker.set_capture_fps(fps)
    return tracker


def first_proof(kind, path, seconds, fps=16.0, noise=0.4, seed=1, keep=lambda index: True, **settings):
    """Seconds until a track that follows ``path(t)`` is confirmed; None when it never is."""
    rng, tracker = np.random.default_rng(seed), make_tracker(kind, fps, **settings)
    for index in range(int(seconds * fps) + 1):
        if not keep(index):
            continue
        now = index / fps
        boxes = [tuple(v + rng.normal(0, noise) for v in b) for b in path(now)]
        if tracker.update(boxes, index, now):
            return now
    return None


def across(bodies_per_s):
    return lambda t: [box(40 + 40 * bodies_per_s * t, 90)]


def scaled(rate):
    """The size changes by ``rate`` (natural logarithm) per second, the feet stay."""
    return lambda t: [box(160, 130 - 20 * math.exp(rate * t), 16 * math.exp(rate * t), 40 * math.exp(rate * t))]


class WhatMovesTests(WatchdogTestCase):
    def assertProven(self, path, within, seconds=6.0, **more):
        for kind in TRACKERS:
            for seed in (1, 2, 3):
                with self.subTest(tracker=kind, seed=seed, **{k: v for k, v in more.items() if k != 'keep'}):
                    proof = first_proof(kind, path, seconds, seed=seed, **more)
                    self.assertIsNotNone(proof)
                    self.assertLessEqual(proof, within)

    def test_the_faster_the_sooner_down_to_a_slow_walk(self):
        for speed, within in ((5.0, 0.35), (2.4, 0.4), (0.8, 0.8), (0.3, 2.0)):
            self.assertProven(across(speed), within)

    def test_the_frame_rate_does_not_matter(self):
        for fps in (8.0, 15.0, 25.0, 30.0):
            self.assertProven(across(0.8), 1.0, fps=fps)

    def test_towards_the_camera_and_away(self):
        for rate in (0.25, -0.25):
            self.assertProven(scaled(rate), 2.3)

    def test_lost_frames_delay_the_proof_at_most_by_their_own_time(self):
        whole = max(first_proof(kind, across(0.8), 6.0) for kind in TRACKERS)
        self.assertProven(across(0.8), whole + 0.4, keep=lambda i: i % 8 not in (3, 4, 6))
        self.assertProven(across(0.8), whole + 1.1, keep=lambda i: not 5 <= i < 21)      # one second without frames


class HiddenPartTests(WatchdogTestCase):
    """S15 D5: somebody who is seen for a second between two walls, first the upper half, then also the legs."""

    # the blobs of GSOC in CDnet shadow_cubicle, frames 1634-1650, 15 fps: nobody was told about this person
    SEEN = ((162, 71, 173, 92), (162, 63, 175, 92), (162, 63, 176, 93), (163, 63, 178, 93), (165, 63, 180, 115),
            (166, 63, 181, 115), (163, 63, 183, 115), (170, 63, 184, 115), (172, 67, 186, 115), (173, 67, 187, 115),
            (173, 67, 189, 116), (173, 67, 190, 115), (173, 68, 191, 115), (174, 70, 192, 115), (175, 71, 193, 115),
            (183, 72, 193, 85), (185, 72, 193, 85))

    def test_who_comes_out_from_behind_something_is_proven_by_the_steady_edge(self):
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                self.assertIsNotNone(first_proof(kind, lambda t: [self.SEEN[round(t * 15)]], 16 / 15, fps=15.0, noise=0.0))

    def test_the_edge_of_a_patch_that_grows_or_dissolves_proves_nothing(self):
        """Uncovered background, a light patch: the edge walks steadily, but nothing goes sideways."""
        confirmer, times = MotionConfirmer(frame_size=SIZE), [index / 16.0 for index in range(33)]
        for name, box in (('dissolves', lambda gone: (100, 60, 120, 110 - gone)),
                          ('sinks', lambda gone: (100, 60 + gone, 120, 110)),
                          ('grows', lambda gone: (100, 60, 120, 72 + gone))):
            for seed in range(8):
                rng = np.random.default_rng(seed)
                boxes = [tuple(np.array(box(10 * t)) + rng.normal(0, 0.4, 4)) for t in times]
                with self.subTest(patch=name, seed=seed):
                    proofs = [[confirmer.metrics(boxes[:n], times[:n])['confirmed'] for n in range(4, 34)]]
                    with patch('motion_confirmer.GREW', math.inf):                       # only the centre and the size
                        proofs.append([confirmer.metrics(boxes[:n], times[:n])['confirmed'] for n in range(4, 34)])
                    self.assertEqual(*proofs)

    def test_a_person_who_stands_while_the_legs_come_and_go_does_not_move(self):
        shown = np.random.default_rng(4).random(200) > 0.5
        for kind in TRACKERS:
            for seed in (1, 2, 3):
                with self.subTest(tracker=kind, seed=seed):
                    self.assertIsNone(first_proof(
                        kind, lambda t: [(92, 60, 108, 104 if shown[int(t / 0.3)] else 82)], 6.0, seed=seed))


class WhatOnlySwaysTests(WatchdogTestCase):
    def assertNeverProven(self, path, **more):
        for kind in TRACKERS:
            for seed in (1, 2, 3):
                with self.subTest(tracker=kind, seed=seed):
                    self.assertIsNone(first_proof(kind, path, 12.0, seed=seed, **more))

    def test_standing_jumping_and_trembling(self):
        self.assertNeverProven(lambda t: [box(160, 90)], noise=1.0)
        self.assertNeverProven(lambda t: [box(160 + 3 * (int(t * 16) % 2), 90, 40)])
        self.assertNeverProven(lambda t: [box(160, 90, 40)], noise=3.0)

    def test_a_branch_that_goes_back_and_forth(self):
        # A wider or slower swing goes a third of a body straight on for a second: that is what a slow walk looks like,
        # and a missed walker is worse. It alerts once and keeps its id.
        for amplitude, period in ((4.0, 0.7), (4.0, 1.5), (4.0, 3.0), (6.0, 0.7)):
            with self.subTest(amplitude=amplitude, period=period):
                self.assertNeverProven(lambda t: [box(160 + amplitude * math.sin(2 * math.pi * t / period), 90, 40)])

    def test_independent_leaves_seldom_line_up(self):
        def leaves(seed):
            rng = np.random.default_rng(seed)
            return lambda t: [box(160 + rng.normal(0, 14), 90 + rng.normal(0, 10), 14, 14) for _ in range(3)]
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                proofs = [first_proof(kind, leaves(seed), 3.0, seed=seed) for seed in range(12)]
                self.assertLessEqual(sum(p is not None for p in proofs), 1)

    def test_one_side_that_grows_is_not_an_approach(self):
        self.assertNeverProven(lambda t: [(150, 70, 166 + 2.0 * min(t, 4.0), 110)], noise=0.2)


class DecisionTests(WatchdogTestCase):
    @staticmethod
    def walk(count=33, speed=20.0, fps=16.0):
        return [box(40 + speed * i / fps, 90) for i in range(count)], [i / fps for i in range(count)]

    def test_the_numbers_of_a_straight_walk(self):
        boxes, times = self.walk()                                      # 20 px/s, body 40 px
        found = MotionConfirmer(frame_size=SIZE).metrics(boxes, times)
        self.assertTrue(found['confirmed'])
        self.assertEqual(found['reason'], 'motion')
        self.assertAlmostEqual(found['speed'], 20.0, places=6)
        self.assertAlmostEqual(found['body'], 40.0, places=6)
        self.assertAlmostEqual(found['straightness'], 1.0, places=6)
        self.assertAlmostEqual(found['max_step'], 20.0 / 40.0 / 25.0, places=6)

    def test_every_window_can_be_switched_off_by_its_shift(self):
        boxes, times = self.walk()
        never = {key: 1e6 for key in DEFAULTS if key.startswith('tracker_shift_') or key.startswith('tracker_growth_w')}
        self.assertFalse(MotionConfirmer(frame_size=SIZE, thresholds=never).is_confirmed(boxes, times))
        for key in [k for k in never if k.startswith('tracker_shift_')]:
            with self.subTest(key=key):
                one = dict(never, **{key: 0.1, key.replace('shift', 't'): 1.0})
                self.assertTrue(MotionConfirmer(frame_size=SIZE, thresholds=one).is_confirmed(boxes, times))

    def test_a_box_that_hops_to_another_blob_is_no_motion(self):
        boxes, times = self.walk()
        moved = [tuple(v + (60 if i >= 30 and side in (0, 2) else 0) for side, v in enumerate(b)) for i, b in enumerate(boxes)]
        self.assertFalse(MotionConfirmer(frame_size=SIZE).is_confirmed(moved, times))

    def test_the_same_motion_seen_twice_as_often_is_not_twice_as_certain(self):
        rng = np.random.default_rng(5)
        def strength(fps):
            boxes, times = self.walk(int(2 * fps) + 1, fps=fps)
            noisy = [tuple(v + rng.normal(0, 1.0) for v in b) for b in boxes]
            return MotionConfirmer(frame_size=SIZE).metrics(noisy, times)['t_stat']
        self.assertAlmostEqual(np.median([strength(60.0) for _ in range(9)]) / np.median([strength(16.0) for _ in range(9)]),
                               1.0, delta=0.35)

    def test_the_noise_floor_grows_with_the_picture(self):
        self.assertAlmostEqual(MotionConfirmer(frame_size=(640, 360)).effective_sigma_floor, 0.8)
        self.assertAlmostEqual(MotionConfirmer(frame_size=(160, 90)).effective_sigma_floor, 0.2)

    def test_too_few_observations(self):
        boxes, times = self.walk(3, speed=200.0)
        self.assertEqual(MotionConfirmer(frame_size=SIZE).metrics(boxes, times)['reason'], 'insufficient_history')


class SettingsTests(WatchdogTestCase):
    def test_every_threshold_is_a_new_advanced_setting_of_both_trackers(self):
        for key, default in DEFAULTS.items():
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertEqual((spec.default, DEFAULT_SETTINGS[key]), (default, default))
                self.assertEqual((spec.section, spec.group, spec.tracker_class), ('Трекінг', 'Advanced', params.TRACKER_COMMON))
                self.assertTrue(spec.ui and spec.new and spec.guessed)
                self.assertIn('[NEW]', spec.tooltip)
                for kind in TRACKERS:
                    self.assertIn(key, params.visible_tracker_keys(kind))

    def test_both_trackers_use_them(self):
        changed = {key: value * 1.5 for key, value in DEFAULTS.items()}
        settings = dict(DEFAULT_SETTINGS, **changed)
        simple = SimpleTracker()
        simple.update_settings(settings)
        ocsort = OCSortTracker(dict(settings, tracker_type='ocsort'))
        for tracker in (simple, ocsort):
            self.assertEqual(tracker.motion_confirmer.thresholds, changed)

    def test_the_replaced_keys_still_load_are_hidden_and_change_nothing(self):
        for key in LEGACY:
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertIn(key, DEFAULT_SETTINGS)
                self.assertFalse(spec.ui)
                self.assertIn('застаріл', spec.tooltip.lower() + spec.note.lower())
        old = dict(DEFAULT_SETTINGS, **{key: params.PARAM_SPECS[key].max for key in LEGACY
                                        if params.PARAM_SPECS[key].type in ('int', 'float')})
        tracker = SimpleTracker()
        tracker.update_settings(old)
        self.assertEqual(tracker.motion_confirmer.thresholds, {key: DEFAULT_SETTINGS[key] for key in DEFAULTS})

    def test_the_slowest_motion_shown_to_the_user(self):
        settings = dict(DEFAULT_SETTINGS, tracker_shift_w200=0.4, tracker_shift_w100=0.4)
        self.assertAlmostEqual(minimum_confirmed_speed_bodies_per_second(settings), 0.2)


class SourceFpsTests(WatchdogTestCase):
    def test_capture_fps_prefers_capture_metadata(self):
        worker = CaptureWorker('video', 'clip.avi', None, dict(DEFAULT_SETTINGS))
        worker._capture = Mock()
        worker._capture.get.return_value = 30.0
        self.assertEqual(worker._capture_fps(), 30.0)

    def test_capture_fps_falls_back_to_capture_timestamps(self):
        worker = CaptureWorker('video', 'clip.avi', None, dict(DEFAULT_SETTINGS))
        worker._capture = Mock()
        worker._capture.get.return_value = 0.0
        for index in range(12):
            worker._record_capture_timestamp(100.0 + index / 15.0)
        self.assertAlmostEqual(worker._capture_fps(), 15.0, places=1)


if __name__ == '__main__':
    unittest.main()
