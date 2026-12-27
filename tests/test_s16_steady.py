"""S16 N: with the stabiliser on a nudged camera is no alert, and headlights do not move the picture of a standing one. The benches use
it as the app does."""

import json
import unittest
from pathlib import Path

import cv2
import numpy as np

import params
from app import DEFAULT_SETTINGS
from stabilizer import FrameStabilizer
from tests import WatchdogTestCase

KEY = 'wind_stabilization'
FPS, WIDTH, HEIGHT = 16.0, 320, 240
ROOT = Path(__file__).resolve().parents[1]


def _yard():
    """A yard with things that have clear edges, larger than the picture: the camera can move over it."""
    rng = np.random.default_rng(11)
    big = cv2.resize(rng.uniform(70, 150, (30, 40, 3)).astype(np.float32), (WIDTH + 80, HEIGHT + 80), interpolation=cv2.INTER_CUBIC)
    for _ in range(40):
        x, y, w, h = (int(v) for v in (rng.integers(0, WIDTH + 50), rng.integers(0, HEIGHT + 50), rng.integers(8, 40), rng.integers(8, 50)))
        big[y:y + h, x:x + w] = rng.uniform(20, 230, 3)
    return big


YARD = _yard()


def run(shifts, thing=lambda index: None, algorithm='gsoc', seed=2, **settings):
    """New ids of the detector, the frames given as every bench gives them. ``shifts``: (dx, dy) of the camera per frame."""
    from tools import eval_events, track_bench
    values = params.sanitize_settings({**DEFAULT_SETTINGS, 'gsoc_warmup_frames': 30, 'warmup_frames': 30, **settings})
    values['_capture_fps'] = FPS
    processor = eval_events.create_processor(algorithm, 'simple', values)
    rng, alerts, boxes = np.random.default_rng(seed), [], []
    for index, (dx, dy) in enumerate(shifts):
        picture = YARD[40 + dy:40 + dy + HEIGHT, 40 + dx:40 + dx + WIDTH].copy()
        box = thing(index)
        if box is not None:
            x1, y1, x2, y2 = (int(v) for v in box)
            picture[max(0, y1):max(0, y2), max(0, x1):max(0, x2)] = (50, 60, 200)
        picture = np.clip(picture + rng.normal(0.0, 2.0, picture.shape), 0, 255).astype(np.uint8)
        result = track_bench._process(processor, picture, index, index / FPS)
        for shown, number in zip(result['confirmed_boxes'], result['confirmed_ids']):
            if number in result['new_tracks']:
                alerts.append(index)
                boxes.append(shown)
    return alerts, boxes


NUDGE = [(0, 0)] * 80 + [(2, 1), (4, 3)] + [(5, 3)] * 80


class SteadyTests(WatchdogTestCase):
    def test_a_nudged_camera_is_no_alert(self):
        self.assertGreater(len(run(NUDGE, **{KEY: False})[0]), 0)        # the scene does give false alerts
        self.assertEqual(run(NUDGE, **{KEY: True})[0], [])

    def test_a_person_is_still_found_and_the_box_lies_where_the_picture_shows_it(self):
        def person(index):
            return None if index < 110 else (-20 + 5 * (index - 110), 120, 5 * (index - 110), 180)
        alerts, boxes = run(NUDGE, person, **{KEY: True})
        self.assertEqual(len(alerts), 1)
        x1, y1, x2, y2 = person(alerts[0])
        for found, true in zip(boxes[0], (max(0, x1), y1, x2, y2)):
            self.assertLessEqual(abs(found - true), 6)

    def test_an_object_over_a_third_of_the_picture_is_no_movement_of_the_camera(self):
        for share in (0.35, 0.6):
            def wall(index, width=int(WIDTH * share)):
                return None if index < 80 else (WIDTH - min(width, 40 * (index - 79)), 0, WIDTH, HEIGHT)
            with self.subTest(share=share):
                alerts, _ = run([(0, 0)] * 130, wall, **{KEY: True})
                self.assertGreaterEqual(len(alerts), 1)
                self.assertLessEqual((alerts[0] - 80) / FPS, 0.6)


