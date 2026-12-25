"""S15 D1: old places, soft shade and mere light leave the mask; objects stay, also those that hardly differ."""

import unittest

import cv2
import numpy as np

from tests import WatchdogTestCase

import app
import params
from frame_processor import GSOCFrameProcessor, SubsenseFrameProcessor
from mask_cleaner import DEFAULTS, STEPS, MaskCleaner
from shadow_filter import ShadowFilter
from tools import missed, obvious_scenes, session_scenes, track_bench

KINDS = {'gsoc': GSOCFrameProcessor, 'subsense': SubsenseFrameProcessor}
FPS = 16


def noisy(picture, seed, sigma=2.0):
    return np.clip(picture + np.random.default_rng(seed).normal(0, sigma, picture.shape), 0, 255).astype(np.uint8)


def plain(colour=(60, 70, 150)):
    """A smooth table: no texture that could be compared."""
    return np.full((240, 320, 3), colour, np.float32)


def blob(centre, axes, soft=0):
    out = np.zeros((240, 320), np.float32)
    cv2.ellipse(out, centre, axes, 0, 0, 360, 1.0, -1)
    return cv2.GaussianBlur(out, (0, 0), soft) if soft else out


def shade(picture, where, factor):
    return picture * (1.0 - where[..., None] * (1.0 - factor))


def paint(picture, where, colour):
    return picture * (1.0 - where[..., None]) + np.float32(colour) * where[..., None]


def cleaned(now, scene, mask, cleaner=None, **more):
    scene = scene.astype(np.float32)
    out, counts = (cleaner or MaskCleaner()).clean(noisy(now, 5), (mask > 0.1).astype(np.uint8) * 255, scene, **more)
    return out, counts, scene


def left(out, where):
    """Share of the object that is still in the mask."""
    core = where > 0.5
    return float((out[core] > 0).mean())


class RemovedTests(WatchdogTestCase):
    def test_a_soft_shadow_on_a_smooth_table(self):
        for factor in (0.45, 0.65, 0.8):
            with self.subTest(factor=factor):
                where = blob((150, 170), (70, 35), soft=9)
                out, counts, _scene = cleaned(shade(plain(), where, factor), plain(), where)
                self.assertEqual(cv2.countNonZero(out), 0)
                self.assertGreaterEqual(counts['lit'] + counts['soft'], 1)

    def test_a_place_that_looks_like_the_empty_scene(self):
        where = blob((150, 120), (40, 40))
        out, counts, _scene = cleaned(plain() + 3.0, plain(), where)
        self.assertEqual((cv2.countNonZero(out), counts['same']), (0, 1))

    def test_soft_shade_around_a_person_does_not_widen_the_box(self):
        person, around = blob((160, 110), (14, 60)), blob((160, 110), (80, 90), soft=20)
        now = paint(shade(plain((190, 195, 200)), around, 0.9), person, (35, 32, 30))
        out, _counts, _scene = cleaned(now, plain((190, 195, 200)), around + person)
        x, _y, w, _h = cv2.boundingRect(out)
        self.assertLessEqual(w, 1.5 * 28)
        self.assertGreater(left(out, person), 0.9)

    def test_a_reflection_that_fades_out_below_a_person(self):
        person = blob((160, 90), (16, 70))
        below = blob((160, 160), (26, 45), soft=8)
        now = paint(shade(plain(), below, 0.6), person, (35, 32, 30))
        out, _counts, _scene = cleaned(now, plain(), np.maximum(person, below))
        _x, y, _w, h = cv2.boundingRect(out)
        self.assertLess(y + h, 185)                                # the person ends at 160, the reflection at 215
        self.assertGreater(left(out, person), 0.9)

    def test_the_place_where_somebody_stood_while_the_scene_was_learned(self):
        person = blob((160, 110), (16, 70))
        scene, cleaner = paint(plain(), person, (200, 190, 185)), MaskCleaner()
        scene = cv2.GaussianBlur(scene, (3, 3), 0)
        steps = []
        for index in range(6):
            out, counts, scene = cleaned(plain(), scene, person, cleaner, seconds=1 / FPS)
            steps.append((cv2.countNonZero(out) > 0, counts['uncovered']))
        self.assertEqual(steps[0], (True, 0))                      # a part that has just appeared may be a fast object
        self.assertEqual(sum(uncovered for _left, uncovered in steps), 1)
        self.assertFalse(steps[-1][0])
        self.assertLess(float(np.abs(scene - plain())[person > 0.9].mean()), 5)         # learned at once


