"""S13 T1, T6, T7 around the trackers: real frame times, a steady brightness, a word about every lost box."""

import unittest
from unittest.mock import Mock, patch

import numpy as np

from tests import WatchdogTestCase
from tests.tracking_helpers import by_hits

import app
import params
from brightness import BrightnessCompensation
from frame_processor import MOG2FrameProcessor
from tools import track_bench

RNG = np.random.default_rng(3)
TEXTURE = RNG.integers(60, 150, (24, 32, 3), np.uint8).repeat(10, 0).repeat(10, 1)


def lit(picture, gain):
    return np.clip(picture.astype(np.float32) * gain, 0, 255).astype(np.uint8)


class BrightnessTests(WatchdogTestCase):
    def after(self, *frames, ignored=None):
        light = BrightnessCompensation()
        for frame in frames:
            out = light.apply(frame, ignored)
        return light, out

    def test_a_step_of_the_exposure_is_taken_back(self):
        for gain in (0.8, 0.97, 1.03, 1.2):                              # no dead zone: 3 % count too
            with self.subTest(gain=gain):
                _, out = self.after(TEXTURE, lit(TEXTURE, gain))
                self.assertLess(np.abs(out.astype(int) - TEXTURE).mean(), 1.5)

    def test_a_large_object_does_not_change_the_gain(self):
        crowded = TEXTURE.copy()
        crowded[40:200, 100:210] = 230                                   # a white van over a quarter of the picture
        light, out = self.after(TEXTURE, crowded)
        self.assertAlmostEqual(light.gain, 1.0, places=2)

    def test_the_camera_s_frame_itself_stays_as_it_is(self):
        frame = lit(TEXTURE, 0.8)
        before = frame.copy()
        _, out = self.after(TEXTURE, frame)
        self.assertIsNot(out, frame)
        np.testing.assert_array_equal(frame, before)

    def test_what_a_gain_cannot_repair_is_left_to_the_guard(self):
        self.assertEqual(self.after(TEXTURE, lit(TEXTURE, 0.02))[0].gain, 1.0)          # nearly black: nothing to measure
        self.assertEqual(self.after(TEXTURE, lit(TEXTURE, 0.3))[0].gain, 2.0)           # never more than twice

    def test_ignore_zones_do_not_count(self):
        ignored = np.zeros((48, 64), np.uint8)
        ignored[:, :40] = 255
        blinking = TEXTURE.copy()
        blinking[:, :200] = lit(TEXTURE[:, :200], 1.6)
        self.assertAlmostEqual(self.after(TEXTURE, blinking, ignored=ignored)[0].gain, 1.0, places=2)

    def test_daylight_that_changes_slowly_is_learned(self):
        light = BrightnessCompensation()
        for i in range(3000):
            light.apply(lit(TEXTURE, 1.0 + 0.3 * min(1.0, i / 1000.0)))
        self.assertAlmostEqual(light.gain, 1.0, delta=0.05)

    def test_a_walker_keeps_its_box_when_the_exposure_jumps(self):
        self.enterContext(by_hits())
        shares = {}
        for enabled in (True, False):
            processor = MOG2FrameProcessor(dict(app.DEFAULT_SETTINGS, warmup_frames=25, mog2_detect_shadows=False,
                                                brightness_compensation_enabled=enabled, _capture_fps=16.0))
            processor.start_detection()
            boxes = []
            for i in range(110):
                picture = TEXTURE.copy()
                if i > 30:
                    picture[90:150, 2 * i:2 * i + 22] = (20, 20, 200)
                frame = lit(picture, 0.8 if 60 <= i < 85 else 1.0)
                boxes.append(len(processor.process_frame(frame, frame_idx=i, timestamp=i / 16.0)['confirmed_boxes']))
            shares[enabled] = np.mean([n > 0 for n in boxes[60:]])
        self.assertGreaterEqual(shares[True], 0.95)
        self.assertLess(shares[False], 0.6)                              # the guard alone relearns twice

    def test_the_setting(self):
        spec = params.PARAM_SPECS['brightness_compensation_enabled']
        self.assertEqual((spec.default, spec.new, spec.ui), (True, True, True))
        self.assertIn('[NEW]', spec.tooltip)


