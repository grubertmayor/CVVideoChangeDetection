"""S14 S: sun and shadow change the brightness of a place, an object covers it."""

import unittest
from types import SimpleNamespace

import cv2
import numpy as np

from tests import WatchdogTestCase

import app
import params
from frame_processor import GSOCFrameProcessor, MOG2FrameProcessor, SubsenseFrameProcessor
from shadow_filter import ShadowFilter
from tools import missed, obvious_scenes, track_bench

BOX = (110, 110, 200, 180)
KINDS = {'gsoc': GSOCFrameProcessor, 'subsense': SubsenseFrameProcessor, 'mog2': MOG2FrameProcessor}


def noisy(picture, seed):
    return np.clip(picture + np.random.default_rng(seed).normal(0, 3, picture.shape), 0, 255).astype(np.uint8)


def scene(place='street'):
    return obvious_scenes.BACKGROUNDS[place](0)


def taught(still):
    light = ShadowFilter()
    for index in range(20):
        light.learn(noisy(still, index))
    return light


def filled(box=BOX):
    mask = np.zeros((240, 320), np.uint8)
    mask[box[1]:box[3], box[0]:box[2]] = 255
    return mask


class LightShareTests(WatchdogTestCase):
    def share(self, change, place='street', box=BOX, **more):
        still = scene(place)
        now = still.copy()
        part = now[box[1]:box[3], box[0]:box[2]]
        part[:] = change(part)
        return taught(still).light_share(noisy(now, 99), filled(box), box, **more)

    def test_shadow_and_sun_are_light(self):
        for name, factor in (('shadow', (0.55, 0.5, 0.47)), ('light shadow', (0.74, 0.7, 0.67)), ('sun', (1.45, 1.5, 1.55))):
            with self.subTest(name):
                self.assertGreaterEqual(self.share(lambda p, f=factor: p * np.float32(f)), 0.6)

    def test_dark_clothes_and_a_dark_car_are_objects(self):
        for name, colour in (('black coat', (32, 30, 30)), ('dark car', (52, 50, 54)), ('gray car', (70, 74, 76))):
            with self.subTest(name):
                self.assertLess(self.share(lambda p, c=colour: np.full_like(p, c)), 0.3)

    def test_a_plain_wall_gives_no_answer(self):
        self.assertIsNone(self.share(lambda p: p * 0.5, place='room', box=(60, 40, 150, 120)))

    def test_a_person_with_a_long_shadow_is_not_light(self):
        def person_in_shadow(part):
            out = part * 0.5
            out[8:44, 6:20] = (150, 60, 50)                         # 500 px of a person, 5800 px of shadow
            return out
        self.assertGreaterEqual(self.share(person_in_shadow), 0.6)            # by the share alone it would be lost
        self.assertLess(self.share(person_in_shadow, solid_px=80), 0.6)


    def test_a_larger_picture_gets_the_same_answers(self):
        still = cv2.resize(scene(), (640, 480), interpolation=cv2.INTER_CUBIC)
        light, (x1, y1, x2, y2) = taught(still), [2 * v for v in BOX]
        mask = cv2.resize(filled(), (640, 480), interpolation=cv2.INTER_NEAREST)
        shadow, person, car = still.copy(), still.copy(), still.copy()
        shadow[y1:y2, x1:x2] = shadow[y1:y2, x1:x2] * 0.5
        person[y1:y2, x1:x2] = person[y1:y2, x1:x2] * 0.5
        person[y1 + 16:y1 + 88, x1 + 12:x1 + 40] = (150, 60, 50)
        car[y1:y2, x1:x2] = (52, 50, 54)
        shares = [light.light_share(noisy(now, 99), mask, (x1, y1, x2, y2), solid_px=80) for now in (shadow, person, car)]
        self.assertGreaterEqual(shares[0], 0.6)
        self.assertLess(max(shares[1:]), 0.3)