class KeptTests(WatchdogTestCase):
    def kept(self, now, scene, where, share=0.85, frames=12):
        cleaner = MaskCleaner()
        for _ in range(frames):                                    # also when it stands still
            out, _counts, scene = cleaned(now, scene, where, cleaner, seconds=1 / FPS)
        self.assertGreater(left(out, where), share)

    def test_a_hand_before_a_plain_wall(self):
        self.kept(paint(plain((112, 120, 126)), blob((160, 60), (30, 70)), (118, 146, 190)), plain((112, 120, 126)),
                  blob((160, 60), (30, 70)))

    def test_a_fast_blurred_hand_over_texture_that_is_stronger_than_its_outline(self):
        # measured: without the wait for a still part 5 of 56 hands were taken for an old place
        still = obvious_scenes.street(0)
        frames, truth, _info = obvious_scenes.hand('in_out', 'top', 'street', 0, FPS)
        index = next(i for i, box in enumerate(truth) if box is not None) + 3
        where = np.zeros((240, 320), np.float32)
        x1, y1, x2, y2 = truth[index]
        where[y1:y2, x1:x2] = 1.0
        out, _counts = MaskCleaner().clean(frames[index], (where * 255).astype(np.uint8), still.astype(np.float32))
        self.assertGreater(left(out, where), 0.7)

    def test_a_white_shirt_before_a_white_wall(self):
        where = blob((160, 120), (25, 50))
        self.kept(paint(plain((205, 208, 210)), cv2.GaussianBlur(where, (3, 3), 0), (236, 238, 240)), plain((205, 208, 210)), where)

    def test_headlights_at_night(self):
        # smooth and bright as the sun, but another colour: the yellow road becomes white
        glow = blob((160, 120), (22, 18), soft=5)
        self.kept(paint(plain((40, 190, 235)), glow, (250, 252, 254)), plain((40, 190, 235)), glow, share=0.6)

    def test_a_faint_car_in_the_snow(self):
        # 12 % darker and small, yet its outline is sharp for so weak a contrast
        car = np.zeros((240, 320), np.float32)
        car[60:71, 100:120] = 1.0
        self.kept(paint(plain((170, 172, 174)), car, (149, 151, 153)), plain((170, 172, 174)), car, share=0.7)

    def test_a_part_that_nothing_was_cut_from_stays_to_the_pixel(self):
        mask = np.zeros((240, 320), np.float32)
        mask[60:80, 100:112] = 1.0
        mask[70:71, 112:118] = 1.0                                 # a thread that a cut would leave behind
        now = paint(plain((170, 172, 174)), mask, (30, 30, 30))
        out, _counts, _scene = cleaned(now, plain((170, 172, 174)), mask)
        np.testing.assert_array_equal(out > 0, mask > 0)

    def test_nothing_is_said_about_places_never_seen_empty(self):
        where = blob((150, 120), (40, 40))
        unseen = (where > 0).astype(np.uint8)
        out, _counts, _scene = cleaned(plain(), plain(), where, unseen=unseen)
        self.assertGreater(left(out, where), 0.99)

    def test_a_larger_picture_loses_the_same_places(self):
        person, below = blob((160, 90), (16, 70)), blob((160, 160), (26, 45), soft=8)
        now = paint(shade(plain(), below, 0.6), person, (35, 32, 30))
        light = ShadowFilter()
        double = lambda p: cv2.resize(p, (640, 480), interpolation=cv2.INTER_LINEAR)          # noqa: E731
        light.learn(noisy(double(plain()), 1))
        mask = (double(np.maximum(person, below)) > 0.1).astype(np.uint8) * 255
        out, _counts = MaskCleaner().clean_any_size(noisy(double(now), 2), mask, light)
        self.assertEqual(out.shape, (480, 640))
        _x, y, _w, h = cv2.boundingRect(out)
        self.assertLess(y + h, 2 * 187)
        self.assertGreater(left(out, double(person)), 0.9)


