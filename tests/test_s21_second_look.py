"""S21: the last question before an alert. A picture that stands still, smooth light and a place where something always stirs
make the program ask again; an object that goes its way still alerts."""

import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np

import app
import params
from frame_processor import BaseProcessor
from motion_confirmer import MotionConfirmer
from object_memory import ObjectMemory
from second_look import SecondLook
from tests import WatchdogTestCase
from tests.test_s14_large import trackers
from tests.tracking_helpers import Raw
from tools import eval_events

FPS = 15.0
WIDTH, HEIGHT = 320, 240


def scene():
    """A street with fine detail everywhere."""
    noise = np.random.default_rng(7).integers(60, 190, (HEIGHT // 4, WIDTH // 4, 3), np.uint8)
    return cv2.resize(noise, (WIDTH, HEIGHT), interpolation=cv2.INTER_CUBIC)


def person(picture, box):
    """Somebody with a striped coat at ``box``."""
    x1, y1, x2, y2 = (int(round(v)) for v in box)
    picture = picture.copy()
    picture[y1:y2, x1:x2] = (30, 40, 50)
    picture[y1:y2, x1 + 3:x2:6] = (200, 210, 220)
    return picture


def plain(picture, box):
    """Somebody in a coat of one colour."""
    x1, y1, x2, y2 = (int(round(v)) for v in box)
    picture = picture.copy()
    picture[y1:y2, x1:x2] = (30, 40, 50)
    return picture


def mask_of(boxes, size=(HEIGHT, WIDTH)):
    mask = np.zeros(size, np.uint8)
    for box in boxes:
        x1, y1, x2, y2 = (int(round(v)) for v in box)
        mask[y1:y2, x1:x2] = 255
    return mask


def asks_the_place():
    look = SecondLook()
    look.restless = 0.6                       # off by default
    return look


def first_alert(tracker, frames, look=None, fps=FPS, start=10.0, empty=None):
    """(seconds to the first confirmation, its reason) for [(picture, boxes)]; (None, None) without one."""
    tracker.set_capture_fps(fps)
    for index, (picture, boxes) in enumerate(frames):
        now = start + index / fps
        if look is not None:
            look.see(picture, mask_of(boxes, picture.shape[:2]), now, empty)
            tracker.motion_confirmer.second_look = look
        tracker.update(boxes, index, now)
        states = tracker.get_track_states()
        if look is not None:
            look.learn(states, now)
        for state in states:
            if state['confirmed']:
                return index / fps, state['metrics']['reason']
    return None, None


def dissolving(seconds=3.0):
    """The box of an old place that slowly dissolves from all sides."""
    for index in range(int(seconds * FPS)):
        half = 40.0 * (0.985 ** index)
        yield 160 - half, 120 - half, 160 + half, 120 + half


def walking(start=40.0, speed=45.0, seconds=3.0, y=(90, 150)):
    for index in range(int(seconds * FPS)):
        x = start + speed * index / FPS
        yield x, y[0], x + 24, y[1]


class StillPictureTests(WatchdogTestCase):
    def test_a_patch_that_changes_its_size_over_a_still_picture_is_no_object(self):
        street = scene()
        frames = [(street, [box]) for box in dissolving()]
        for name, tracker in trackers(large_object_min_pct=0.0):
            with self.subTest(tracker=name, second_look='off'):
                self.assertEqual(first_alert(tracker, frames)[1], 'shrink')
        for name, tracker in trackers(large_object_min_pct=0.0):
            with self.subTest(tracker=name, second_look='on'):
                self.assertEqual(first_alert(tracker, frames, SecondLook()), (None, None))

    def test_somebody_who_stands_while_the_model_forgets_them_is_an_object(self):
        """An arm that came in and stands changes nothing any more, as an old place does. But the empty scene looks different."""
        street, boxes = scene(), list(dissolving())
        body = boxes[0]
        for size in (1, 2):
            big = lambda picture: cv2.resize(picture, None, fx=size, fy=size, interpolation=cv2.INTER_CUBIC)  # noqa: E731
            for stands, reason in ((plain(street, body), 'shrink'), (street, None)):
                frames = [(big(stands), [tuple(size * v for v in box)]) for box in boxes]
                for name, tracker in trackers(large_object_min_pct=0.0):
                    with self.subTest(tracker=name, size=size, reason=reason):
                        tracker.set_frame_size(size * WIDTH, size * HEIGHT)
                        found = first_alert(tracker, frames, SecondLook(), empty=street.astype(np.float32))
                        self.assertEqual(found[1], reason)

    def test_a_shade_that_spreads_over_a_wall_with_detail_is_no_object(self):
        """Much darker than before, yet every stone of the wall is still there."""
        wall, frames = scene(), []
        for index in range(int(2.0 * FPS)):
            half = 14.0 * 1.03 ** index
            box = (60 - half, 120 - half, 60 + half, 120 + half)
            shade = cv2.GaussianBlur(mask_of([box]), (0, 0), 6).astype(np.float32)[..., None] / 255.0
            deeper = min(0.7, 0.05 + 0.035 * index)
            frames.append(((wall * (1.0 - deeper * shade)).astype(np.uint8), [box]))
        for name, tracker in trackers(large_object_min_pct=0.0):
            with self.subTest(tracker=name, second_look='off'):
                self.assertEqual(first_alert(tracker, frames)[1], 'growth')
        for name, tracker in trackers(large_object_min_pct=0.0):
            with self.subTest(tracker=name, second_look='on'):
                self.assertEqual(first_alert(tracker, frames, SecondLook()), (None, None))

    def test_somebody_who_walks_alerts_as_early_as_before(self):
        street = scene()
        frames = [(person(street, box), [box]) for box in walking()]
        for (name, plain), (_, asked) in zip(trackers(), trackers()):
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(asked, frames, SecondLook()), first_alert(plain, frames))

    def test_the_same_at_twice_the_processing_size(self):
        street = scene()
        for frames, reason in (([(street, [box]) for box in dissolving()], None),
                               ([(person(street, box), [box]) for box in walking()], 'motion')):
            double = [(cv2.resize(picture, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC),
                       [tuple(2 * v for v in box) for box in boxes]) for picture, boxes in frames]
            for name, tracker in trackers(large_object_min_pct=0.0):
                with self.subTest(tracker=name, reason=reason):
                    tracker.set_frame_size(2 * WIDTH, 2 * HEIGHT)
                    self.assertEqual(first_alert(tracker, double, SecondLook())[1], reason)

    def test_a_box_outside_the_picture_asks_nothing(self):
        for size in (1, 2):
            look, picture = SecondLook(), cv2.resize(scene(), None, fx=size, fy=size)
            for index in range(10):
                look.see(picture, np.full(picture.shape[:2], 255, np.uint8), 10.0 + index / FPS)
            self.assertTrue(look.nothing_changes((20, 20, 60, 60)))
            self.assertFalse(look.nothing_changes((900, 20, 920, 60)))

    def test_a_doubt_is_no_veto_who_walks_off_after_all_alerts(self):
        street = scene()
        still = [(street, [box]) for box in dissolving(2.0)]
        x1, y1, x2, y2 = still[-1][1][0]
        going = [(person(street, box), [box]) for box in ((x1 + 3 * i, y1, x2 + 3 * i, y2) for i in range(int(2 * FPS)))]
        for name, tracker in trackers(large_object_min_pct=0.0):
            with self.subTest(tracker=name):
                seconds, _ = first_alert(tracker, still + going, SecondLook())
                self.assertGreater(seconds, 2.0)
                self.assertLess(seconds, 2.0 + 1.0)


class LargeTests(WatchdogTestCase):
    def test_the_old_place_of_somebody_does_not_alert_by_its_size(self):
        street = scene()
        frames = [(street, [])] * 8 + [(street, [(100, 0, 170, 90)])] * 20
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(tracker, frames, SecondLook()), (None, None))

    def test_nor_by_its_size_first_and_then_by_dissolving(self):
        """Each proof is asked its own question, also right after the other one."""
        street = scene()
        for sights in range(3, 9):                                # large at first, then it shrinks from this sight on
            boxes = [(100, 20, 180, 100)] * sights + [(100 + 2 * i, 20 + 2 * i, 180 - 2 * i, 100 - 2 * i) for i in range(18)]
            frames = [(street, [])] * 8 + [(street, [box]) for box in boxes]
            for name, tracker in trackers():
                with self.subTest(tracker=name, sights=sights):
                    self.assertEqual(first_alert(tracker, frames, SecondLook()), (None, None))

    def test_at_five_frames_a_second_it_is_compared_with_the_time_before_it_came(self):
        """The picture of 0.4 s ago already shows what came in and stands."""
        street, box = scene(), (100, 0, 170, 90)
        empty = [(street, [])] * 8
        came = empty + [(person(street, box), [box])] * 8
        for (name, plain), (_, asked) in zip(trackers(), trackers()):
            with self.subTest(tracker=name):
                alert = first_alert(plain, came, fps=5.0)
                self.assertEqual(alert[1], 'large')
                self.assertEqual(first_alert(asked, came, SecondLook(), fps=5.0), alert)
        for name, tracker in trackers():
            with self.subTest(tracker=name, what='old place'):
                self.assertEqual(first_alert(tracker, empty + [(street, [box])] * 12, SecondLook(), fps=5.0), (None, None))

    def test_few_pictures_are_kept_for_it(self):
        look, picture = SecondLook(), scene()
        for index in range(200):
            look.see(picture, mask_of([]), 10.0 + index / 30.0)
        kept = [then for then, _picture in look._pictures]
        self.assertLessEqual(len(kept), 32)                          # 0.55 s at 30 fps, and ten a second before that
        self.assertGreater(kept[-1] - kept[0], 1.6)
        self.assertLess(max(b - a for a, b in zip(kept, kept[1:])), 0.15)

    def test_a_hand_before_the_lens_alerts_within_three_sights_as_before(self):
        street, hand = scene(), (100, 0, 170, 90)
        frames = [(street, [])] * 8 + [(person(street, hand), [hand])] * 10
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(tracker, frames, SecondLook()), (10 / FPS, 'large'))

    def test_a_pale_hand_before_a_plain_wall_keeps_its_instant_alert(self):
        """Almost no detail and little contrast, but it was not there before."""
        wall, hand = np.full((HEIGHT, WIDTH, 3), 120, np.uint8), (100, 0, 170, 90)
        frames = [(wall, [])] * 8 + [(self.palm(wall, hand, 127), [hand])] * 10
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(tracker, frames, SecondLook()), (10 / FPS, 'large'))

    @staticmethod
    def palm(wall, box, grey):
        """A hand so near that it is blurred: no edge, no detail."""
        x1, y1, x2, y2 = box
        picture = wall.copy()
        cv2.ellipse(picture, ((x1 + x2) // 2, (y1 + y2) // 2), ((x2 - x1) // 2 - 5, (y2 - y1) // 2 - 5), 0, 0, 360, (grey,) * 3, -1)
        return cv2.GaussianBlur(picture, (0, 0), 8)

    def test_a_blurred_palm_that_moves_before_a_plain_wall_alerts_as_early_as_before(self):
        wall = np.full((HEIGHT, WIDTH, 3), 120, np.uint8)
        boxes = [(80 + 6 * i, 40, 150 + 6 * i, 120) for i in range(20)]
        frames = [(wall, [])] * 8 + [(self.palm(wall, box, 165), [box]) for box in boxes]
        for (name, plain), (_, asked) in zip(trackers(large_object_min_pct=0.0), trackers(large_object_min_pct=0.0)):
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(asked, frames, SecondLook()), first_alert(plain, frames))


class RestlessPlaceTests(WatchdogTestCase):
    FALL = [(150, 40 + 8 * i, 166, 70 + 8 * i) for i in range(18)]      # the whole water; a splash is a piece of it

    def splashes(self, times, every=2.0, sights=3):
        """Water that falls at one place again and again, seen now above and now below, gone before it proves anything."""
        rng = np.random.default_rng(3)
        street = scene()
        for turn in range(times):
            for index in range(int(every * FPS)):
                boxes = [self.FALL[turn * 2 % 15 + index]] if index < sights else []
                picture = street.copy()
                for x1, y1, x2, y2 in boxes:
                    picture[y1:y2, x1:x2] = rng.integers(90, 255, (y2 - y1, x2 - x1, 3), np.uint8)
                yield picture, boxes

    def fall(self, sights=6):
        """A splash that is seen long enough to prove a motion."""
        street = scene()
        for box in self.FALL[6:6 + sights]:
            x1, y1, x2, y2 = box
            picture = street.copy()
            picture[y1:y2, x1:x2] = np.random.default_rng(y1).integers(90, 255, (y2 - y1, x2 - x1, 3), np.uint8)
            yield picture, [box]
        yield from [(street, [])] * 30

    def test_water_that_falls_where_it_always_falls_does_not_alert(self):
        before = list(self.splashes(24))
        frames = before + list(self.fall())
        for name, tracker in trackers():
            with self.subTest(tracker=name, second_look='off'):
                self.assertEqual(first_alert(tracker, frames)[1], 'motion')
        for name, tracker in trackers():
            with self.subTest(tracker=name, second_look='on'):
                self.assertEqual(first_alert(tracker, frames, asks_the_place()), (None, None))

    def test_who_goes_three_times_the_way_alerts_even_there(self):
        frames = list(self.splashes(24)) + list(self.fall(sights=12))
        for name, tracker in trackers():
            with self.subTest(tracker=name):
                seconds, reason = first_alert(tracker, frames, asks_the_place())
                self.assertEqual(reason, 'motion')
                self.assertLess(seconds, 48 + 12 / FPS)

    def test_the_same_fall_at_a_calm_place_alerts_at_once(self):
        frames = list(self.fall())
        for (name, plain), (_, asked) in zip(trackers(), trackers()):
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(asked, frames, asks_the_place()), first_alert(plain, frames))

    def test_somebody_who_comes_from_elsewhere_and_passes_the_water_alerts_as_early_as_before(self):
        street = scene()
        before = list(self.splashes(24))
        passing = [(person(street, box), [box]) for box in walking(start=90.0, speed=60.0, y=(60, 130))]
        for (name, plain), (_, asked) in zip(trackers(), trackers()):
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(asked, before + passing, asks_the_place()), first_alert(plain, before + passing))

    def test_what_was_only_held_back_does_not_make_a_place_restless(self):
        """A doubt must not feed the next one."""
        street = scene()
        patches = [(street, [])] * 8
        for _ in range(12):                                       # patches of sun that prove a motion and are kept back
            patches += [(street, [box]) for box in dissolving()] + [(street, [])] * 20
        x1, y1, x2, y2 = patches[8][1][0]
        passing = [(person(street, box), [box]) for box in walking(start=x1 + 4.0, speed=60.0, seconds=1.0, y=(y1, y2))]
        for (name, plain), (_, asked) in zip(trackers(large_object_min_pct=0.0), trackers(large_object_min_pct=0.0)):
            with self.subTest(tracker=name):
                look = asks_the_place()
                self.assertEqual(first_alert(asked, patches, look), (None, None))
                later = first_alert(asked, passing, look, start=10.0 + len(patches) / FPS)
                self.assertEqual(later, first_alert(plain, passing))

    def test_somebody_larger_than_a_splash_alerts_there_as_early_as_before(self):
        street, before = scene(), []
        for turn in range(12):                                    # clouds: large blobs that come and go at one place
            before += [(street, [(120, 20 + turn, 280, 180 + turn)])] * 3 + [(street, [])] * 20
        near = [(person(street, box), [box]) for box in ((140 + 2 * i, 40, 180 + 2 * i, 160) for i in range(40))]
        for (name, plain), (_, asked) in zip(trackers(large_object_min_pct=0.0), trackers(large_object_min_pct=0.0)):
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(asked, before + near, asks_the_place()), first_alert(plain, before + near))

    def test_the_place_is_calm_again_after_some_minutes(self):
        street = scene()
        frames = list(self.splashes(24)) + [(street, [])] * int(240 * FPS) + list(self.fall())
        for (name, plain), (_, asked) in zip(trackers(), trackers()):
            with self.subTest(tracker=name):
                self.assertEqual(first_alert(asked, frames, asks_the_place()), first_alert(plain, frames))