class EmptyScenePictureTests(WatchdogTestCase):
    def test_it_learns_only_where_nothing_is_found(self):
        still = scene()
        light = taught(still)
        changed = np.clip(still + 30, 0, 255)
        for index in range(200):
            light.follow(noisy(changed, index), filled(), 1 / 16.0)
        difference = (light.background - still).mean(axis=2)
        self.assertAlmostEqual(float(difference[30:80, 30:80].mean()), 30, delta=3)
        self.assertAlmostEqual(float(difference[125:165, 125:185].mean()), 0, delta=1.5)

    def test_the_speed_is_in_seconds_not_in_frames(self):
        still, seen = scene(), []
        for fps in (8, 16, 32):
            light = taught(still)
            for index in range(fps):
                light.follow(np.clip(still + 40, 0, 255).astype(np.uint8), np.zeros((240, 320), np.uint8), 1.0 / fps)
            seen.append(float((light.background - still)[30:80].mean()))
        self.assertAlmostEqual(seen[0], seen[2], delta=1.0)


    def test_what_stands_there_when_it_starts_is_not_the_empty_scene(self):
        # switched on while a person is in view: the picture of the scene knows nothing about that place
        with_person = scene()
        x1, y1, x2, y2 = BOX
        with_person[y1:y2, x1:x2] = np.random.default_rng(3).integers(20, 90, (y2 - y1, x2 - x1, 3), np.uint8)
        light, mask = ShadowFilter(), filled()
        light.follow(with_person, mask, 0.0)
        for _ in range(5):
            light.follow(with_person, mask, 1 / 16.0)
        self.assertIsNone(light.light_share(with_person, mask, BOX))
        # it leaves: the place is seen empty, from then on a shadow on it is told from an object
        nothing = np.zeros_like(mask)
        for index in range(3):
            light.follow(noisy(scene(), index), nothing, 1 / 16.0)
        shadow = scene()
        shadow[y1:y2, x1:x2] = shadow[y1:y2, x1:x2] * 0.5
        self.assertGreaterEqual(light.light_share(noisy(shadow, 9), mask, BOX), 0.6)


class PipelineTests(WatchdogTestCase):
    """The whole processor on drawn clips; all of them: ``python -m tools.obvious_bench``."""

    def run_clip(self, algorithm, frames, fps=16, tracker='simple', **extra):
        settings = track_bench.settings_for(algorithm, tracker, fps, extra)
        processor = KINDS[algorithm](settings)
        processor.start_detection()
        results = [processor.process_frame(frame.copy(), frame_idx=i, timestamp=i / fps) for i, frame in enumerate(frames)]
        return processor, results

    def alerts(self, *args, **more):
        return sum(len(result['new_tracks']) for result in self.run_clip(*args, **more)[1])

    def test_a_patch_of_shadow_that_comes_and_goes(self):
        frames, _ = obvious_scenes.light('patch', 0.5, 0, seconds=8.0)
        for algorithm in ('gsoc', 'mog2'):
            with self.subTest(algorithm=algorithm):
                extra = {'mog2_detect_shadows': False} if algorithm == 'mog2' else {}
                self.assertGreater(self.alerts(algorithm, frames, shadow_filter_enabled=False, **extra), 0)
                processor, results = self.run_clip(algorithm, frames, **extra)
                self.assertEqual(sum(len(r['new_tracks']) for r in results), 0)
                self.assertGreater(sum(r['light']['dropped'] for r in results), 10)

    def test_the_counter_stands_still_when_nothing_is_analysed(self):
        frames, _ = obvious_scenes.light('patch', 0.5, 0, seconds=8.0)
        processor, results = self.run_clip('gsoc', frames)
        last = next(i for i, r in enumerate(results) if r['light']['dropped'])
        processor, results = self.run_clip('gsoc', frames[:last + 1])
        self.assertGreater(results[-1]['light']['dropped'], 0)
        processor.detection_enabled = False
        for index in range(3):
            result = processor.process_frame(frames[last].copy(), frame_idx=last + 1 + index, timestamp=(last + 1 + index) / 16)
            self.assertEqual(result['light']['dropped'], 0)

    def test_a_dark_car_and_dark_clothes_on_asphalt_alert(self):
        still = scene()
        for name, size, colour in (('car', (80, 34), (46, 44, 48)), ('clothes', (20, 52), (34, 32, 36))):
            frames = [noisy(still, i) for i in range(50)]
            for step in range(26):
                picture = still.copy()
                x = step * 7
                cv2.rectangle(picture, (x, 150), (x + size[0], 150 + size[1]), colour, -1)
                frames.append(noisy(picture, 50 + step))
            for tracker in ('simple', 'ocsort'):
                with self.subTest(name, tracker=tracker):
                    self.assertEqual(self.alerts('gsoc', frames, tracker=tracker), 1)

    def test_a_person_who_walks_inside_a_large_shadow_alerts(self):
        still = scene()
        frames = [noisy(still, i) for i in range(50)]
        for step in range(60):
            picture = still.copy()
            picture[125:235, 20:300] *= 0.5                          # the shadow comes and stays
            if step >= 24:
                x = 40 + (step - 24) * 5
                cv2.rectangle(picture, (x, 140), (x + 18, 190), (30, 24, 22), -1)
                cv2.circle(picture, (x + 9, 134), 6, (60, 75, 98), -1)
            frames.append(noisy(picture, 50 + step))
        _processor, results = self.run_clip('gsoc', frames)
        self.assertEqual(sum(len(r['new_tracks']) for r in results[:74]), 0)
        found = [r for r in results[74:] if r['new_tracks']]
        self.assertGreaterEqual(len(found), 1)

    def test_an_object_that_has_alerted_is_never_dropped(self):
        frames, truth, info = obvious_scenes.hand('in050', 'top', 'street', after_s=1.5)
        processor, results = self.run_clip('gsoc', frames)
        first = next(i for i, r in enumerate(results) if r['new_tracks'])
        processor._light.light_shares = lambda _f, _m, boxes, *_a, **_k: [1.0] * len(boxes)      # everything is light now
        for index in range(12):
            result = processor.process_frame(frames[-1].copy(), frame_idx=len(frames) + index,
                                             timestamp=(len(frames) + index) / 16.0)
            self.assertTrue(any(missed.covers(box, truth[-1]) for box in result['confirmed_boxes']))
        self.assertLess(first, len(frames))

    def test_a_known_object_gives_no_right_to_the_shadows_around_it(self):
        settings = track_bench.settings_for('gsoc', 'simple', 16)
        processor = GSOCFrameProcessor(settings)
        blob = lambda x1, y1, x2, y2: SimpleNamespace(minX=x1, minY=y1, maxX=x2, maxY=y2)
        processor.confirmed_tracks = {1: (50, 50, 150, 150)}
        processor.blobs[:] = [blob(60, 60, 80, 80), blob(48, 52, 150, 149), blob(100, 100, 120, 125), blob(200, 50, 220, 90)]
        self.assertEqual(processor._known_blobs(), {1})

    def test_plain_surfaces_are_counted_as_doubt(self):
        frames, _ = obvious_scenes.light('patch', 0.5, 0, place='room', seconds=2.0)
        _processor, results = self.run_clip('gsoc', frames)
        self.assertGreater(sum(r['light']['doubt'] for r in results), 0)

    def test_switched_off_it_does_nothing_and_takes_no_time(self):
        frames, _ = obvious_scenes.light('patch', 0.5, 0, seconds=2.0)
        processor, results = self.run_clip('gsoc', frames, shadow_filter_enabled=False, clean_mask_enabled=False)
        self.assertIsNone(processor._light.background)
        self.assertEqual({r['timings']['shadow'] for r in results if 'shadow' in (r['timings'] or {})}, {0.0})
        self.assertEqual(sum(r['light']['dropped'] + r['light']['doubt'] for r in results), 0)

    def test_the_picture_starts_anew_with_the_model(self):
        frames, _ = obvious_scenes.light('patch', 0.5, 0, seconds=1.0)
        processor, _results = self.run_clip('gsoc', frames)
        before = processor._light.background.copy()
        processor.reset_for_scene_change()
        self.assertIsNone(processor._light.background)
        processor.process_frame(np.full_like(frames[0], 90), frame_idx=500, timestamp=40.0)
        self.assertGreater(float(np.abs(processor._light.background - before).mean()), 5)