class FrameTimeTests(WatchdogTestCase):
    def test_the_stream_s_own_time_not_the_moment_the_queue_was_read(self):
        self.assertAlmostEqual(app._frame_time({'captured_at': 50.0, 'stream_lag_ms': 400.0}), 49.6)
        self.assertAlmostEqual(app._frame_time({'captured_at': 50.0, 'stream_lag_ms': None}), 50.0)
        self.assertIsNone(app._frame_time({'captured_at': 0.0}))

    def test_every_processor_hands_the_time_to_its_tracker(self):
        from frame_processor import GSOCFrameProcessor, SubsenseFrameProcessor
        for kind in (MOG2FrameProcessor, GSOCFrameProcessor, SubsenseFrameProcessor):
            with self.subTest(processor=kind.__name__):
                processor = kind(dict(app.DEFAULT_SETTINGS, warmup_frames=0, _capture_fps=16.0))
                processor.start_detection()
                seen, update = [], processor.tracker.update
                processor.tracker.update = lambda boxes, frame, now: (seen.append(now), update(boxes, frame, now))[1]
                for stamp in (100.0, 100.0625, 101.5):
                    processor.process_frame(TEXTURE.copy(), frame_idx=len(seen), timestamp=stamp)
                self.assertAlmostEqual(seen[1] - seen[0], 0.0625, places=4)
                self.assertAlmostEqual(seen[2] - seen[1], 1.4375, places=4)


class LostBoxTests(WatchdogTestCase):
    def worker(self):
        worker = app.CaptureWorker('video', 'clip.avi', None, dict(app.DEFAULT_SETTINGS))
        lines = []
        worker.boxGapEnded.connect(lines.append)
        return worker, lines

    def test_one_line_when_the_box_is_back(self):
        worker, lines = self.worker()
        worker._note_box_gaps({'box_gaps': []})
        worker._note_box_gaps({'box_gaps': [(5, 2.13, 'reset')]})
        self.assertEqual(lines, ['Об’єкт #5: бокс зник на 2,1 с · причина: зміна яскравості'])

    def test_no_more_than_one_line_in_five_seconds_but_all_are_counted(self):
        worker, lines = self.worker()
        with patch.object(app.time, 'monotonic', side_effect=[100.0, 101.0, 102.0, 106.0]):
            for number in range(4):
                worker._note_box_gaps({'box_gaps': [(number, 0.5, 'mask')]})
        self.assertEqual(len(lines), 2)
        self.assertIn('(і ще 2)', lines[1])
        self.assertEqual(worker.take_metrics()['box_gaps'], {'mask': (4, 2.0)})
        self.assertIn(': 4 (2,0 с)', app.box_gap_totals(worker.take_metrics()['box_gaps']))

    def test_every_reason_has_words(self):
        self.assertEqual(set(app.BOX_GAP_REASONS), {'frames', 'reset', 'mask', 'filtered', 'unconfirmed'})


class ShortAcceptanceTests(WatchdogTestCase):
    """The long version, with SuBSENSE and GSOC, is ``python -m tools.track_bench``. Here MOG2, because it is fast and
    repeatable: it has no tuned preset, so its limits for the bush and the box share are what it reached on 2026-12-25."""

    def test_people_and_cars_alert_soon_with_one_id_and_a_swaying_bush_does_not(self):
        limits = {'person_across_1.4': 0.7, 'person_away_1.4': 1.2, 'car_across_50': 0.3}
        rows = track_bench.run([*limits, 'bushes_1.5'], seeds=(0,), algorithms=('mog2',), lost=('all', 'lost3of8'),
                               cache=self.enterContext(self.folder()), workers=2)
        self.assertEqual(len(rows), 4 * 2 * 2)
        for row in rows:
            with self.subTest(scene=row['scene'], tracker=row['tracker'], lost=row['lost']):
                self.assertLessEqual(row['false'], 3 if row['scene'] == 'bushes_1.5' else 0)
                for found in row['objects']:
                    self.assertIsNotNone(found['delay_s'])
                    self.assertLessEqual(found['delay_s'], limits[row['scene']] + (0.4 if row['lost'] != 'all' else 0.0))
                    self.assertEqual((found['alerts'], found['ids']), (1, 1))
                    self.assertGreaterEqual(found['box_share'], 0.7 if 'away' in row['scene'] else 0.9)

    @staticmethod
    def folder():
        import tempfile
        return tempfile.TemporaryDirectory(prefix='track_test_', ignore_cleanup_errors=True)


if __name__ == '__main__':
    unittest.main()
