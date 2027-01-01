"""S16 S: small people far away: a small blob that stands alone is let in, its track needs a stricter proof."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np

import params
from app import DEFAULT_SETTINGS
from tests import WatchdogTestCase

FPS, WIDTH, HEIGHT = 16.0, 320, 240
KEY = 'small_object_px'
ROOT = Path(__file__).resolve().parents[1]
EMPTY = 40                                     # frames before anything comes: the warm-up is over


def _street(width, height):
    rng = np.random.default_rng(7)
    grass = rng.uniform(70, 170, (height // 4, width // 4, 3)).astype(np.float32)
    return cv2.resize(grass, (width, height), interpolation=cv2.INTER_CUBIC).clip(60, 180).astype(np.uint8)


def run(boxes_per_frame, algorithm='gsoc', tracker='simple', size=(WIDTH, HEIGHT), **settings):
    """The whole detector behind the model: the mask is what is drawn. Returns (new ids with the frame, blobs per frame)."""
    from tools import eval_events
    from tools.opt import replay
    values = params.sanitize_settings({**DEFAULT_SETTINGS, 'tracker_type': tracker, 'gsoc_warmup_frames': 20, 'warmup_frames': 20,
                                       'corruption_filter_enabled': False, **settings})
    values['_capture_fps'] = FPS
    street = _street(*size)
    frames, masks = [], []
    for boxes in [()] * EMPTY + list(boxes_per_frame):
        frame, mask = street.copy(), np.zeros(size[::-1], np.uint8)
        for x1, y1, x2, y2 in boxes:
            part = np.s_[int(round(y1)):int(round(y2)), int(round(x1)):int(round(x2))]
            frame[part], mask[part] = (30, 25, 35), 255
        frames.append(frame)
        masks.append(mask)
    alerts, blobs = [], []
    with replay.replaying(algorithm, masks):
        processor = eval_events.create_processor(algorithm, tracker, values)
        for index, frame in enumerate(frames):
            result = processor.process_frame(frame, frame_idx=index, timestamp=index / FPS)
            alerts += [(index - EMPTY, number) for number in result['new_tracks']]
            blobs.append([(b.minX, b.minY, b.maxX, b.maxY) for b in processor.blobs])
    return alerts, blobs[EMPTY:]


def walk(bodies_per_s, seconds, width=5, height=12, back=None):
    """A person ``height`` px high goes to the right; ``back``: turns round every so many seconds."""
    out = []
    for index in range(int(seconds * FPS)):
        at = index / FPS
        if back:
            at = abs((at + back) % (2 * back) - back)
        x = 60 + at * bodies_per_s * height
        out.append([(x, 120, x + width, 120 + height)])
    return out


class BlobTests(WatchdogTestCase):
    def seen(self, *boxes, **settings):
        _alerts, blobs = run([list(boxes)] * 6, **settings)
        return blobs[-1]

    def test_a_small_blob_that_stands_alone_is_let_in(self):
        person = (60, 120, 65, 132)                               # 60 px, below the 80 px of «Мінімальна площа»
        self.assertEqual(self.seen(person), [person])
        self.assertEqual(self.seen(person, **{KEY: 0}), [])

    def test_the_old_way_is_unchanged(self):
        large, second = (200, 60, 220, 100), (100, 150, 110, 160)
        self.assertEqual(self.seen(large, second), self.seen(large, second, **{KEY: 0}))
        self.assertEqual(len(self.seen(large, second)), 2)

    def test_not_next_to_something_larger_nor_a_speck(self):
        large = (200, 60, 220, 100)
        self.assertEqual(self.seen(large, (226, 106, 231, 118), blob_merge_distance=8), [large])      # a scrap of it
        self.assertEqual(len(self.seen(large, (240, 108, 245, 120), blob_merge_distance=8)), 2)
        self.assertEqual(self.seen((60, 120, 64, 125)), [])                                           # 20 px

    def test_a_scattered_blob_with_a_large_box_is_no_person(self):
        pieces = (60, 100, 65, 105), (72, 108, 77, 113)                              # 50 px in a box of 17 x 13
        self.assertEqual(self.seen(*pieces, blob_merge_distance=16), [])

    def test_only_one_at_a_time_more_are_leaves_or_water(self):
        one, other = (60, 120, 65, 132), (200, 60, 205, 72)
        _alerts, blobs = run([[one]] * 4 + [[one, other]] * 2 + [[one]] * 64)
        self.assertEqual(blobs[3], [one])
        self.assertEqual(blobs[5], [])
        after = blobs.index([one], 6)
        self.assertAlmostEqual((after - 5) / FPS, 2.0, delta=0.15)                 # it is let in again after 2 s of calm
        self.assertEqual(blobs[-1], [one])

    def test_the_areas_belong_to_320_px(self):
        person = (120, 240, 125, 252)                                                # 60 px of 640 = 15 px of 320
        self.assertEqual(self.seen(person, size=(640, 480), min_area_px=400), [])
        larger = (120, 240, 130, 264)
        self.assertEqual(self.seen(larger, size=(640, 480), min_area_px=400), [larger])

    def test_nothing_changes_where_the_old_limit_is_lower_already(self):
        speck = (60, 120, 63, 125)
        for limit in (10, 25):
            self.assertEqual(self.seen(speck, min_area_px=limit), self.seen(speck, min_area_px=limit, **{KEY: 0}))


class ProofTests(WatchdogTestCase):
    def test_a_small_person_who_walks_is_found_by_both_trackers(self):
        for tracker in ('simple', 'ocsort'):
            for algorithm in ('subsense', 'gsoc'):
                with self.subTest(tracker=tracker, algorithm=algorithm):
                    alerts, _ = run(walk(1.0, 5.0), algorithm, tracker)
                    self.assertEqual(len(alerts), 1)
                    self.assertLessEqual(alerts[0][0] / FPS, 1.6)
                    self.assertEqual(run(walk(1.0, 5.0), algorithm, tracker, **{KEY: 0})[0], [])

    def test_a_small_one_has_to_go_further_than_a_larger_one(self):
        """0.6 body lengths in 1.2 s, then it stands: enough for the usual proof, not for the stricter one."""
        for tracker in ('simple', 'ocsort'):
            for height, width, alerts in ((12, 5, 0), (20, 8, 1)):
                with self.subTest(tracker=tracker, height=height):
                    way = walk(0.5, 1.2, width, height)
                    self.assertEqual(len(run(way + [way[-1]] * 40, tracker=tracker)[0]), alerts)

    def test_swaying_and_growing_scraps_stay_silent(self):
        growing = [[(100, 120 - 0.25 * i, 105, 124)] for i in range(40)]
        for tracker in ('simple', 'ocsort'):
            with self.subTest(tracker=tracker):
                self.assertEqual(run(walk(1.5, 8.0, back=0.5), tracker=tracker)[0], [])
                self.assertEqual(run(growing, tracker=tracker)[0], [])

    def test_a_track_that_has_grown_up_is_judged_as_ever(self):
        """Small for a second without a step, then the whole person comes out and walks slowly."""
        small, person = [[(60, 120, 65, 130)]] * 16, walk(0.4, 3.0, 8, 24)
        way = small + person
        alone = run(person, **{KEY: 0})[0]
        after = run(way)[0]
        self.assertEqual((len(alone), len(after)), (1, 1))
        self.assertLessEqual(after[0][0] - 16, alone[0][0] + 12)


    def test_one_that_has_alerted_keeps_its_blob_among_leaves(self):
        """A second small blob every second and a half for 8 s: the person is still one object with one alert."""
        way = walk(1.0, 12.0, width=6)                     # 5 px are 4 in some frames, and the opening takes them
        for start in range(48, 48 + 8 * 16, 24):
            for index in range(start, start + 3):
                way[index] = way[index] + [(250, 40, 255, 52)]
        for tracker in ('simple', 'ocsort'):
            with self.subTest(tracker=tracker):
                alerts, blobs = run(way, tracker=tracker)
                self.assertEqual(len(alerts), 1)
                self.assertTrue(all(blobs[60:]))
                self.assertFalse(any((250, 40, 255, 52) in seen for seen in blobs))       # the leaf is not let in


class SettingTests(WatchdogTestCase):
    def test_the_setting(self):
        spec = params.PARAM_SPECS[KEY]
        self.assertEqual((spec.default, spec.type, spec.min), (25, 'int', 0))
        self.assertEqual(spec.section, params.PIPELINE_ORDER[8])
        self.assertTrue(spec.new)
        self.assertEqual(spec.group, 'Basic')
        self.assertIn('12', spec.tooltip)                          # below 12 px nothing is promised
        self.assertNotIn(KEY, params.model_restart_keys('subsense'))

    def test_on_by_day_off_by_night(self):
        for name, value in (('subsense_day', 25), ('gsoc_day', 25), ('subsense_night', 0), ('gsoc_night', 0)):
            preset = json.loads((ROOT / 'presets' / (name + '.json')).read_text(encoding='utf-8'))
            self.assertEqual(preset[KEY], value, name)

    def test_values_saved_from_a_night_preset_before_the_rules_existed_leave_them_off(self):
        new = {KEY: 0, 'light_switch_guard_enabled': False, 'second_look_enabled': False}            # the last one: S21
        for name in ('subsense_night', 'gsoc_night', 'subsense_day', 'gsoc_day'):
            with self.subTest(name=name):
                old = json.loads((ROOT / 'presets' / (name + '.json')).read_text(encoding='utf-8'))
                old = {key: str(value) for key, value in old.items() if key != 'meta' and key not in new}      # as QSettings gives them
                done = params.migrate_night_settings(old)
                self.assertEqual({key: value for key, value in done.items() if key in new}, new if 'night' in name else {})
                self.assertEqual({key: value for key, value in done.items() if key not in new}, old)
                self.assertEqual(params.migrate_night_settings(dict(old, **{KEY: 30}))[KEY], 30)               # his own stays
        self.assertEqual(params.migrate_night_settings({}), {})
        before = json.loads((ROOT / 'presets' / 'pre_optimization.json').read_text(encoding='utf-8'))      # the defaults of long ago
        before = {key: value for key, value in params.migrate_min_area_settings(before).items() if key != 'meta'}
        self.assertEqual(params.migrate_night_settings(before), before)
        everything = {key: value for key, value in DEFAULT_SETTINGS.items() if key not in new}
        self.assertEqual(params.migrate_night_settings(everything), everything)

    def test_the_window_keeps_that_choice(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        import app
        application = QApplication.instance() or QApplication([])
        self.assertIsNotNone(application)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = str(Path(folder) / 'settings.ini')
            old = json.loads((ROOT / 'presets' / 'gsoc_night.json').read_text(encoding='utf-8'))
            store = QSettings(path, QSettings.Format.IniFormat)
            for key, value in old.items():
                if key not in ('meta', KEY, 'light_switch_guard_enabled', 'second_look_enabled'):
                    store.setValue(key, value)
            store.sync()
            with patch.dict('os.environ', FRAMEGUARD_SETTINGS_FILE=path):
                for _start in range(2):
                    window = app.MainWindow()
                    self.addCleanup(window.close)
                    self.assertEqual([window.settings_values[key] for key in (KEY, 'light_switch_guard_enabled', 'second_look_enabled')],
                                     [0, False, False])
                    window.settings_store.sync()


if __name__ == '__main__':
    unittest.main()
