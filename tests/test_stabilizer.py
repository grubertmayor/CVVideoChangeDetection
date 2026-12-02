"""Behaviour of the reference-frame stabilizer (stabilizer.py)."""

import time
import unittest

from tests import WatchdogTestCase

import cv2
import numpy as np

from stabilizer import FrameStabilizer, default_stabilizer_settings


WIDTH = 320
HEIGHT = 240
MARGIN = 64


def textured_scene(seed=20261202, width=WIDTH, height=HEIGHT, margin=MARGIN):
    """A large blurred-noise scene; crops of it simulate camera motion."""
    rng = np.random.default_rng(seed)
    noise = rng.integers(0, 256, size=(height + 2 * margin, width + 2 * margin))
    scene = cv2.GaussianBlur(noise.astype(np.uint8), (0, 0), 2.0)
    return cv2.normalize(scene, None, 0, 255, cv2.NORM_MINMAX)


def view(scene, dx, dy, width=WIDTH, height=HEIGHT, margin=MARGIN):
    """Frame whose content is displaced by (dx, dy) px relative to the reference."""
    matrix = np.float32([[1, 0, dx - margin], [0, 1, dy - margin]])
    gray = cv2.warpAffine(scene, matrix, (width, height), flags=cv2.INTER_LINEAR)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def jitter_shifts(count, amplitude=5.0, seed=7):
    rng = np.random.default_rng(seed)
    return rng.uniform(-amplitude, amplitude, size=(count, 2))


