"""S16 E: an object that comes in through the edge of the picture and stands or hides again is caught."""

import math
import unittest

import params
from tests import WatchdogTestCase
from tests.test_s14_large import first_alert, trackers

KEY = 'edge_entry_enabled'
FPS = 16.0


def comes_in(depth=40, within=0.25, stays=1.5, side='left', across=(100, 150), size=(320, 240), fps=FPS):
    """Boxes of an arm: its inner side goes ``depth`` px into the picture within so many seconds, then it stands."""
    width, height = size
    moving = max(1, round(within * fps))
    boxes = []
    for index in range(moving + round(stays * fps)):
        d = max(2.0, depth * min(1.0, (index + 1) / moving))
        a, b = across
        boxes.append({'left': (0, a, d, b), 'right': (width - d, a, width, b),
                      'top': (a, 0, b, d), 'bottom': (a, height - d, b, height)}[side])
    return boxes


class RuleTests(WatchdogTestCase):
    def assert_silent(self, boxes, **settings):
        for name, tracker in trackers(**settings):
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(tracker, boxes, FPS), (None, None))

    def test_an_arm_that_comes_in_and_stands_is_caught_at_every_side(self):
        for side in ('left', 'right', 'top', 'bottom'):
            for name, tracker in trackers():
                with self.subTest(tracker=name, side=side):
                    delay, reason = first_alert(tracker, comes_in(side=side), FPS)
                    self.assertEqual(reason, 'entered')
                    self.assertLessEqual(delay, 0.6)

    def test_switched_off_only_the_old_proofs_count(self):
        self.assert_silent(comes_in(), **{KEY: False})

    def test_what_swings_back_is_a_branch(self):
        branch = [(0, 100, 16 + 14 * math.sin(2 * math.pi * index / FPS / 0.7), 150) for index in range(80)]
        self.assert_silent(branch)

    def test_a_palm_of_less_than_14_px_stays_a_known_limit(self):
        self.assert_silent(comes_in(depth=13))

    def test_what_stood_at_the_edge_already_does_not_enter(self):
        self.assert_silent([(0, 100, 20, 150)] * 40)
        self.assert_silent([(0, 100, 20, 150)] * 32 + [(0, 100, 20 + 2 * min(i, 10), 150) for i in range(30)])

    def test_something_in_the_middle_does_not_enter(self):
        self.assert_silent([(20 + x1, y1, 20 + x2, y2) for x1, y1, x2, y2 in comes_in()])

    def test_what_is_suddenly_there_did_not_go_in(self):
        """shadow_busStation: a narrow reflection at the upper edge, 14 px deep in one frame and 37 px from the next one on."""
        self.assert_silent([(262, 0, 273, 14)] + [(262, 0, 273, 37)] * 30)

    def test_a_thing_that_keeps_changing_its_size_does_not_enter(self):
        self.assert_silent([(x1, y1, x2, y2 + (45 if index % 4 < 2 else 0))
                            for index, (x1, y1, x2, y2) in enumerate(comes_in(across=(100, 130)))])

    def test_a_scrap_below_half_a_percent_does_not_enter(self):
        self.assert_silent(comes_in(depth=17, across=(100, 122)))               # 374 px²
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(tracker, comes_in(depth=17, across=(100, 126)), FPS)[1], 'entered')     # 442

    def test_nothing_enters_during_the_warm_up_or_with_a_jump_of_the_light(self):
        for name, tracker in trackers():
            with self.subTest(tracker=name, what='quiet'):
                tracker.motion_confirmer.quiet_since = 10.1
                self.assertEqual(first_alert(tracker, comes_in(), FPS), (None, None))
        for name, tracker in trackers():
            with self.subTest(tracker=name, what='jump'):
                tracker.motion_confirmer.jump = (9.9, 10.1)
                self.assertEqual(first_alert(tracker, comes_in(), FPS), (None, None))

    def test_the_way_is_measured_at_320_px(self):
        for depth, caught in ((26, False), (60, True)):
            for name, tracker in trackers():
                with self.subTest(tracker=name, depth=depth):
                    tracker.set_frame_size(640, 480)
                    boxes = comes_in(depth=depth, across=(100, 170), size=(640, 480))
                    self.assertEqual(first_alert(tracker, boxes, FPS)[1], 'entered' if caught else None)


class SettingTests(WatchdogTestCase):
    def test_the_setting(self):
        spec = params.PARAM_SPECS[KEY]
        self.assertEqual((spec.type, spec.default, spec.new, spec.group), ('bool', True, True, 'Basic'))
        self.assertEqual(spec.section, params.PIPELINE_ORDER[11])
        self.assertIn('14', spec.tooltip)                      # a smaller palm stays a known limit
        for algorithm in ('subsense', 'gsoc', 'mog2'):
            self.assertNotIn(KEY, params.model_restart_keys(algorithm))


if __name__ == '__main__':
    unittest.main()
