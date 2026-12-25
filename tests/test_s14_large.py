"""S14 H: a large new object alerts at once, without a long straight way."""

import unittest

import numpy as np

from tests import WatchdogTestCase

import app
import params
from corruption import CorruptionFilter
from frame_processor import GSOCFrameProcessor, MOG2FrameProcessor, OCSortTracker, SimpleTracker, SubsenseFrameProcessor
from tools import missed, obvious_scenes, track_bench

SIZE = (320, 240)
STANDING = (100, 0, 170, 90)              # 8 % of the picture, does not move at all
SMALL = (100, 0, 140, 60)                 # 3 %
JUST_BELOW, JUST_ABOVE = (100, 0, 165, 45), (100, 0, 166, 48)


def trackers(**settings):
    for kind in (SimpleTracker, OCSortTracker):
        chosen = dict(app.DEFAULT_SETTINGS, **settings)
        tracker = kind() if kind is SimpleTracker else kind(chosen)
        tracker.update_settings(chosen)
        tracker.set_frame_size(*SIZE)
        yield kind.__name__, tracker


def first_alert(tracker, boxes, fps, begin=10.0):
    """Seconds from the first box to the confirmation, or None; and the reason."""
    tracker.set_capture_fps(fps)
    for index, box in enumerate(boxes):
        tracker.update([box] if box is not None else [], index, begin + index / fps)
        if tracker.get_confirmed_tracks():
            return index / fps, next(s['metrics']['reason'] for s in tracker.get_track_states() if s['confirmed'])
    return None, None


class RuleTests(WatchdogTestCase):
    def test_a_large_object_that_stands_still_alerts_after_three_sights(self):
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                delay, reason = first_alert(tracker, [STANDING] * 10, 16)
                self.assertAlmostEqual(delay, 2 / 16)
                self.assertEqual(reason, 'large')

    def test_a_small_one_still_has_to_move(self):
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(tracker, [SMALL] * 40, 16), (None, None))

    def test_the_size_must_last_in_real_time_not_in_frames(self):
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                delay, _ = first_alert(tracker, [STANDING] * 20, 30)
                self.assertGreaterEqual(delay, 0.12)
                self.assertLess(delay, 0.2)
        for name, tracker in trackers():
            with self.subTest(tracker=name, damage='0.1 s'):
                self.assertEqual(first_alert(tracker, [STANDING] * 3 + [None] * 20, 30), (None, None))

    def test_a_track_that_has_been_there_for_long_is_not_new(self):
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(tracker, [JUST_BELOW] * 30 + [JUST_ABOVE] * 30, 16), (None, None))

    def test_zero_switches_it_off(self):
        for name, tracker in trackers(large_object_min_pct=0.0):
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(tracker, [STANDING] * 20, 16), (None, None))

    def test_the_setting(self):
        spec = params.PARAM_SPECS['large_object_min_pct']
        self.assertEqual((spec.default, spec.unit, spec.new, spec.ui), (4.0, '% кадру', True, True))
        self.assertIn('0 вимикає', spec.tooltip)
        self.assertEqual(app.DEFAULT_SETTINGS['large_object_min_pct'], 4.0)


def picture(seed=5):
    rng = np.random.default_rng(seed)
    return rng.integers(60, 150, (24, 32, 3), np.uint8).repeat(10, 0).repeat(10, 1)


