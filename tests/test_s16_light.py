"""S16 L: the light switched on or off changes the picture unevenly; that is no object."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from app import DEFAULT_SETTINGS
from exposure_guard import FLICKER_MAX_RESTARTS, WARMUP_REASON_EXPOSURE
from light_switched import LightSwitched
from params import PARAM_SPECS, model_restart_keys, sanitize_settings
from tests import WatchdogTestCase

FPS, WIDTH, HEIGHT = 16.0, 320, 240
KEY, WARMUP = 'light_switch_guard_enabled', 'light_switch_warmup_s'
ROOT = Path(__file__).resolve().parents[1]


def _room():
    """A room with things in it: a white wall at the top (overexposed), furniture, a carpet."""
    rng = np.random.default_rng(5)
    room = np.full((HEIGHT, WIDTH, 3), 247, np.float32)
    room[80:] = (92, 100, 108)
    room[160:] = cv2.resize(rng.uniform(40, 110, (20, 80, 3)).astype(np.float32), (WIDTH, 80), interpolation=cv2.INTER_NEAREST)
    for x in range(8, WIDTH - 24, 36):
        colour = rng.uniform(35, 120, 3)
        room[90:150, x:x + 20] = colour
        room[100:140, x + 5:x + 14] = colour * 0.55
        room[20:52, x:x + 14] = 205                                   # pictures on the wall
        room[27:44, x + 4:x + 10] = 120
    return room


ROOM = _room()


def _lamp():
    """What the lamp does: the lower part +30...90 % and warmer, the middle a little and another colour, the white wall nothing."""
    gain = np.ones((HEIGHT, WIDTH, 3), np.float32)
    gain[160:] = (1.3, 1.6, 1.9)
    gain[80:160] = (0.88, 1.0, 1.10)
    gain[:80] = (0.84, 1.0, 1.0)
    return cv2.GaussianBlur(gain, (0, 0), 6)


LAMP = _lamp()


def frames(light, person=lambda index: None, seed=1):
    """``light``: how much of the lamp shines, per frame; ``person``: left edge or None."""
    rng = np.random.default_rng(seed)
    out = []
    for index, share in enumerate(light):
        scene = ROOM.copy()
        x = person(index)
        if x is not None:
            x = int(x)
            scene[110:225, max(0, x):max(0, x + 34)] = (45, 45, 60)
            scene[100:122, max(0, x + 8):max(0, x + 26)] = (120, 140, 190)
        picture = scene * (1.0 + share * (LAMP - 1.0))
        out.append(np.clip(picture + rng.normal(0.0, 2.0, picture.shape), 0, 255).astype(np.uint8))
    return out


class Run:
    def __init__(self, algorithm='mog2', tracker='simple', **settings):
        from tools import eval_events
        self.settings = sanitize_settings({**DEFAULT_SETTINGS, 'tracker_type': tracker, 'warmup_frames': 30, **settings})
        self.settings['_capture_fps'] = FPS
        self.processor = eval_events.create_processor(algorithm, tracker, self.settings)
        self.processor.start_detection()
        self.index, self.alerts, self.results = 0, [], []

    def feed(self, pictures):
        for picture in pictures:
            result = self.processor.process_frame(picture.copy(), frame_idx=self.index, timestamp=self.index / FPS)
            self.alerts += [(self.index, number) for number in result['new_tracks']]
            self.results.append(result)
            self.index += 1
        return self


SWITCH = [0.0] * 64 + [0.5] + [1.0] * 63 + [0.4] + [0.0] * 47       # on over two frames, off again after 4 s


class RuleTests(WatchdogTestCase):
    def looks(self, pictures, rule=None):
        rule = rule or LightSwitched()
        return [index for index, picture in enumerate(pictures) if rule.look(picture, index / FPS)]

    def test_says_it_once_per_switch_at_once(self):
        seen = self.looks(frames(SWITCH))
        self.assertEqual(len(seen), 2, seen)
        self.assertLessEqual(seen[0] - 64, 2)
        self.assertLessEqual(seen[1] - 128, 2)

    def test_objects_also_large_ones_never_do(self):
        rng = np.random.default_rng(3)
        cloth = cv2.resize(rng.uniform(20, 200, (12, 16, 3)).astype(np.float32), (WIDTH, HEIGHT))
        for name, part in (('a third from the side', (slice(None), slice(0, 110))), ('a half', (slice(None), slice(0, 170))),
                           ('all of it: another place', (slice(None), slice(None)))):
            with self.subTest(name=name):
                pictures = frames([0.0] * 40)
                for picture in pictures[20:]:
                    picture[part] = np.clip(cloth[part], 0, 255).astype(np.uint8)
                self.assertEqual(self.looks(pictures), [])

    def test_a_slow_change_and_noise_say_nothing(self):
        self.assertEqual(self.looks(frames(np.linspace(0.0, 1.0, 320))), [])
        self.assertEqual(self.looks(frames([0.0] * 80)), [])

    def test_after_a_gap_the_old_picture_is_forgotten(self):
        rule = LightSwitched()
        for index, picture in enumerate(frames([0.0] * 20)):
            rule.look(picture, index / FPS)
        self.assertEqual([rule.look(picture, 10.0 + index / FPS) for index, picture in enumerate(frames([1.0] * 20))], [False] * 20)

    def test_an_ignored_zone_is_not_judged(self):
        rule, zone = LightSwitched(), np.zeros((120, 160), np.uint8)
        zone[40:] = 255                                       # only the white wall is left, there the lamp does nothing much
        dark = [np.where(np.arange(HEIGHT)[:, None, None] >= 80, picture, frames([0.0])[0]) for picture in frames(SWITCH)]
        self.assertEqual(len(self.looks(dark)), 2)
        self.assertEqual([i for i, p in enumerate(dark) if rule.look(p, i / FPS, zone)], [])


class ProcessorTests(WatchdogTestCase):
    ALL = (('subsense', 'simple'), ('gsoc', 'ocsort'), ('mog2', 'simple'))

    def test_the_light_is_no_alert_with_the_rule_and_one_without(self):
        pictures = frames(SWITCH)
        for algorithm, tracker in self.ALL:
            with self.subTest(algorithm=algorithm):
                on = Run(algorithm, tracker, **{KEY: True}).feed(pictures)
                self.assertEqual((on.alerts, on.processor.scene_resets), ([], 2))
                reasons = [r['warmup_reason'] for r in on.results[64:90]]
                self.assertIn(WARMUP_REASON_EXPOSURE, reasons)
                self.assertAlmostEqual(reasons.count(WARMUP_REASON_EXPOSURE), 0.9 * FPS, delta=2)
                off = Run(algorithm, tracker, **{KEY: False}).feed(pictures)
                self.assertEqual(off.processor.scene_resets, 0)       # neither the gain nor ExposureGuard sees it
                self.assertGreater(len(off.alerts), 0)                # as in S15: a box over the picture

    def test_switched_off_it_does_no_work(self):
        run = Run(**{KEY: False})
        with patch.object(LightSwitched, 'look', side_effect=AssertionError('works while off')):
            run.feed(frames([0.0] * 40))

    def test_who_comes_in_afterwards_is_found(self):
        def person(index):
            return None if index < 90 else WIDTH - 5.0 * (index - 90)

        for algorithm, tracker in self.ALL[:2]:
            with self.subTest(algorithm=algorithm):
                run = Run(algorithm, tracker, **{KEY: True}).feed(frames(SWITCH[:128], person))
                self.assertGreater(len(run.alerts), 0)
                self.assertTrue(90 < run.alerts[0][0] < 90 + 1.5 * FPS, run.alerts)

    def test_a_confirmed_object_keeps_its_number(self):
        def person(index):
            return None if index < 40 else WIDTH - 4.0 * (index - 40)

        run = Run('subsense', **{KEY: True}).feed(frames([0.0] * 60 + [1.0] * 50, person))
        self.assertEqual(run.processor.scene_resets, 1)
        self.assertEqual(len(run.alerts), 1, run.alerts)              # no second alert for the same person
        number = run.alerts[0][1]
        self.assertTrue(any(number in r['confirmed_ids'] for r in run.results[80:]))

    def test_the_flicker_limit_counts_both_rules_together(self):
        run = Run('mog2', **{KEY: True, 'brightness_compensation_enabled': False})
        run.feed(frames([0.0] * 60))
        limit = run.processor.exposure_guard.limit
        for _ in range(FLICKER_MAX_RESTARTS - 1):
            self.assertTrue(limit.restart())                          # what ExposureGuard has done in the last minute
        run.feed(frames([1.0] * 40))
        self.assertEqual(run.processor.scene_resets, 1)               # the third one still happens, the pause starts
        self.assertTrue(run.results[-1]['exposure_guard_suspended'])
        run.feed(frames([0.0] * 40))
        self.assertEqual(run.processor.scene_resets, 1)

    def test_each_rule_works_alone(self):
        run = Run('mog2', **{KEY: True, 'exposure_guard_enabled': False}).feed(frames(SWITCH))
        self.assertEqual((run.alerts, run.processor.scene_resets), ([], 2))
        self.assertFalse(run.results[-1]['exposure_guard_suspended'])
        run = Run('mog2', **{KEY: False, 'exposure_guard_enabled': True, 'brightness_compensation_enabled': False})
        run.feed([np.clip(p * g, 0, 255).astype(np.uint8) for p, g in zip(frames([0.0] * 80), [1.0] * 50 + [0.5] * 30)])
        self.assertEqual(run.processor.scene_resets, 1)

    def test_changing_the_switch_keeps_the_model(self):
        run = Run('subsense', **{KEY: True}).feed(frames([0.0] * 40))
        with patch.object(run.processor, '_reset_model', side_effect=AssertionError('built anew')):
            run.processor.update_settings(dict(run.settings, **{KEY: False, WARMUP: 1.5}))
        for algorithm in ('subsense', 'gsoc', 'mog2'):
            self.assertFalse({KEY, WARMUP} & set(model_restart_keys(algorithm)))


class SettingTests(unittest.TestCase):
    def test_on_by_day_off_at_night(self):
        self.assertTrue(DEFAULT_SETTINGS[KEY])
        for algorithm in ('subsense', 'gsoc'):
            for when, on in (('day', True), ('night', False)):
                values = json.loads((ROOT / 'presets' / '{}_{}.json'.format(algorithm, when)).read_text(encoding='utf-8'))
                self.assertIs(values[KEY], on, (algorithm, when))

    def test_an_old_profile_without_the_key_loads(self):
        old = {key: value for key, value in DEFAULT_SETTINGS.items() if key not in (KEY, WARMUP)}
        self.assertTrue(sanitize_settings(old).get(KEY, DEFAULT_SETTINGS[KEY]))
        from frame_processor import MOG2FrameProcessor
        processor = MOG2FrameProcessor(dict(old, _capture_fps=FPS))       # a program that never heard of the key
        processor.start_detection()
        for index, picture in enumerate(frames([0.0] * 60 + [1.0] * 10)):
            processor.process_frame(picture, timestamp=index / FPS)
        self.assertEqual(processor.scene_resets, 1)

    def test_the_tooltip_says_when_to_use_it(self):
        spec = PARAM_SPECS[KEY]
        self.assertEqual((spec.label, spec.group, spec.new), ('Захист від вмикання світла', 'Basic', True))
        self.assertIn('Удень і в кімнаті — увімкнути: увімкнене світло не дає тривоги. Вночі надворі — вимкнути: інакше фари '
                      'машини чи ліхтарик можуть на секунду засліпити детектор', spec.tooltip)
        self.assertEqual((PARAM_SPECS[WARMUP].default, PARAM_SPECS[WARMUP].unit), (0.9, 'с'))


if __name__ == '__main__':
    unittest.main()