class LightsAtNightTests(WatchdogTestCase):
    """Headlights are the strongest thing in a dark picture: the camera stands, only they move."""

    def shifts(self, camera=lambda index: (0, 0), frames=140):
        steady, rng, out = FrameStabilizer({KEY: True}), np.random.default_rng(4), []
        dark = 18 + 0.10 * YARD.astype(np.float32)
        for index in range(frames):
            dx, dy = camera(index)
            picture = dark[40 + dy:40 + dy + HEIGHT, 40 + dx:40 + dx + WIDTH].copy()
            if index >= 20:                                                  # two cars, one after the other
                x = 40 + 4.0 * ((index - 20) % 60)
                for lamp in (0, 22):
                    cv2.circle(picture, (int(x) + lamp, 130), 9, (250, 250, 250), -1)
                cv2.ellipse(picture, (int(x) + 11, 175), (60, 18), 0, 0, 360, (120, 120, 120), -1)
            picture = np.clip(picture + rng.normal(0.0, 3.0, picture.shape), 0, 255).astype(np.uint8)
            out.append(steady.process(picture).shift)
        return np.array(out)

    def test_a_standing_camera_is_not_moved_by_headlights(self):
        self.assertEqual(np.abs(self.shifts()).max(), 0.0)

    def test_a_nudged_camera_stays_put_back_when_they_come(self):
        found = self.shifts(lambda index: (5, 3) if index >= 10 else (0, 0))
        right = np.abs(found[10:] - (-5, -3)).max(axis=1) <= 1.0
        self.assertGreaterEqual(right.mean(), 0.95)


class NeverJumpsTests(WatchdogTestCase):
    """What the model sees must not jump: every edge would be new to it."""

    def steady(self, count, thing=lambda index, picture: None, camera=(5, 3), zones=None):
        steady, rng, out = FrameStabilizer({KEY: True}), np.random.default_rng(6), []
        for index in range(count):
            dx, dy = camera if index >= 10 else (0, 0)
            picture = YARD[40 + dy:40 + dy + HEIGHT, 40 + dx:40 + dx + WIDTH].copy()
            thing(index, picture)
            picture = np.clip(picture + rng.normal(0.0, 2.0, picture.shape), 0, 255).astype(np.uint8)
            out.append(steady.process(picture, zones).shift)
        return np.array(out)

    def test_a_nudged_camera_stays_put_back_while_something_large_hides_the_scene(self):
        noise = np.random.default_rng(8).uniform(0, 255, (60, HEIGHT, WIDTH, 3)).astype(np.float32)

        def lorry(index, picture):
            if 20 <= index < 80:                                             # longer than the 30 frames for a new reference
                picture[:, :300] = noise[index - 20][:, :300]
        found = self.steady(110, lorry)
        self.assertLessEqual(np.abs(found[10:] - (-5, -3)).max(), 1.0)

    def test_water_in_an_ignore_zone_has_no_say(self):
        noise = np.random.default_rng(9).uniform(0, 255, (60, HEIGHT, WIDTH, 3)).astype(np.float32)

        def water(index, picture):
            picture[:] = 110 + 0.35 * (picture - 110)                        # a dull day: the water differs more than the rest
            picture[:, :220] = noise[index][:, :220]
        found = self.steady(60, water, zones=[(0.0, 0.0, 220.0 / WIDTH, 1.0)])
        self.assertLessEqual(np.abs(found[12:] - (-5, -3)).max(), 1.0)


class DefaultTests(WatchdogTestCase):
    def test_it_stays_off_by_default_and_in_the_presets(self):
        """One false alert more on the 26 clips (snowFall, in every one of ten runs): the condition of the task is not met."""
        self.assertIs(params.PARAM_SPECS[KEY].default, False)
        for name in ('subsense_day', 'subsense_night', 'gsoc_day', 'gsoc_night'):
            preset = json.loads((ROOT / 'presets' / (name + '.json')).read_text(encoding='utf-8'))
            self.assertIs(preset[KEY], False, name)

    def test_a_value_the_user_saved_stays(self):
        self.assertIs(params.sanitize_settings({KEY: True})[KEY], True)


if __name__ == '__main__':
    unittest.main()