class SettingsTests(WatchdogTestCase):
    KEYS = ('shadow_filter_enabled', 'shadow_share', 'shadow_correlation', 'shadow_color_limit')

    def test_the_section_follows_the_blob_filters(self):
        order = params.PIPELINE_ORDER
        self.assertEqual(order[order.index('Фільтри блобів') + 1], 'Захист від тіні')
        for key in self.KEYS:
            with self.subTest(key=key):
                spec = params.PARAM_SPECS[key]
                self.assertEqual((spec.section, spec.new, spec.ui), ('Захист від тіні', True, True))
                self.assertIn('[NEW]', spec.tooltip)
                self.assertEqual(app.DEFAULT_SETTINGS[key], spec.default)
        self.assertEqual(params.PARAM_SPECS['shadow_filter_enabled'].group, 'Basic')
        self.assertEqual({params.PARAM_SPECS[k].group for k in self.KEYS[1:]}, {'Advanced'})

    def test_the_sections_behind_it_kept_their_parameters(self):
        self.assertEqual(params.PARAM_SPECS['tracker_type'].section, 'Трекінг')
        self.assertEqual(params.PARAM_SPECS['fill_ratio'].section, 'Фільтри блобів')
        self.assertEqual(params.PARAM_SPECS['alert_cooldown_s'].section, 'Тривога та вивід')
        self.assertEqual(params.PARAM_SPECS['analysis_max_stride'].section, 'Продуктивність і діагностика')


if __name__ == '__main__':
    unittest.main()