class OldProofTests(WatchdogTestCase):
    """A raw track keeps its proof as long as it lives, also when what has earned it is gone."""

    def alerts(self, steps, asked=True, reasons=None):
        """Ids that alert, for [(picture, {raw track: box, None while it coasts})]; every track has its proof after 10 sights."""
        look = SecondLook()
        memory = ObjectMemory(MotionConfirmer(frame_size=(WIDTH, HEIGHT)), memory_s=3.0)
        memory.confirmer.second_look = look if asked else None
        raws, found = {}, []
        for index, (picture, boxes) in enumerate(steps):
            now = 10.0 + index / FPS
            look.see(picture, mask_of([box for box in boxes.values() if box is not None]), now, scene().astype(np.float32))
            states = []
            for number, box in boxes.items():
                raw = raws.setdefault(number, Raw(number))
                reason = (reasons or {}).get(number, 'motion')
                states.append(raw.state(now, box, len(raw.times) >= (10 if reason == 'motion' else 2), reason))
            memory.update(states, now, FPS)
            found += [d['id'] for d in memory.alert_details if d['new'] and d['confirmed']]
        return found

    def walks_out(self):
        """Somebody leaves the picture on the right; their track lives on without a box."""
        street = scene()
        boxes = [(180 + 6 * i, 90, 210 + 6 * i, 160) for i in range(24)]
        return [(person(street, box), {1: box}) for box in boxes if box[0] < WIDTH - 6] + [(street, {1: None})] * 7

    def test_a_track_that_hops_to_a_leaf_does_not_take_the_proof_along(self):
        rng, leaf, stirs = np.random.default_rng(5), (60, 100, 76, 116), []
        for _ in range(5):
            picture = scene()
            picture[100:116, 60:76] = rng.integers(60, 190, (16, 16, 3), np.uint8)
            stirs.append((picture, {1: leaf}))
        self.assertEqual(len(self.alerts(self.walks_out() + stirs, asked=False)), 2)
        self.assertEqual(len(self.alerts(self.walks_out() + stirs)), 1)

    def test_a_track_that_hops_to_a_slow_car_far_away_alerts_within_half_a_second(self):
        """What stays at the new place is believed: a leaf is gone after a few pictures."""
        rng, street, car = np.random.default_rng(6), scene(), (60, 100, 76, 116)
        slow = []
        for index in range(12):
            picture = street.copy()
            picture[100:116, 60:76] = rng.integers(0, 255, (16, 16, 3), np.uint8)
            slow.append((picture, {1: car}))
        out = self.walks_out()
        self.assertEqual(len(self.alerts(out + slow[:5])), 1)
        self.assertEqual(len(self.alerts(out + slow)), 2)

    def test_a_track_that_hops_to_somebody_who_walks_alerts(self):
        street = scene()
        walker = [(person(street, box), {1: box}) for box in ((40 + 3 * i, 90, 64 + 3 * i, 150) for i in range(20))]
        self.assertEqual(len(self.alerts(self.walks_out() + walker)), 2)

    def test_a_large_one_that_stands_where_somebody_was_lost_alerts(self):
        """Its picture stands still because it stands, its proof is its size (S14 H)."""
        street, first, second = scene(), (130, 65, 190, 115), (137, 65, 199, 115)
        steps = [(person(street, first), {1: first})] * 20 + [(street, {})] * 8 + [(person(street, second), {2: second})] * 60
        for asked in (False, True):
            self.assertEqual(len(self.alerts(steps, asked, {2: 'large'})), 2, asked)

    def test_a_thin_one_who_runs_does_not_hop(self):
        """12 px wide and 15 px from picture to picture: no two boxes touch, and it is one way."""
        street, steps = scene(), []
        for index in range(18):
            group = index if index < 11 else 22 - index                              # the other one turns back
            body = (5 + 15 * group, 60, 65 + 15 * group, 160)
            thin = (30 + 15 * index, 90, 42 + 15 * index, 150)
            steps.append((person(person(street, body), thin), {1: body, 2: thin}))
        for asked in (False, True):
            self.assertEqual(len(self.alerts(steps, asked)), 2, asked)

    def beside(self, later):
        """Somebody comes, stands and goes on; the model shows an old patch beside them as a piece of them, and later alone."""
        street = scene()
        box = lambda i: (20 + 4 * i, 60, 110 + 4 * i, 160)                                               # noqa: E731
        drawn = lambda i: person(street, (60 + 4 * i, 60, 110 + 4 * i, 160))                            # noqa: E731
        patch_ = lambda i: (24 + 4 * i, 70, 54 + 4 * i, 110)                                             # noqa: E731
        steps = [(drawn(i), {1: box(i), 2: patch_(i)}) for i in list(range(20)) + [20] * 40]
        for index in range(25):
            body = (140 + 3 * index, 60, 190 + 3 * index, 160)
            picture, other = later(person(street, body), patch_(20), index)
            steps.append((picture, {1: body, 2: other}))
        return steps

    def test_a_patch_that_is_left_where_nothing_changes_does_not_alert(self):
        steps = self.beside(lambda picture, box, index: (picture, box))
        self.assertEqual(len(self.alerts(steps, asked=False)), 2)
        self.assertEqual(len(self.alerts(steps)), 1)

    def test_somebody_who_is_left_standing_there_alerts(self):
        steps = self.beside(lambda picture, box, index: (plain(picture, (box[0] - 8, box[1] - 8, box[2] + 8, box[3] + 8)), box))
        self.assertEqual(len(self.alerts(steps)), 2)

    def test_somebody_who_was_taken_for_a_piece_and_goes_the_other_way_alerts(self):
        def second(picture, box, index):
            other = (box[0] - 3 * index, box[1], box[2] - 3 * index, box[3])
            return person(picture, other), other
        self.assertEqual(len(self.alerts(self.beside(second))), 2)


