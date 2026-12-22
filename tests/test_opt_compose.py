"""tools.opt.compose: labels must match the rendered pixels."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.opt.compose import (
    NightNoise, bird, bird_rgba, event_label, ground_object, ir_params, ir_transform,
    px_per_frame, render,
)

H, W, FPS = 180, 320, 15.0


class FakeSprite:
    kind = 'person'
    faces_right = True
    meta = {'height': 40.0, 'width': 14.0}

    def __init__(self):
        frame = np.zeros((44, 18, 4), np.uint8)
        frame[2:42, 2:16] = (0, 0, 0, 255)
        self.frames = [frame] * 4


def flat(count, level=200):
    return [np.full((H, W, 3), level, np.uint8) for _ in range(count)]


def pixel_boxes(frames, background):
    boxes = {}
    for index, (frame, base) in enumerate(zip(frames, background), start=1):
        diff = np.any(np.abs(frame.astype(int) - base.astype(int)) > 100, axis=2)   # alpha > 1/2
        if diff.sum() >= 4:
            ys, xs = np.nonzero(diff)
            boxes[index] = [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]
    return boxes


class LabelTests(WatchdogTestCase):
    def check_matches_pixels(self, track, frames_count=200, blur=False):
        background = flat(frames_count)
        frames, boxes = render(background, [track], blur=blur)
        seen = pixel_boxes(frames, background)
        self.assertTrue(seen)
        # Pixels at alpha ~1/2 may round either way: 1 frame / 2 px tolerance.
        self.assertLessEqual(len(set(seen) ^ set(boxes[0])), 2)
        for frame in set(seen) & set(boxes[0]):
            for got, want in zip(seen[frame], boxes[0][frame]):
                self.assertLessEqual(abs(got - want), 2, frame)
        event = event_label(track, boxes[0])
        self.assertLessEqual(abs(event['first_object_frame'] - min(seen)), 1)
        self.assertLessEqual(abs(event['last_frame'] - max(seen)), 1)
        return event

    def test_person_entering_from_an_edge(self):
        rng = np.random.default_rng(1)
        track = ground_object('person', FakeSprite(), W, H, FPS, rng, start=20,
                              scenario='single', size_px=40, speed_mps=1.5)
        event = self.check_matches_pixels(track)
        self.assertEqual(event['class'], 'person')
        self.assertEqual(event['tier'], 'required')
        self.assertGreaterEqual(event['first_object_frame'], 21)
        self.assertEqual(event['motion_start_frame'], event['first_object_frame'])

    def test_blurred_fast_car_and_pause(self):
        rng = np.random.default_rng(2)
        sprite = FakeSprite()
        sprite.kind = 'car'
        car = ground_object('car', sprite, W, H, FPS, rng, start=5, scenario='single',
                            size_px=60, speed_mps=15.0)
        self.check_matches_pixels(car, blur=True)
        walker = ground_object('person', FakeSprite(), W, H, FPS, np.random.default_rng(7), start=5, scenario='pause',
                               size_px=40, speed_mps=1.0, pause_frames=30)
        straight = ground_object('person', FakeSprite(), W, H, FPS, np.random.default_rng(7),
                                 start=5, scenario='single', size_px=40, speed_mps=1.0)
        self.assertEqual(len(walker.positions) - len(straight.positions), 30)
        self.check_matches_pixels(walker, frames_count=400)

    def test_birds_passing_and_approaching(self):
        rng = np.random.default_rng(3)
        passing = bird('bird_passing', W, H, FPS, rng, start=3, scenario='single', brightness=0)
        event = self.check_matches_pixels(passing, blur=True)
        self.assertEqual(event['tier'], 'desired')
        approaching = bird('bird_approaching', W, H, FPS, rng, start=3, scenario='single', brightness=0)
        self.assertLessEqual(approaching.sizes[0], 6.0)
        self.assertGreaterEqual(approaching.sizes[-1], 50.0)
        self.assertLessEqual(len(approaching.positions), int(1.3 * FPS) + 1)
        (x0, y0), (x1, y1) = approaching.positions[0], approaching.positions[-1]
        self.assertLess(abs(x1 - x0) + abs(y1 - y0), 0.1 * W)   # centre nearly fixed
        event = self.check_matches_pixels(approaching)
        self.assertEqual(event['tier'], 'desired_high')

    def test_wings_flap(self):
        up, down = bird_rgba(30, 0.25, 40), bird_rgba(30, 0.75, 40)
        self.assertFalse(np.array_equal(up[..., 3], down[..., 3]))
        self.assertTrue(np.array_equal(bird_rgba(30, 0.25, 40), bird_rgba(30, 1.25, 40)))


class BlurTests(WatchdogTestCase):
    def test_odd_blur_length_is_centred_and_not_longer(self):
        from tools.opt.compose import motion_blur
        rgba = np.zeros((9, 21, 4), np.uint8)
        rgba[4, 10] = (255, 255, 255, 255)
        out = motion_blur(rgba, 15.0, 0.0, share=0.2)     # length 3
        row = out[..., 3].max(axis=0)
        taps = np.nonzero(row)[0]
        self.assertEqual(len(taps), 3)
        self.assertEqual(int(taps.mean()), out.shape[1] // 2)


class ConversionTests(WatchdogTestCase):
    def test_speed_uses_the_objects_own_px_per_metre(self):
        # 34 px tall person = 20 px/m; 1.5 m/s = 30 px/s = 2 px/frame at 15 FPS
        self.assertAlmostEqual(px_per_frame(1.5, 34, 1.7, 15.0), 2.0)


class NightTests(WatchdogTestCase):
    def test_ir_is_gray_noisy_and_brighter_in_the_centre(self):
        rng = np.random.default_rng(4)
        frame = np.full((H, W, 3), (40, 160, 90), np.uint8)
        out = ir_transform(frame, rng, ir_params(frame.shape, rng))
        self.assertTrue(np.array_equal(out[..., 0], out[..., 1]))
        self.assertGreater(out[60:120, 120:200].mean(), out[:20, :20].mean() + 10)
        self.assertGreater(out[60:120, 120:200].std(), 2.0)

    def test_night_noise_changes_pixels(self):
        for kind in NightNoise.KINDS:
            rng = np.random.default_rng(5)
            noise = NightNoise(kind, (H, W), FPS, rng)
            frames = [noise.draw(np.full((H, W, 3), 30, np.uint8)) for _ in range(200)]
            self.assertTrue(any(frame.max() > 60 for frame in frames), kind)


if __name__ == '__main__':
    unittest.main()