class QuietTimesTests(WatchdogTestCase):
    """The rule waits while the whole picture may differ from the model."""

    def run_frames(self, frames, **settings):
        processor = MOG2FrameProcessor(dict(app.DEFAULT_SETTINGS, warmup_frames=20, mog2_detect_shadows=False,
                                            shadow_filter_enabled=False, _capture_fps=16.0, **settings))
        processor.start_detection()
        return [bool(processor.process_frame(frame.copy(), frame_idx=i, timestamp=i / 16.0)['new_tracks'])
                for i, frame in enumerate(frames)]

    @staticmethod
    def with_block(box=(90, 40, 190, 150)):
        out = picture()
        out[box[1]:box[3], box[0]:box[2]] = (30, 40, 200)
        return out

    def test_it_alerts_later_on(self):
        alerts = self.run_frames([picture()] * 60 + [self.with_block()] * 10)
        self.assertTrue(any(alerts[60:64]))

    def test_the_background_that_a_reset_uncovers_does_not_alert(self):
        # it stood there while the model learned and left right after it
        self.assertFalse(any(self.run_frames([self.with_block()] * 22 + [picture()] * 14)))

    def test_not_what_a_brightness_jump_leaves(self):
        # a gain cannot bring the clipped sky back: it differs from the model from the jump on
        sky = picture()
        sky[:90] = 225
        bright = np.clip(sky * 1.3, 0, 255).astype(np.uint8)
        self.assertFalse(any(self.run_frames([sky] * 60 + [bright] * 12, exposure_guard_enabled=False)))

    def test_not_on_a_jump_with_the_compensation_switched_off(self):
        bright = np.clip(picture() * 1.35, 0, 255).astype(np.uint8)
        quiet = {'exposure_guard_enabled': False, 'brightness_compensation_enabled': False}
        self.assertFalse(any(self.run_frames([picture()] * 60 + [bright] * 12, **quiet)))
        self.assertTrue(any(self.run_frames([picture()] * 60 + [self.with_block()] * 10, **quiet)))

    def test_a_large_object_during_a_jump_alerts_soon_after_it(self):
        frames = [picture()] * 60 + [self.with_block()] * 2 + [np.clip(self.with_block() * 1.2, 0, 255).astype(np.uint8)] * 8
        alerts = self.run_frames(frames, exposure_guard_enabled=False)
        self.assertFalse(any(alerts[:64]))
        self.assertTrue(any(alerts[64:68]))


class HandIsNotSwallowedTests(WatchdogTestCase):
    """The corrupt-frame filter and the exposure guard let a hand through, whatever it looks like."""

    def test_no_frame_with_a_hand_is_thrown_away_and_the_model_is_not_reset(self):
        for place in obvious_scenes.PLACES:
            for look in obvious_scenes.HAND_LOOKS:
                for side in ('top', 'left', 'right', 'bottom'):
                    with self.subTest(place=place, look=look, side=side):
                        frames, _truth, _info = obvious_scenes.hand('in025', side, place, look=look, after_s=0.6, empty_s=1.0)
                        settings = track_bench.settings_for('gsoc', 'simple', 16.0)
                        guard, processor = CorruptionFilter(settings), MOG2FrameProcessor(settings)
                        processor.start_detection()
                        thrown = 0
                        for index, frame in enumerate(frames):
                            if not guard.process(frame).accepted:
                                thrown += 1
                                continue
                            processor._learned_light(frame)
                        self.assertEqual((thrown, processor.scene_resets), (0, 0))


class HandAlertsTests(WatchdogTestCase):
    """A few of the 56 clips; all of them: ``python -m tools.obvious_bench``."""

    def delay(self, kind, algorithm, tracker, **how):
        frames, truth, info = obvious_scenes.hand(**how)
        settings = track_bench.settings_for(algorithm, tracker, info['fps'])
        guard, processor = CorruptionFilter(settings), kind(settings)
        processor.start_detection()
        first = next(i for i, box in enumerate(truth) if box is not None)
        for index, frame in enumerate(frames):
            if not guard.process(frame).accepted:
                continue
            result = processor.process_frame(frame, frame_idx=index, timestamp=index / info['fps'])
            boxes = dict(zip(result['confirmed_ids'], result['confirmed_boxes']))
            if any(truth[index] is not None and missed.covers(boxes[n], truth[index]) for n in result['new_tracks']):
                return (index - first) / info['fps']
        return None

    def test_a_hand_that_comes_in_within_a_quarter_of_a_second_and_stops(self):
        for kind, algorithm in ((GSOCFrameProcessor, 'gsoc'), (SubsenseFrameProcessor, 'subsense')):
            for tracker in ('simple', 'ocsort'):
                for side, place in (('top', 'street'), ('left', 'room')):
                    with self.subTest(algorithm=algorithm, tracker=tracker, side=side, place=place):
                        delay = self.delay(kind, algorithm, tracker, way='in025', side=side, place=place, after_s=0.8)
                        self.assertIsNotNone(delay)
                        self.assertLessEqual(delay, 0.6)

    def test_a_dark_sleeve_a_bright_hand_and_one_as_gray_as_the_wall(self):
        for look in ('dark', 'bright', 'same_gray'):
            for tracker in ('simple', 'ocsort'):
                with self.subTest(look=look, tracker=tracker):
                    delay = self.delay(GSOCFrameProcessor, 'gsoc', tracker, way='in025', side='top', place='room',
                                       look=look, after_s=0.8)
                    self.assertIsNotNone(delay)
                    self.assertLessEqual(delay, 0.6)


if __name__ == '__main__':
    unittest.main()