def drawn(still, kind, seed=0):
    """(frames, truth) of one moving thing that hardly differs from what is behind it."""
    frames = [noisy(still, i, 3.0) for i in range(56)]
    truth = [None] * 56
    things = {'dark car on asphalt': ((80, 34), 150, (46, 44, 48), 7), 'dark clothes, dark wall': ((22, 70), 120, (30, 27, 26), 5),
              'white shirt, white wall': ((26, 60), 100, (240, 242, 243), 5), 'gray box, gray floor': ((44, 30), 180, (92, 94, 95), 5)}
    (w, h), y, colour, speed = things[kind]
    for step in range(44):
        picture, x = still.copy(), 10 + step * speed
        layer = np.zeros((240, 320), np.float32)
        cv2.rectangle(layer, (x, y), (x + w, y + h), 1.0, -1)
        layer = cv2.blur(layer, (max(1, speed // 2), 1))
        frames.append(noisy(paint(picture, layer, colour), 56 + step, 3.0))
        truth.append((x, y, min(x + w, 320), y + h) if x < 310 else None)
    return frames, truth


class HeadlightTests(WatchdogTestCase):
    def lit(self, ground, factor):
        """(pixels left, pixels in the mask) of a smooth patch of light on a plain ground."""
        y, x = np.mgrid[0:240, 0:320].astype(np.float32)
        patch = np.exp(-(((x - 160) / 60) ** 2 + ((y - 120) / 40) ** 2) ** 2)
        scene = np.full((240, 320, 3), ground, np.float32)
        frame = scene * (1 + (factor - 1) * patch[:, :, None])
        mask = ((patch > 0.3) * 255).astype(np.uint8)
        cleaned, _counts = MaskCleaner().clean(frame.astype(np.uint8), mask, scene, {'clean_soft_pct': 0.0}, seconds=1 / 16)
        return np.count_nonzero(cleaned), np.count_nonzero(mask)

    def test_light_on_a_dark_road_runs_before_a_car_and_stays(self):
        left, whole = self.lit(45, 1.8)
        self.assertGreater(left, 0.9 * whole)

    def test_a_shadow_on_a_floor_goes_and_so_does_the_light_when_it_left(self):
        self.assertEqual(self.lit(130, 0.6)[0], 0)
        self.assertEqual(self.lit(130, 1.5)[0], 0)


class WholePictureTests(WatchdogTestCase):
    def test_a_change_of_light_over_the_whole_picture(self):
        scene = np.full((120, 160, 3), 120, np.float32)
        for factor in (0.8, 1.2):
            cleaned, _counts = MaskCleaner().clean((scene * factor).astype(np.uint8), np.full((120, 160), 255, np.uint8), scene)
            self.assertEqual(cleaned.shape, (120, 160))


class GrayHandTests(WatchdogTestCase):
    """A hand exactly as gray as the wall: only pieces of it reach the mask, where it covers a window or a sign."""

    def test_a_piece_of_a_standing_hand_is_not_an_old_place(self):
        scene = np.full((240, 320, 3), 125, np.float32)
        scene[60:100, 120:170] = 40                                       # a dark window
        frame = scene.copy()
        frame[0:150, 100:190] = (84, 112, 158)                            # the hand covers it; as gray as the wall
        mask = np.zeros((240, 320), np.uint8)
        mask[60:100, 120:170] = 255
        cleaner = MaskCleaner()
        for _ in range(20):
            cleaned, counts = cleaner.clean(frame.astype(np.uint8), mask, scene, seconds=1 / 16)
            self.assertEqual(counts['uncovered'], 0)
            self.assertGreater(np.count_nonzero(cleaned), 0.8 * np.count_nonzero(mask))

    def test_the_same_place_with_nothing_around_it_is_an_old_place(self):
        scene = np.full((240, 320, 3), 125, np.float32)
        scene[60:100, 120:170] = 40
        frame = np.full((240, 320, 3), 125, np.uint8)
        mask = np.zeros((240, 320), np.uint8)
        mask[60:100, 120:170] = 255
        cleaner = MaskCleaner()
        self.assertGreater(sum(cleaner.clean(frame, mask, scene, seconds=1 / 16)[1]['uncovered'] for _ in range(20)), 0)


class PipelineTests(WatchdogTestCase):
    """The whole processor on drawn clips; the user's own frames: ``python -m tools.session_bench``."""

    def run_clip(self, algorithm, frames, tracker='simple', **extra):
        processor = KINDS[algorithm](track_bench.settings_for(algorithm, tracker, FPS, extra))
        processor.start_detection()
        return processor, [processor.process_frame(frame.copy(), frame_idx=i, timestamp=i / FPS)
                           for i, frame in enumerate(frames)]

    def assert_found(self, algorithm, frames, truth, **more):
        _processor, results = self.run_clip(algorithm, frames, **more)
        found = [i for i, r in enumerate(results) if truth[i] is not None and any(
            missed.covers(box, truth[i], (320, 240)) for number, box in zip(r['confirmed_ids'], r['confirmed_boxes'])
            if number in r['new_tracks'])]
        self.assertTrue(found, 'no alert on the object')

    def test_things_that_hardly_differ_from_what_is_behind_them(self):
        walls = {'dark car on asphalt': obvious_scenes.street(0), 'dark clothes, dark wall': plain((52, 50, 50)),
                 'white shirt, white wall': plain((212, 214, 215)), 'gray box, gray floor': plain((122, 124, 125))}
        for kind, still in walls.items():
            frames, truth = drawn(still, kind)
            for algorithm in KINDS:
                with self.subTest(kind, algorithm=algorithm):
                    self.assert_found(algorithm, frames, truth)

    def test_a_person_inside_a_large_soft_shadow(self):
        still = plain((150, 155, 158))
        large = blob((160, 160), (130, 60), soft=14)
        frames, truth = [noisy(still, i, 3.0) for i in range(56)], [None] * 56
        for step in range(70):
            picture = shade(still, large * min(1.0, step / 16), 0.55)
            box = None
            if step >= 26:
                x = 60 + (step - 26) * 4
                person = np.zeros((240, 320), np.float32)
                person[120:190, x:x + 20] = 1.0
                picture, box = paint(picture, person, (46, 38, 34)), (x, 120, x + 20, 190)
            frames.append(noisy(picture, 56 + step, 3.0))
            truth.append(box)
        for algorithm in KINDS:
            with self.subTest(algorithm=algorithm):
                _processor, results = self.run_clip(algorithm, frames)
                self.assertEqual(sum(len(r['new_tracks']) for r in results[:56 + 26]), 0)          # the shadow alone
                self.assert_found(algorithm, frames, truth)

    def put_down(self):
        """Somebody carries a box in, puts it down and goes back; the scene was learned without the box."""
        still = plain((150, 155, 158))
        frames, truth = [noisy(still, i, 3.0) for i in range(56)], []
        for step in range(110):
            picture = still.copy()
            x = 10 + step * 5 if step < 30 else 155 - (step - 36) * 5 if step >= 36 else 155
            box_at = min(x + 24, 179) if step < 36 else 179
            person, thing = np.zeros((240, 320), np.float32), np.zeros((240, 320), np.float32)
            cv2.rectangle(person, (x, 90), (x + 22, 190), 1.0, -1)
            cv2.rectangle(thing, (box_at, 160), (box_at + 34, 190), 1.0, -1)
            frames.append(noisy(paint(paint(picture, person, (52, 40, 36)), thing, (90, 120, 160)), 56 + step, 3.0))
            truth.append((box_at, 160, box_at + 34, 190))
        return frames, truth

    def test_an_object_that_is_put_down_is_not_an_uncovered_place(self):
        frames, truth = self.put_down()
        for algorithm in KINDS:
            with self.subTest(algorithm=algorithm):
                processor, results = self.run_clip(algorithm, frames[:56 + 90])
                x1, y1, x2, y2 = truth[89]
                self.assertGreater(float((processor._mask[y1:y2, x1:x2] > 0).mean()), 0.6)
                scene = processor._light.background[y1 + 5:y2 - 5, x1 + 5:x2 - 5].mean(axis=(0, 1))
                self.assertLess(float(np.abs(scene - (150, 155, 158)).max()), 12)          # the box is not the empty scene

    def test_the_box_is_not_dragged_from_the_old_place(self):
        still = plain((190, 195, 200))
        def at(x):
            person = np.zeros((240, 320), np.float32)
            cv2.rectangle(person, (x, 60), (x + 30, 200), 1.0, -1)
            return paint(still, cv2.GaussianBlur(person, (3, 3), 0), (40, 34, 32)), (x, 60, x + 30, 200)
        way = [80] * 60 + [80 + 3 * step for step in range(56)]
        frames = [noisy(at(x)[0], i, 3.0) for i, x in enumerate(way)]
        def dragged(**extra):
            """Frames with a box over the old place after the person has left it."""
            _processor, results = self.run_clip('gsoc', frames, **extra)
            return sum(any(box[0] < 110 for box in result['confirmed_boxes'])
                       for x, result in zip(way, results) if x > 115)
        self.assertGreater(dragged(clean_mask_enabled=False), 35)
        self.assertLess(dragged(), 8)

    def test_the_counts_name_the_step(self):
        where = blob((150, 170), (70, 35), soft=9)
        frames = [noisy(plain(), i) for i in range(50)] + [noisy(shade(plain(), where, 0.6), 50 + i) for i in range(8)]
        _processor, results = self.run_clip('gsoc', frames)
        self.assertEqual(set(results[-1]['cleaned']), set(STEPS))
        self.assertGreater(sum(r['cleaned'].get('lit', 0) + r['cleaned'].get('soft', 0) for r in results), 0)
        self.assertEqual(sum(len(r['new_tracks']) for r in results), 0)
        self.assertIn('clean', results[-1]['timings'])

    def test_switched_off_the_mask_is_the_old_one(self):
        where = blob((150, 170), (70, 35), soft=9)
        frames = [noisy(plain(), i) for i in range(50)] + [noisy(shade(plain(), where, 0.6), 50 + i) for i in range(8)]
        processor, results = self.run_clip('gsoc', frames, clean_mask_enabled=False)
        self.assertGreater(cv2.countNonZero(processor._mask), 3000)
        self.assertEqual([r['cleaned'] for r in results if r['cleaned']], [])

    def test_it_works_without_the_texture_filter(self):
        where = blob((150, 170), (70, 35), soft=9)
        frames = [noisy(plain(), i) for i in range(50)] + [noisy(shade(plain(), where, 0.6), 50 + i) for i in range(8)]
        processor, results = self.run_clip('gsoc', frames, shadow_filter_enabled=False)
        self.assertEqual(cv2.countNonZero(processor._mask), 0)

    def test_a_passing_shadow_is_not_learned_as_the_scene(self):
        where = blob((150, 170), (70, 35), soft=9)
        frames = [noisy(plain(), i) for i in range(50)] + [noisy(shade(plain(), where, 0.6), 50 + i) for i in range(48)]
        processor, _results = self.run_clip('subsense', frames)
        self.assertLess(float(np.abs(processor._light.background - plain())[where > 0.9].mean()), 12)


class SettingsTests(WatchdogTestCase):
    def test_one_check_box_and_the_limits_under_advanced(self):
        for key, value in DEFAULTS.items():
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertEqual((spec.default, spec.section, spec.new, spec.ui), (value, 'Захист від тіні', True, True))
                self.assertEqual(spec.group, 'Basic' if key == 'clean_mask_enabled' else 'Advanced')
                self.assertIn('[NEW]', spec.tooltip)
                self.assertEqual(app.DEFAULT_SETTINGS[key], value)
                if key != 'clean_mask_enabled':
                    self.assertIn('[ПРИПУЩЕННЯ]', spec.tooltip)
        self.assertEqual(params.PARAM_SPECS['clean_mask_enabled'].label, 'Прибирати сліди й порожні бокси')


@unittest.skipIf(session_scenes.session_folder() is None, 'the pictures of screenshots/session19 are not here')
class UserFrameTests(WatchdogTestCase):
    """The frames the task was written from; they stay on this PC."""

    def look(self, now, empty):
        folder = str(session_scenes.session_folder())
        small = lambda name: track_bench.small(session_scenes.frame(folder, name)).copy()       # noqa: E731
        frame, scene = small(now), small(empty).astype(np.float32)
        changed = (cv2.blur(cv2.absdiff(frame, scene.astype(np.uint8)), (5, 5)).max(2) > 12).astype(np.uint8) * 255
        edge = session_scenes.TABLE_EDGE * frame.shape[0] // session_scenes.HEIGHT
        changed[edge - 3:edge + 4] = 0                              # the models give the shadow a part of its own
        out, _counts = MaskCleaner().clean(frame, changed, scene)
        return out, changed

    def test_the_shadow_on_the_table_goes_and_the_hand_stays(self):
        out, changed = self.look('181502', '181447')
        edge = session_scenes.TABLE_EDGE * out.shape[0] // session_scenes.HEIGHT
        self.assertLess(cv2.countNonZero(out[edge + 4:]), 0.1 * cv2.countNonZero(changed[edge + 4:]))
        self.assertGreater(cv2.countNonZero(out[:edge]), 0.85 * cv2.countNonZero(changed[:edge]))


if __name__ == '__main__':
    unittest.main()