class SettingsTests(WatchdogTestCase):
    KEYS = ('second_look_enabled', 'second_look_still', 'second_look_restless')

    def test_on_by_day_off_by_night_and_the_restless_place_is_not_asked(self):
        self.assertEqual([app.DEFAULT_SETTINGS[key] for key in self.KEYS], [True, 2.5, 0.0])
        for name in ('subsense_day', 'gsoc_day', 'subsense_night', 'gsoc_night'):
            preset = json.loads((Path(app.__file__).parent / 'presets' / (name + '.json')).read_text(encoding='utf-8'))
            self.assertEqual([preset[key] for key in self.KEYS], ['day' in name, 2.5, 0.0], name)

    def test_a_switch_and_two_values_in_simple_words_that_do_not_learn_the_scene_anew(self):
        for key in self.KEYS:
            spec = params.PARAM_SPECS[key]
            self.assertTrue(spec.new and spec.guessed, key)
            self.assertNotIn(key, params.model_restart_keys('subsense'))
            self.assertNotIn(key, params.model_restart_keys('gsoc'))
        self.assertEqual([params.PARAM_SPECS[key].group for key in self.KEYS], ['Basic', 'Advanced', 'Advanced'])

    def test_settings_saved_before_get_the_defaults(self):
        old = {key: value for key, value in app.DEFAULT_SETTINGS.items() if key not in self.KEYS}
        processor = BaseProcessor(old)
        self.assertEqual([processor._second_setting(key) for key in self.KEYS], [True, 2.5, 0.0])


