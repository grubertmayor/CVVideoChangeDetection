"""S20: the tools that collect, split, draw and measure the samples of the comparator network."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import cv2
import numpy as np

from motion_confirmer import MotionConfirmer
from tests import WatchdogTestCase
from tools.comparator import alerts, changes, choose_own, collect, dataset, describe, exam, measure, pixels, videos
from tools.comparator import pictures as p
from tools.comparator.decide import HALF, NEVER, TWICE, USUAL, Decider


def scene(box, level=200):
    picture = np.full((214, 320), 90, np.uint8)
    x1, y1, x2, y2 = box
    picture[y1:y2, x1:x2] = level
    return picture


class Crop(WatchdogTestCase):
    def test_square_in_the_middle(self):
        box = (100, 60, 140, 100)                                   # 40 px: the square is 60 px
        place = p.square(box)
        self.assertEqual(place, (90, 50, 60))
        crop = p.cut(scene(box), place)
        self.assertEqual(crop.shape, (60, 60))
        self.assertTrue((crop[10:50, 10:50] == 200).all())
        self.assertEqual(int((crop == 200).sum()), 1600)
        self.assertEqual(int((crop == 90).sum()), 3600 - 1600)
        big = p.scaled(crop)
        self.assertEqual(big.shape, (96, 96))
        self.assertTrue((big[17:79, 17:79] == 200).all())           # 10 / 60 of 96 = 16 px around
        self.assertTrue((big[:14] == 90).all() and (big[:, 82:] == 90).all())

    def test_small_box_gets_24_px(self):
        self.assertEqual(p.square((50, 50, 56, 58)), (41, 42, 24))

    def test_corners_are_filled_with_0_and_not_shifted(self):
        for box, corner in (((0, 0, 40, 40), 'top left'), ((280, 174, 320, 214), 'bottom right')):
            with self.subTest(corner):
                crop = p.cut(scene(box), p.square(box))
                self.assertTrue((crop[10:50, 10:50] == 200).all())  # still in the middle
                beyond = np.s_[:10] if corner == 'top left' else np.s_[50:]
                self.assertTrue((crop[beyond] == 0).all() and (crop[:, beyond] == 0).all())
                self.assertEqual(int((crop == 0).sum()), 3600 - 50 * 50)

    def test_long_box_and_colour(self):
        picture = cv2.merge([scene((20, 100, 220, 120), level) for level in (10, 20, 30)])
        crop = p.cut(picture, p.square((20, 100, 220, 120)))
        self.assertEqual(crop.shape, (300, 300, 3))
        self.assertEqual(crop[150, 150].tolist(), [10, 20, 30])
        self.assertEqual(p.scaled(crop).shape, (96, 96, 3))

    def test_truth_lies_on_the_picture_and_is_unknown_beyond_it(self):
        box = (0, 60, 40, 100)
        truth = np.zeros((214, 320), np.uint8)
        truth[60:100, 0:40] = p.MOVING
        crop, picture = p.truth_crop(truth, p.square(box)), p.scaled(p.cut(scene(box), p.square(box)), exact=True)
        self.assertEqual(set(np.unique(crop)), {0, p.OUTSIDE, p.MOVING})
        self.assertTrue(((crop == p.MOVING) == (picture == 200)).all())
        self.assertTrue(((crop == p.OUTSIDE) == (picture == 0)).all())

    def test_black_border_of_the_background_goes(self):
        background = np.full((50, 60), 120, np.uint8)
        background[:2] = background[-2:] = 0
        background[:, :2] = background[:, -2:] = 0
        self.assertTrue((p.without_border(background) == 120).all())

    def test_a_wide_look_holds_the_usual_one(self):
        picture = cv2.GaussianBlur(np.random.default_rng(3).integers(0, 256, (214, 320)).astype(np.uint8), (0, 0), 3)
        for box in ((100, 60, 140, 100), (0, 0, 64, 40), (290, 180, 320, 214)):
            place = p.square(box)
            wide = p.wide(picture, place)
            self.assertEqual(wide.shape, (192, 192))
            usual = p.scaled(p.cut(picture, place))
            on = p.middle(p.inside(place, picture.shape), 1.5, True)
            deep = cv2.erode(on, np.ones((7, 7), np.uint8), borderValue=0) > 0
            self.assertLess(np.abs(p.middle(wide).astype(float) - usual)[deep].max(), 12)
            self.assertAlmostEqual(float((on > 0).mean()), float((usual > 0).mean()), delta=.03)
            self.assertEqual(p.middle(wide, 3.0).shape, (96, 96))
            white = np.zeros((214, 320), np.uint8)
            white[box[1]:box[3], box[0]:box[2]] = 255
            for wider in (1.5, 2.0, 3.0):                           # the box fills 1 / wider of the look
                ys, xs = np.nonzero(p.middle(p.wide(white, place, True), wider, True))
                longest = max(xs.max() - xs.min(), ys.max() - ys.min()) + 1
                self.assertAlmostEqual(longest, 96 / wider, delta=3)

    def test_a_neighbour_has_no_vote(self):
        box, neighbour = (100, 60, 140, 100), (150, 60, 170, 100)
        mask = np.zeros((214, 320), np.uint8)
        for x1, y1, x2, y2 in (box, neighbour):
            mask[y1:y2, x1:x2] = 255
        place = p.square(box)
        record = {'now': p.wide(mask, place), 'empty': p.wide(mask, place), 'ago': p.wide(mask, place),
                  'mask': p.wide(mask, place, True), 'truth': p.wide(mask, place, True)}
        table = {'square': np.array([place]), 'picture': np.array([mask.shape]), 'box': np.array([box])}
        plain, *changed = describe.copies_of(record, describe.layers_of(table, 0, record), False, 0, 5, {'wider': 2.0})
        shares = describe.cells(plain)
        self.assertGreater((plain['mask'] > 0).mean(), 1.2 * shares[0].mean() / 255)
        self.assertAlmostEqual(shares[0].mean() / 255, .25, delta=.02)    # 1 / 2.0 of the look, both ways
        self.assertGreater(shares[1].mean(), shares[0].mean())            # the truth still shows the neighbour
        for each in changed:
            self.assertLess(describe.cells(each)[0].mean() / 255, .40)

    def test_a_look_from_the_frame_equals_the_stored_one(self):
        rng = np.random.default_rng(3)
        now, empty = (cv2.GaussianBlur(rng.integers(0, 255, (214, 320), np.uint8), (5, 5), 0) for _ in range(2))
        for box in ((100, 60, 140, 100), (0, 150, 60, 214), (300, 5, 320, 25)):
            mask = np.zeros((214, 320), np.uint8)
            mask[box[1]:box[3], box[0]:box[2]] = 255
            place = p.square(box)
            table = {'square': np.array([place]), 'picture': np.array([mask.shape]), 'box': np.array([box])}
            for variant, way in describe.VARIANTS.items():
                cut = (lambda each, exact=False: p.wide(each, place, exact)) if 'wider' in way else (
                    lambda each, exact=False: p.scaled(p.cut(each, place), exact))
                record = {'now': cut(now), 'empty': cut(empty), 'ago': cut(now), 'mask': cut(mask, True), 'truth': cut(mask, True)}
                stored = describe.inputs(variant, table, [record], [0])[0]
                np.testing.assert_array_equal(stored, p.network_input(now, empty, mask, box, way.get('wider')))

    def test_an_own_look_without_surroundings_fits_a_wide_network(self):
        now = np.full((96, 96), 120, np.uint8)
        now[32:64, 40:56] = 200
        look = {'now': now, 'empty': np.full((96, 96), 120, np.uint8), 'mask': np.where(now > 150, 255, 0).astype(np.uint8)}
        plain, wide = exam.own_input(look, 'plain'), exam.own_input(look, 'wide20')
        self.assertEqual((plain.shape, wide.shape), ((3, 96, 96), (3, 96, 96)))
        self.assertAlmostEqual(wide[2].mean() / plain[2].mean(), (1.5 / 2.0) ** 2, delta=.05)    # the same thing, drawn smaller
        self.assertAlmostEqual(float(wide[0].max()), float(plain[0].max()), places=3)
        self.assertEqual(float(np.abs(wide[:, 0]).max()), 0.0)

    def test_stored_pictures_come_back_as_they_were(self):
        picture = np.linspace(-8, 8, 96 * 96, dtype=np.float32).reshape(96, 96)
        back = pixels.unpacked(pixels.packed(picture))
        self.assertLessEqual(np.abs(back - np.clip(picture, -pixels.REACH, pixels.REACH)).max(), .5 / pixels.STEPS + 1e-4)
        self.assertEqual(pixels.unpacked(pixels.packed(np.zeros((2, 2)))).tolist(), [[0, 0], [0, 0]])

    def test_beyond_the_picture_counts_for_nothing(self):
        empty = np.tile(np.array([80, 120], np.uint8), (96, 48))
        now = empty + 20
        on = np.zeros((96, 96), np.uint8)
        on[:40] = 255
        for picture in (empty, now):
            picture[40:] = 0
        after, before = p.normalised(now, empty, on=on)
        self.assertTrue(np.allclose((after - before)[:40], 1.0))    # as if the picture did not end there
        self.assertAlmostEqual(float(before[:40].std()), 1.0, places=5)
        self.assertTrue((after[40:] == 0).all() and (before[40:] == 0).all())

    def test_the_same_two_numbers_for_both_pictures(self):
        empty = np.tile(np.array([80, 120], np.uint8), (96, 48))
        now, before = p.normalised(empty + 20, empty)
        self.assertAlmostEqual(float(before.mean()), 0.0, places=5)
        self.assertAlmostEqual(float(before.std()), 1.0, places=5)
        self.assertTrue(np.allclose(now - before, 1.0))             # a lighter picture stays lighter
        dark = np.full((96, 96), 10, np.uint8)
        self.assertAlmostEqual(float(p.normalised(dark + 4, dark)[0].mean()), 0.5, places=5)     # not blown up


class Answer(WatchdogTestCase):
    box = (100, 60, 140, 100)

    def setUp(self):
        super().setUp()
        self.mask = np.zeros((214, 320), np.uint8)
        self.mask[60:100, 100:140] = 255
        self.truth = np.zeros((214, 320), np.uint8)

    def ask(self):
        return p.answer(self.truth, self.mask, self.box)[0]

    def test_object_noise_shadow_between(self):
        self.assertEqual(self.ask(), p.NOISE)
        self.truth[60:100, 100:140] = p.SHADOW
        self.assertEqual(self.ask(), p.NOISE)
        self.truth[60:100, 100:111] = p.MOVING                      # 27.5 % of the white pixels
        self.assertEqual(self.ask(), p.DOUBT)
        self.truth[60:100, 100:112] = p.MOVING                      # 30 %
        self.assertEqual(self.ask(), p.OBJECT)

    def test_unknown_places(self):
        self.truth[60:100, 100:108] = p.UNKNOWN                     # exactly 20 %
        self.assertEqual(self.ask(), p.NOISE)
        self.truth[60:100, 100:109] = p.OUTSIDE
        self.assertEqual(self.ask(), p.DOUBT)

    def test_seam_around_an_object_is_not_unknown(self):
        self.truth[60:100, 100:140] = p.UNKNOWN
        self.truth[63:97, 103:137] = p.MOVING                       # a seam of 3 px: 28 % of the box
        kind, numbers = p.answer(self.truth, self.mask, self.box)
        self.assertEqual(kind, p.OBJECT)
        self.assertGreater(numbers['unknown_share'], 0.2)
        self.assertEqual(numbers['unknown_far_share'], 0.0)
        self.truth[63:97, 125:137] = p.UNKNOWN                      # a wide unknown place beside it stays unknown
        self.assertEqual(self.ask(), p.DOUBT)

    def test_usable_frames(self):
        self.assertTrue(p.usable(self.truth))
        self.truth[:] = p.UNKNOWN
        self.truth[:50] = p.OUTSIDE
        self.assertFalse(p.usable(self.truth))
        self.assertFalse(p.usable(None))

    def test_somebody_left(self):
        sample = {name: np.full((96, 96), i, np.uint8) for i, name in enumerate((*p.GRAY, *p.COLOUR))}
        made = p.somebody_left(sample)
        for name, source in (('now', 'empty'), ('empty', 'now'), ('ago', 'empty'), ('mask', 'mask'),
                             ('now_colour', 'empty_colour'), ('empty_colour', 'now_colour')):
            self.assertIs(made[name], sample[source], name)


class Split(WatchdogTestCase):
    def test_no_video_in_two_places(self):
        learning, exam = videos.learning_videos(), videos.exam_videos()
        self.assertEqual((len(learning), len(exam)), (36, 9))
        self.assertFalse(set(learning) & set(exam))
        for split in (0, 1, 2):
            folds = videos.folds(split)
            self.assertEqual(sorted(v for each in folds for v in each), sorted(learning))

    def test_the_first_split_stays_as_it_was(self):
        """Every trial was compared on it; a new way of dealing must not move a video under finished networks."""
        self.assertEqual(sorted(videos.folds(0)[0]), [
            'badWeather/blizzard', 'cameraJitter/sidewalk', 'dynamicBackground/fountain01', 'intermittentObjectMotion/streetLight', 'nightVideos/winterStreet', 'shadow/bungalows', 'thermal/lakeSide', 'turbulence/turbulence0'])

    def test_related_places_share_a_fold(self):
        learning = videos.learning_videos()
        for split in (1, 2, 3):
            fold = videos.fold_of(split)
            for group in videos.RELATED:
                self.assertTrue(set(group) <= set(learning))
                self.assertEqual(len({fold[video] for video in group}), 1, (split, group))
            sizes = [len(each) for each in videos.folds(split)]
            self.assertLessEqual(max(sizes) - min(sizes), 2, sizes)

    def test_night_and_categories_are_spread(self):
        related = {video for group in videos.RELATED for video in group}
        for split in (0, 1, 2):
            for group in ([v for v in videos.learning_videos() if videos.is_night(v)],
                          *[[v for v in videos.learning_videos() if v.startswith(name + '/')] for name in
                            (*videos.NEW, 'dynamicBackground', 'shadow', 'badWeather')]):
                if split and related & set(group):
                    continue                                     # there the places that belong together decide
                counts = [sum(v in group for v in each) for each in videos.folds(split)]
                self.assertLessEqual(max(counts) - min(counts), 1, group)
        self.assertNotEqual(videos.folds(0), videos.folds(1))


class Looks(WatchdogTestCase):
    def test_a_look_of_both_kinds_holds_every_picture(self):
        """The exam cuts plain looks after the wide ones were added: each kind has its own order of pictures."""
        frame, gray = np.full((120, 160, 3), 90, np.uint8), np.full((120, 160), 90, np.uint8)
        mask = np.zeros((120, 160), np.uint8)
        mask[40:80, 60:90] = 255
        for wide, kind in ((False, collect.RECORD), (True, collect.WIDE)):
            taker = collect.Taker.__new__(collect.Taker)
            taker.eye = mock.Mock(background=lambda: gray)
            taker.processor = mock.Mock()
            taker.processor._light.background = frame.astype(np.float32)
            taker.index, taker.period, taker.inputs, taker.wide = 20, 1 / 30, [(11, gray), (20, gray + 50)], wide
            _row, record = taker.look((60, 40, 90, 80), frame, mask, None, 0)
            self.assertEqual(record.dtype, kind)
            self.assertEqual((int(record['now'].max()), int(record['empty'].max()), int(record['ago'].max())), (140, 90, 90))
            self.assertTrue((record['truth'] == p.OUTSIDE).all())
            self.assertGreater(int((record['mask'] > 0).sum()), 1000)


    def test_an_object_without_a_pixel_is_not_found(self):
        """Too small for the small ground truth: the background in its box must not stand in for it."""
        taker = collect.Taker.__new__(collect.Taker)
        taker.objects, taker.index, taker.found = {'1': [(10, 10, 14, 14, 'far'), (50, 50, 60, 60, 'near')]}, 0, {}
        truth, mask = np.zeros((100, 100), np.uint8), np.full((100, 100), 255, np.uint8)
        truth[50:60, 50:60] = p.MOVING
        taker.look_for_objects(truth, mask, [(10, 10, 14, 14), (50, 50, 60, 60)])
        seen = {name: (note['frames'], note['in_mask'], note['found']) for name, note in taker.found.items()}
        self.assertEqual(seen, {'far': (1, 0, 0), 'near': (1, 1, 1)})


class Stored(WatchdogTestCase):
    def test_files_made_anew_are_filled_anew(self):
        """Another number of copies empties the files: what was noted as done has to go with them."""
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(describe, 'ROOT', Path(folder)):
            place = describe.files('plain', 'learn')
            opened = describe.open_files('plain', 'learn', 2, 3, False, 'r+')
            opened['cells'][:] = 7
            del opened
            marks = [place / 'done_2_looks_1_1.json', place / 'pixels_2_1_1.json']
            pixels.opened('plain', 'learn', 2, 3, 'r+')
            for mark in marks:
                mark.write_text('[0]')
            self.assertEqual(int(describe.open_files('plain', 'learn', 2, 3, False, 'r+')['cells'].min()), 7)
            pixels.opened('plain', 'learn', 2, 3, 'r+')
            self.assertTrue(all(mark.exists() for mark in marks))       # the same size: a restart goes on
            describe.open_files('plain', 'learn', 2, 5, False, 'r+')
            self.assertEqual([mark.exists() for mark in marks], [False, True])
            pixels.opened('plain', 'learn', 2, 5, 'r+')
            self.assertFalse(marks[1].exists())


class Measuring(WatchdogTestCase):
    def test_outside_the_marked_area_nothing_is_a_false_alert(self):
        """intermittentObjectMotion/streetLight marks a bridge only; the cars on the road beside it are no false alerts."""
        from tools import track_real
        gt = {'events': [], 'objects': {}, 'dontcare': {}, 'eval_first': 1, 'eval_last': 20, 'size': [320, 240], 'video': 'x', 'step': 1, 'fps': 30.0}
        with tempfile.TemporaryDirectory() as folder:
            folder, name = Path(folder), 'intermittentObjectMotion_streetLight'
            (folder / (name + '.gt.json')).write_text(json.dumps(gt), encoding='utf-8')
            area = np.zeros((240, 320), np.uint8)
            area[:, 200:] = 255
            cv2.imwrite(str(folder / (name + '.roi.png')), area)
            with mock.patch.object(alerts.collect, 'clip_of', return_value=(folder / (name + '.mp4'), gt)), \
                    mock.patch.object(track_real, 'CLIPS', folder):
                row, _folder = alerts.row_of('intermittentObjectMotion/streetLight')
                steps = [(9, [(10, 10, 40, 40), (250, 10, 290, 40)], [1, 2], [1, 2])]
                self.assertEqual(track_real.score(row, steps, (320, 240))['false'], 1)

    def test_a_clip_gets_the_network_that_did_not_learn_from_it(self):
        table = {'video': np.array(['a/x', 'a/x', 'b/y', 'c/z'])}
        with tempfile.TemporaryDirectory() as folder:
            np.savez(Path(folder) / 'fold0.npz', unseen=np.array([0, 1]))
            np.savez(Path(folder) / 'fold3.npz', unseen=np.array([2]))
            self.assertEqual(alerts.unseen_by(Path(folder), table), {'a/x': 0, 'b/y': 3})

    def test_threshold_of_the_other_folds(self):
        scores = np.r_[np.arange(100.) + 50, np.arange(100.)]          # the second fold scores lower
        keep, fold = np.ones(200, bool), np.repeat((0, 1), 100)
        limits = measure.crossed(scores, keep, fold)
        self.assertEqual(limits[0], measure.lower_threshold(scores[100:]))
        self.assertEqual(limits[199], measure.lower_threshold(scores[:100]))


class Drawing(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.empty = np.random.default_rng(1).integers(60, 200, (96, 96)).astype(np.uint8)

    def test_made_samples_hold_what_they_say(self):
        for size in (96, 192):
            empty = np.random.default_rng(1).integers(60, 200, (size, size)).astype(np.uint8)
            for kind in (*changes.OBJECT_KINDS[1:], *changes.NOISE_KINDS):
                for seed in range(6):
                    with self.subTest(kind=kind, seed=seed, size=size):
                        out = changes.made(kind, empty, 90, np.random.default_rng(seed), foreign=np.full((size, size), 20, np.uint8))
                        self.assertEqual({v.shape for v in out.values()}, {(size, size)})
                        white, moving = out['mask'] > 0, out['truth'] == p.MOVING
                        self.assertTrue(40 < white.sum() < 64 * 72)
                        difference = np.abs(out['now'].astype(float) - out['empty'])
                        inside, beside = float(difference[white].mean()), float(difference[:8].mean())
                        if kind in changes.OBJECT_KINDS:
                            self.assertGreater(moving[white].mean(), .9)
                        else:
                            self.assertFalse(moving.any())
                        if kind == 'part':                          # the mask caught a piece of a larger thing
                            self.assertGreater(moving.sum(), 1.2 * white.sum())
                        elif kind in changes.OBJECT_KINDS:
                            self.assertFalse(moving[~white].any())
                        if kind == 'ripple':                        # the surroundings differ as much as the place itself
                            self.assertGreater(beside, inside / 3)
                        elif kind != 'part':
                            self.assertGreater(inside, beside + 2)

    def test_no_shape_is_empty(self):
        rng = np.random.default_rng(5)
        smallest = min(int((changes.free_shape(rng, long=number % 2 == 0) > .5).sum()) for number in range(800))
        self.assertGreaterEqual(smallest, changes.SMALLEST_SHAPE)

    def test_beyond_the_picture_nothing_is_drawn(self):
        self.empty[:, :30] = 0
        out = changes.made('shape', self.empty, 40, np.random.default_rng(2), foreign=np.full((96, 96), 200, np.uint8))
        self.assertTrue((out['now'][:, :30] == 0).all() and (out['mask'][:, :30] == 0).all())
        self.assertTrue((out['truth'][:, :30] == p.OUTSIDE).all())

    def test_a_changed_copy_moves_everything_together(self):
        box = np.zeros((96, 96), np.uint8)
        box[30:70, 40:60] = 255
        now = np.where(box > 0, 230, 90).astype(np.uint8)
        sample = {'now': now, 'ago': now, 'empty': np.full((96, 96), 90, np.uint8), 'mask': box, 'truth': box}
        for seed in range(20):
            out = changes.changed(sample, np.random.default_rng(seed))
            difference = np.abs(out['now'].astype(float) - out['empty'])
            truth = out['truth'] == p.MOVING
            self.assertGreater(difference[truth].mean(), 2 * difference[~truth].mean(), seed)
            self.assertTrue(out['mask'].any())

    def test_every_video_and_every_track_has_the_same_chance(self):
        rows = [('a', 't{}'.format(i % 2), 1) for i in range(200)] + [('b', 'u0', 1), ('a', 'n0', 0), ('b', 'n1', 0)]
        table = {'video': np.array([r[0] for r in rows]), 'track': np.array([r[1] for r in rows]),
                 'answer': np.array([r[2] for r in rows])}
        from tools.comparator.draw import Drawer
        picks = Drawer(table, ['a', 'b'], 1).take(4000, np.random.default_rng(0))
        self.assertTrue((table['answer'][picks] == 1).all())
        self.assertAlmostEqual(float((table['video'][picks] == 'b').mean()), 0.5, delta=.04)
        self.assertAlmostEqual(float((table['track'][picks] == 't0').mean()), 0.25, delta=.04)
        only = Drawer(table, ['a'], 1).take(50, np.random.default_rng(0))
        self.assertEqual(set(table['video'][only]), {'a'})


class Numbers(WatchdogTestCase):
    @staticmethod
    def table(tracks):
        """tracks: [(name, video, [(sight, answer, share of object, whole), ...])]"""
        rows = [(name, video, *look) for name, video, looks in tracks for look in looks]
        count = len(rows)
        return {'track': np.array([r[0] for r in rows]), 'video': np.array([r[1] for r in rows]),
                'sight': np.array([r[2] for r in rows]), 'answer': np.array([r[3] for r in rows]),
                'object_share': np.array([r[4] for r in rows], float), 'whole': np.array([r[5] for r in rows], float),
                'night': np.zeros(count, bool), 'model': np.array(['gsoc'] * count), 'level': np.array(['preset'] * count),
                'box': np.tile([0, 0, 20, 30], (count, 1)), 'hits': np.full(count, 9), 'share': np.full(count, .01),
                'alerted': np.zeros(count, bool)}

    def test_what_must_be_kept(self):
        table = self.table([
            ('object', 'a', [(0, 1, .5, 1), (2, 1, .5, 1)]),
            ('merged', 'a', [(0, -1, .06, 1), (2, -1, .06, 1)]),    # a small person in a large glow
            ('scrap', 'a', [(0, -1, .06, .1), (2, -1, .06, .1)]),   # the edge of somebody who passes: judged by nobody
            ('later', 'a', [(0, 0, 0, 0), (9, 1, .5, 1)]),          # begins as noise
            ('noise', 'a', [(0, 0, 0, 0), (2, 0, 0, 0)])])
        found = {t['name']: t for t in dataset.tracks(table)}
        self.assertEqual([n for n in found if found[n]['keep']], ['merged', 'object'])
        self.assertEqual([n for n in found if found[n]['noise']], ['noise'])

    def test_tracks_of_folds_that_are_not_learned_yet_do_not_count(self):
        found = [{'looks': [n], 'early': [n], 'keep': n % 2 == 0, 'noise': n % 2 == 1} for n in range(6)]
        scores = np.array([1, -1, 2, -2, np.nan, np.nan], np.float32)
        self.assertEqual([t['looks'][0] for t in measure.judged(found, scores)], [0, 1, 2, 3])

    def test_threshold_keeps_99_of_100(self):
        keep, noise = np.arange(1000, dtype=float), np.linspace(-500, 500, 1001)
        limit = measure.lower_threshold(keep)
        self.assertGreaterEqual((keep >= limit).mean(), .99)
        self.assertEqual(limit, 10.0)
        self.assertAlmostEqual(measure.away(noise, limit), .51, places=2)
        upper = measure.upper_threshold(np.r_[np.full(95, 5.), np.full(5, 1.)], np.r_[np.full(5, 5.), np.full(50, 0.)])
        self.assertEqual(upper, 1.0)


class Rule(WatchdogTestCase):
    """The rule between the tracker and the motion proof."""
    picture = (320, 240)

    @staticmethod
    def state(number=1, box=(100, 100, 120, 140), **more):
        return dict({'id': number, 'box': box, 'coasting': False, 'confirmed': False}, **more)

    def test_which_sights_are_looked_at(self):
        decider = Decider(0.0)
        looked = []
        for sight in range(1, 60):
            for state in decider.looks([self.state()], self.picture, 20.0 + sight / 15):
                looked.append(sight)
                decider.add(state['id'], 1.0)
        self.assertEqual(looked, [1, 3, 5, 10, 15, 20, 25, 30])

    def test_nobody_is_judged_too_early_too_large_or_after_the_alert(self):
        decider = Decider(0.0)
        self.assertEqual(decider.looks([self.state()], self.picture, 9.9), [])
        large = (0, 0, 64, 60)                                      # 5 % of the picture
        self.assertEqual(decider.looks([self.state(2, large), self.state(3, confirmed=True), self.state(4, coasting=True)],
                                       self.picture, 20.0), [])
        decider.add(2, -5.0)
        self.assertEqual(decider.way(2, large, self.picture), USUAL)
        decider.reset(30.0)
        self.assertEqual(decider.looks([self.state()], self.picture, 39.0), [])
        self.assertIsNone(decider.score(2))

    def test_new_tracks_first_and_three_in_a_frame(self):
        decider = Decider(0.0)
        for _ in range(4):
            decider.looks([self.state(1)], self.picture, 20.0)
        found = decider.looks([self.state(n) for n in range(1, 7)], self.picture, 20.1)
        self.assertEqual([state['id'] for state in found], [2, 3, 4])

    def test_the_median_of_the_last_three_decides(self):
        decider = Decider(-1.0, 2.0, NEVER, HALF)
        box = self.state()['box']
        self.assertEqual(decider.way(1, box, self.picture), USUAL)   # not looked at yet
        for score, way in ((-3, NEVER), (-3, NEVER), (0, NEVER), (0, USUAL), (3, USUAL), (3, HALF), (-9, HALF), (-9, NEVER)):
            decider.add(1, score)
            self.assertEqual(decider.way(1, box, self.picture), way)

    def test_twice_the_way_and_nothing_else(self):
        times = [i / 15 for i in range(16)]

        def judged(speed, share):
            confirmer = MotionConfirmer(fps=15, frame_size=self.picture)
            boxes = [(50 + speed * t, 100, 70 + speed * t, 140) for t in times]
            with alerts.way_of_proof(confirmer, share):
                found = confirmer.judge(boxes, times, 0.0)['confirmed']
            self.assertEqual(confirmer._motion, MotionConfirmer(fps=15, frame_size=self.picture)._motion)
            return found

        self.assertEqual([judged(16, share) for share in (HALF, USUAL, TWICE)], [True, True, False])    # 0.4 bodies in 1 s
        self.assertEqual([judged(8, share) for share in (HALF, USUAL, TWICE)], [True, False, False])
        self.assertTrue(judged(60, TWICE))


class Sorting(WatchdogTestCase):
    @staticmethod
    def row(frame, box, video='own/street-1'):
        return {'video': video, 'frame': frame, 'box': box}

    def test_the_words_of_the_program_are_no_looks(self):
        for box in ([253, 227, 318, 257], [193, 2, 318, 28], [194, 2, 318, 257]):
            self.assertTrue(choose_own.on_the_plate(self.row(1, box)), box)
            self.assertFalse(choose_own.on_the_plate(self.row(1, box, 'own/sample-1')), box)
        for box in ([238, 173, 275, 205], [7, 170, 16, 179], [120, 5, 180, 60]):
            self.assertFalse(choose_own.on_the_plate(self.row(1, box)), box)

    def test_what_another_model_saw_at_the_same_time_is_asked_once(self):
        rows = [self.row(100, [10, 10, 30, 30]), self.row(104, [12, 10, 32, 30]), self.row(100, [60, 10, 80, 30]),
                self.row(130, [10, 10, 30, 30]), self.row(100, [10, 10, 30, 30], 'own/street-2')]
        self.assertEqual(choose_own.the_same(rows, 0).tolist(), [True, True, False, False, False])
        order = choose_own.farthest_first(np.arange(5, dtype=np.float32)[:, None], list('abcde'),
                                          same=lambda pick: choose_own.the_same(rows, pick))
        self.assertEqual(len(order), 4)
        self.assertEqual(len({0, 1} & set(order)), 1)

    def test_most_different_first_and_three_of_a_track(self):
        rng = np.random.default_rng(3)
        groups = np.repeat(np.eye(4, 30, dtype=np.float32) * 10, 50, axis=0) + rng.normal(0, .01, (200, 30)).astype(np.float32)
        tracks = ['t{}'.format(i // 25) for i in range(200)]
        order = choose_own.farthest_first(groups, tracks, limit=20)
        self.assertEqual(sorted(i // 50 for i in order[:4]), [0, 1, 2, 3])
        self.assertEqual(len(order), 20)
        self.assertLessEqual(max(sum(tracks[i] == t for i in order) for t in set(tracks)), 3)

    def test_keys_save_at_once_and_the_next_start_goes_on(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from tools.comparator import sort_window
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            gray, colour = np.zeros((5, 96, 96), np.uint8), np.zeros((5, 96, 96, 3), np.uint8)
            np.savez_compressed(folder / 'looks.npz', mask=gray, ago=gray, now_colour=colour, empty_colour=colour)

            def saved():
                return json.loads((folder / 'answers.json').read_text(encoding='utf-8'))

            window = sort_window.SortWindow(folder)
            window.show()
            for key, expected in ((Qt.Key.Key_1, {'0': 1}), (Qt.Key.Key_0, {'0': 1, '1': 0}),
                                  (Qt.Key.Key_Space, {'0': 1, '1': 0, '2': 'skip'})):
                QTest.keyClick(window, key)
                self.assertEqual(saved(), expected)
            window.close()
            again = sort_window.SortWindow(folder)
            self.assertEqual(again.number, 3)
            self.assertIn('2 з 5', again.head.text())
            QTest.keyClick(again, Qt.Key.Key_Backspace)
            self.assertEqual(again.number, 2)
            for _ in range(3):
                QTest.keyClick(again, Qt.Key.Key_1)
            self.assertIsNone(again.number)
            QTest.keyClick(again, Qt.Key.Key_1)                     # after the end nothing happens
            self.assertEqual(saved(), {'0': 1, '1': 0, '2': 1, '3': 1, '4': 1})
            again.close()
        app.processEvents()


if __name__ == '__main__':
    unittest.main()