def measured_residual(reference_bgr, aligned_bgr, border=16):
    """Image-based misalignment between two frames, in px (central crop)."""
    ref = cv2.cvtColor(reference_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    cur = cv2.cvtColor(aligned_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    ref = ref[border:-border, border:-border]
    cur = cur[border:-border, border:-border]
    window = cv2.createHanningWindow(ref.shape[::-1], cv2.CV_32F)
    (dx, dy), _ = cv2.phaseCorrelate(ref, cur, window)
    return float(np.hypot(dx, dy))


def legacy_stabilize(previous_gray, frame):
    """Copy of the pre-P0.6 CaptureWorker._stabilize_frame (previous-frame alignment)."""
    gray = np.float32(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    if previous_gray is None:
        return gray, frame
    (dx, dy), response = cv2.phaseCorrelate(previous_gray, gray)
    if response > 0.1 and abs(dx) <= 10 and abs(dy) <= 10 and (abs(dx) >= 1 or abs(dy) >= 1):
        matrix = np.float32([[1, 0, -dx], [0, 1, -dy]])
        frame = cv2.warpAffine(frame, matrix, (frame.shape[1], frame.shape[0]),
                               borderMode=cv2.BORDER_REPLICATE)
    return gray, frame


def settings(**overrides):
    result = dict(default_stabilizer_settings(), wind_stabilization=True)
    result.update(overrides)
    return result


class JitterTests(WatchdogTestCase):
    def test_jitter_residual_against_reference_is_below_one_pixel(self):
        scene = textured_scene()
        reference = view(scene, 0, 0)
        stabilizer = FrameStabilizer(settings())
        stabilizer.process(reference.copy())
        previous, _ = legacy_stabilize(None, reference.copy())
        raw, legacy, new, estimate_errors = [], [], [], []
        for dx, dy in jitter_shifts(120):
            frame = view(scene, dx, dy)
            raw.append(measured_residual(reference, frame))
            previous, legacy_frame = legacy_stabilize(previous, frame.copy())
            legacy.append(measured_residual(reference, legacy_frame))
            result = stabilizer.process(frame.copy())
            new.append(measured_residual(reference, result.frame))
            estimate_errors.append(np.hypot(result.shift[0] - dx, result.shift[1] - dy))
        print(
            '\njitter +-5 px, 120 frames, mean residual vs reference: '
            'raw {:.2f} px | legacy {:.2f} px | stabilized {:.2f} px '
            '(shift estimate error {:.2f} px)'.format(
                np.mean(raw), np.mean(legacy), np.mean(new), np.mean(estimate_errors)
            )
        )
        self.assertLess(np.mean(new), 1.0)
        self.assertLess(np.mean(estimate_errors), 1.0)

    def test_moving_object_covering_ten_percent_does_not_bias_estimate(self):
        scene = textured_scene()
        stabilizer = FrameStabilizer(settings())
        stabilizer.process(view(scene, 0, 0))
        rng = np.random.default_rng(11)
        patch = rng.integers(0, 256, size=(76, 100, 3), dtype=np.uint8)  # 10% of 320x240
        errors = []
        for index, (dx, dy) in enumerate(jitter_shifts(100, seed=3)):
            frame = view(scene, dx, dy)
            x = 10 + index * 2
            frame[80:156, x:x + 100] = patch
            result = stabilizer.process(frame)
            errors.append(np.hypot(result.shift[0] - dx, result.shift[1] - dy))
        print('\nmoving 10% object: mean shift error {:.2f} px, max {:.2f} px'.format(
            np.mean(errors), np.max(errors)))
        self.assertLess(np.mean(errors), 1.0)


def waving_frames(count, zone_px=(0, 0, 160, 240), seed=5):
    """Jittered scene whose left half is a waving tree: its own large shake."""
    scene = textured_scene()
    tree = textured_scene(seed=99)
    tree = cv2.normalize(tree, None, 0, 255, cv2.NORM_MINMAX)
    x1, y1, x2, y2 = zone_px
    rng = np.random.default_rng(seed)
    for index, (dx, dy) in enumerate(jitter_shifts(count, seed=seed)):
        frame = view(scene, dx, dy)
        sway = 14.0 * np.sin(index * 0.9) + rng.uniform(-3, 3)
        waving = view(tree, sway, 0.4 * sway)
        frame[y1:y2, x1:x2] = waving[y1:y2, x1:x2]
        yield frame, (dx, dy)


class RoiExclusionTests(WatchdogTestCase):
    ZONE = (0.0, 0.0, 0.5, 1.0)

    def _mean_error(self, roi_zones):
        stabilizer = FrameStabilizer(settings())
        errors = []
        for index, (frame, (dx, dy)) in enumerate(waving_frames(80)):
            result = stabilizer.process(frame, roi_zones)
            if index == 0:
                dx0, dy0 = dx, dy  # the first frame becomes the reference
                continue
            errors.append(np.hypot(
                result.shift[0] - (dx - dx0), result.shift[1] - (dy - dy0)
            ))
        return float(np.mean(errors))

    def test_zone_over_waving_region_is_excluded_from_estimate(self):
        without_zone = self._mean_error(None)
        with_zone = self._mean_error([self.ZONE])
        print('\nwaving half-frame: shift error without zone {:.2f} px, with zone {:.2f} px'.format(
            without_zone, with_zone))
        self.assertLess(with_zone, 1.0)
        self.assertGreater(without_zone, with_zone)


class ReferenceTests(WatchdogTestCase):
    def test_permanent_large_shift_rereferences_after_n_frames(self):
        scene = textured_scene(margin=80)
        limit = 5
        stabilizer = FrameStabilizer(settings(stabilization_rereference_frames=limit))
        stabilizer.process(view(scene, 0, 0, margin=80))
        shifted = view(scene, 0.15 * WIDTH, 0, margin=80)  # camera re-aimed by 15% of width
        statuses = [stabilizer.process(shifted.copy()) for _ in range(limit)]
        self.assertEqual([r.rereferenced for r in statuses], [False] * (limit - 1) + [True])
        for result in statuses[:-1]:
            self.assertLessEqual(np.hypot(*result.shift), 0.10 * WIDTH + 1e-6)
        after = stabilizer.process(shifted.copy())
        self.assertFalse(after.rereferenced)
        self.assertLess(np.hypot(*after.shift), 0.5)

    def test_low_response_frame_neither_warps_nor_updates_reference(self):
        scene = textured_scene()
        stabilizer = FrameStabilizer(settings(stabilization_min_response=0.1))
        stabilizer.process(view(scene, 0, 0))
        before = stabilizer.reference
        unrelated = view(textured_scene(seed=4242), 0, 0)
        result = stabilizer.process(unrelated)
        self.assertEqual(result.shift, (0.0, 0.0))
        self.assertIs(result.frame, unrelated)
        np.testing.assert_array_equal(stabilizer.reference, before)

    def test_disabled_returns_the_same_frame_object(self):
        stabilizer = FrameStabilizer({'wind_stabilization': False})
        frame = view(textured_scene(), 3, 2)
        snapshot = frame.copy()
        result = stabilizer.process(frame)
        self.assertIs(result.frame, frame)
        np.testing.assert_array_equal(frame, snapshot)
        self.assertEqual(result.shift, (0.0, 0.0))
        self.assertIsNone(stabilizer.reference)


class CostTests(WatchdogTestCase):
    def test_print_cost_per_frame_at_320_and_640(self):
        for width, height in ((320, 240), (640, 480)):
            scene = textured_scene(width=width, height=height)
            frames = [
                view(scene, dx, dy, width=width, height=height)
                for dx, dy in jitter_shifts(60)
            ]
            stabilizer = FrameStabilizer(settings())
            stabilizer.process(view(scene, 0, 0, width=width, height=height))
            started = time.perf_counter()
            for frame in frames:
                stabilizer.process(frame)
            elapsed_ms = (time.perf_counter() - started) * 1000.0 / len(frames)
            print('\nstabilizer cost at {}x{}: {:.2f} ms/frame'.format(width, height, elapsed_ms))
            self.assertLess(elapsed_ms, 50.0)


if __name__ == '__main__':
    unittest.main()