class ProgramTests(WatchdogTestCase):
    """The second look behind the shared processor, with blobs by hand, and what the window says about it."""

    def run_processor(self, frames, tracker, empty=None, **settings):
        """[(result of the tracker stage)] as (held, new) for [(picture, boxes)]."""
        processor = BaseProcessor(dict(app.DEFAULT_SETTINGS, tracker_type=tracker, _capture_fps=FPS, **settings))
        processor.detection_enabled, out = True, []
        processor._object_memory()._next_id = 7                    # the program has seen six objects before
        processor._light.background = empty
        for index, (picture, boxes) in enumerate(frames):
            processor._mask = mask_of(boxes)
            processor.blobs[:] = [Mock(minX=b[0], minY=b[1], maxX=b[2], maxY=b[3], area=500, fill=0.8, small=False) for b in boxes]
            *_rest, new = processor._update_tracking(picture, index, Mock(timings={}), 10.0 + index / FPS)
            out.append((list(processor.held_tracks), new))
        return out

    def dissolving_patch(self):
        """A patch of sun the model dissolves from its sides: its box shrinks, the picture stands still."""
        return [(scene(), [])] * 8 + [(scene(), [(100 + 2 * i, 60, 190 - 2 * i, 120)]) for i in range(20)]

    def test_the_processor_knows_the_empty_scene(self):
        boxes = list(dissolving())
        body = plain(scene(), boxes[0])
        for tracker in ('simple', 'ocsort'):
            for stands, alerts in ((body, [[7]]), (scene(), [])):
                with self.subTest(tracker=tracker, alerts=alerts):
                    found = self.run_processor([(scene(), [])] * 8 + [(stands, [box]) for box in boxes],
                                               tracker, empty=scene().astype(np.float32), large_object_min_pct=0.0)
                    self.assertEqual([new for _held, new in found if new], alerts)

    def test_the_processor_asks_and_names_what_it_holds(self):
        for tracker in ('simple', 'ocsort'):
            with self.subTest(tracker=tracker):
                on = self.run_processor(self.dissolving_patch(), tracker)
                off = self.run_processor(self.dissolving_patch(), tracker, second_look_enabled=False)
                self.assertEqual([new for _held, new in on if new], [])
                self.assertEqual([held for held, _new in on if held], [[(7, 'still')]])
                self.assertEqual([new for _held, new in off if new], [[7]])             # the same number it would have got
                self.assertEqual([held for held, _new in off if held], [])

    # (frame, id, box) of every alert and the sum of all box coordinates, by the program before S21 (61e0b12), MOG2
    BEFORE = {
        ('walks', 'simple'): ([(52, 1, (47, 89, 73, 151))], 30104),
        ('walks', 'ocsort'): ([(52, 1, (47, 89, 73, 151))], 30104),
        ('leaves', 'simple'): ([(67, 1, (148, 58, 253, 162))], 11728),
        ('leaves', 'ocsort'): ([(67, 1, (148, 58, 253, 162)), (78, 3, (166, 58, 212, 162))], 12096),
        ('water', 'simple'): ([(48 + 30 * i, 1 + i, (148, 62, 172, 100)) for i in range(5)], 15655),
        ('water', 'ocsort'): ([(48 + 30 * i, 1 + i, (148, 62, 172, 100)) for i in range(5)], 15655),
    }

    @staticmethod
    def clips():
        """Somebody who walks by, one who stood there from the beginning and leaves, water that falls every two seconds."""
        street = scene()
        yield 'walks', [street] * 45 + [person(street, (20 + 4 * i, 90, 44 + 4 * i, 150)) for i in range(60)]
        yield 'leaves', ([person(street, (150, 60, 210, 160))] * 60
                         + [person(street, (150 + 6 * i, 60, 210 + 6 * i, 160)) for i in range(18)] + [street] * 45)
        water = []
        for index in range(150):
            picture, step = street.copy(), index % 30
            if step < 9:
                top = 40 + 8 * step
                picture[top:top + 34, 150:170] = np.random.default_rng(top).integers(90, 255, (34, 20, 3), np.uint8)
            water.append(picture)
        yield 'water', [street] * 45 + water

    def test_switched_off_it_is_the_program_as_it_was(self):
        for name, frames in self.clips():
            for tracker in ('simple', 'ocsort'):
                with self.subTest(clip=name, tracker=tracker):
                    eval_events.configure_determinism(True)
                    processor = eval_events.create_processor('mog2', tracker, dict(
                        app.DEFAULT_SETTINGS, tracker_type=tracker, _capture_fps=FPS, second_look_enabled=False))
                    alerts, total = [], 0.0
                    for index, frame in enumerate(frames):
                        result = processor.process_frame(frame.copy(), frame_idx=index, timestamp=10.0 + index / FPS)
                        boxes = [tuple(float(v) for v in box[:4]) for box in result['confirmed_boxes']]
                        total += sum(map(sum, boxes))
                        at = dict(zip(result['confirmed_ids'], boxes))
                        alerts += [(index, int(n), tuple(round(v) for v in at[n])) for n in result['new_tracks']]
                    self.assertEqual((alerts, round(total)), self.BEFORE[name, tracker])

    def test_the_journal_names_a_held_object_at_most_every_five_seconds(self):
        worker = app.CaptureWorker('rtsp', 'rtsp://127.0.0.1/x', '', dict(app.DEFAULT_SETTINGS), 15, None, 'mog2')
        said = []
        worker.objectHeld.connect(said.append)
        with patch.object(app.time, 'monotonic', side_effect=[100.0, 102.0, 104.0, 105.5]):
            worker._note_held({'held': []})
            worker._note_held({'held': [(7, 'still')]})
            worker._note_held({'held': [(8, 'still'), (9, 'restless')]})
            worker._note_held({})
            worker._note_held({'held': [(10, 'still')]})
            worker._note_held({'held': [(11, 'restless')]})
        self.assertEqual(said, ['Притримано об’єкт #7: нічого нового в кадрі',
                                'Притримано об’єкт #11: там постійно щось ворушиться (і ще 3)'])
        self.assertEqual(worker._metrics['held'], 5)


if __name__ == '__main__':
    unittest.main()
