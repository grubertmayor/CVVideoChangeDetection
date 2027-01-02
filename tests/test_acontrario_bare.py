"""S22: the bare part: masks of SuBSENSE alone, connected parts, the simple tracker without a proof of motion."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import bare

FPS = 15.0


def mask_with(*boxes, size=(240, 320)):
    mask = np.zeros(size, np.uint8)
    for x1, y1, x2, y2 in boxes:
        mask[y1:y2, x1:x2] = 255
    return mask


class Blobs(WatchdogTestCase):
    def test_connected_parts_of_the_raw_mask_and_nothing_else(self):
        mask = mask_with((10, 10, 20, 20), (20, 20, 30, 30), (100, 50, 108, 60), (200, 100, 207, 110), (50, 200, 60, 208), (62, 200, 72, 208))
        found = sorted(blob.box for blob in bare.blobs(mask, 80))
        # the first two touch at a corner; 7 x 10 px is too small; two parts 2 px apart stay two
        self.assertEqual(found, [(10, 10, 30, 30), (50, 200, 60, 208), (62, 200, 72, 208), (100, 50, 108, 60)])
        self.assertEqual(len(bare.blobs(mask, 40)), 5)

    def test_a_cell_belongs_to_a_blob_that_covers_half_of_it(self):
        blob = bare.blobs(mask_with((8, 4, 18, 12)), 80)[0]                # columns 2, 3 whole, half of column 4
        self.assertEqual(sorted(map(tuple, blob.cells.tolist())), [(r, c) for r in (1, 2) for c in (2, 3, 4)])
        thin = bare.blobs(mask_with((0, 0, 100, 1)), 80)[0]                # a line covers a quarter of every cell
        self.assertEqual(len(thin.cells), 1)

    def test_only_its_own_pixels_count(self):
        mask = mask_with((0, 0, 4, 40), (8, 0, 40, 4))
        found = {blob.box: blob for blob in bare.blobs(mask, 80)}
        self.assertEqual(len(found[(0, 0, 4, 40)].cells), 10)
        self.assertEqual(len(found[(8, 0, 40, 4)].cells), 8)


class Tracks(WatchdogTestCase):
    def walk(self, count=60, warmup=30):
        """A square that walks from frame 32 on, a flicker in frames 40 and 41 only."""
        out = []
        for index in range(warmup + count):
            boxes = [(3 * (index - 32), 50, 3 * (index - 32) + 12, 70)] if index >= 33 else []
            out.append(mask_with(*boxes, *([(200, 200, 212, 212)] if index in (40, 41) else [])))
        return out

    def test_the_bare_rule_is_three_sights(self):
        sights = bare.follow(self.walk(), FPS)
        self.assertEqual(len(sights.tracks()), 2)
        alerts = bare.counted(sights, 3)
        self.assertEqual(list(alerts.values()), [35])                       # seen in 33, 34, 35; the flicker never
        self.assertEqual(list(bare.counted(sights, 15).values()), [47])

    def test_nothing_is_seen_in_the_warm_up(self):
        masks = [mask_with((50, 50, 70, 70))] * 40
        self.assertEqual(int(bare.follow(masks, FPS).frame[0]), 30)

    def test_steps_show_a_box_from_the_alert_on(self):
        sights = bare.follow(self.walk(), FPS)
        steps = bare.steps(sights, bare.counted(sights, 3), 90)
        self.assertEqual([index for index, _boxes, _ids, new in steps if new], [35])
        self.assertEqual(steps[0][0], 30)
        by_frame = {index: boxes for index, boxes, _ids, _new in steps}
        self.assertEqual(by_frame[34], [])
        self.assertEqual(by_frame[35], [(9, 50, 21, 70)])

    def test_the_tracker_itself_says_the_same(self):
        """The rule put into the tracker in place of the proof of motion, against the rule applied to the recorded tracks."""
        rng = np.random.default_rng(1)
        masks = []
        for index in range(200):
            boxes = [tuple(int(v) for v in (x, y, x + w, y + h)) for x, y, w, h in zip(
                rng.integers(0, 300, 6), rng.integers(0, 220, 6), rng.integers(9, 20, 6), rng.integers(9, 20, 6))]
            masks.append(mask_with(*boxes))
        sights = bare.follow(masks, FPS)
        tracker = bare.tracker_for(FPS, rule=bare.SightCount(3))
        for index, mask in enumerate(masks):
            if index >= bare.WARMUP:
                tracker.update([blob.box for blob in bare.blobs(mask, 80)], index, index / FPS)
                new = [number for number, at in bare.counted(sights, 3).items() if at == index]
                self.assertEqual(sorted(tracker.get_newly_confirmed_ids()), sorted(new))

    def test_saved_and_read_again(self):
        sights = bare.follow(self.walk(), FPS)
        with tempfile.TemporaryDirectory() as folder:
            sights.save(Path(folder) / 'a.npz')
            again = bare.Sights.load(Path(folder) / 'a.npz')
        for name in ('frame', 'track', 'box', 'area', 'begin', 'cells'):
            np.testing.assert_array_equal(getattr(sights, name), getattr(again, name))
        self.assertEqual((again.fps, again.grid, again.count), (FPS, (60, 80), 90))


class Recording(WatchdogTestCase):
    def test_the_model_sees_the_gray_picture_as_it_is(self):
        rng = np.random.default_rng(2)
        still = rng.integers(60, 120, (96, 128, 3)).astype(np.uint8)
        frames = []
        for index in range(50):
            frame = still.copy()
            if index >= 40:
                frame[30:60, 40:70] = 250
            frames.append(frame)
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, FRAMEGUARD_APP_DATA_DIR=folder):
            path = Path(folder) / 'masks.pkl'
            masks = bare.record(path, lambda: iter(frames), bare.model_settings(night=False))
            again = bare.record(path, lambda: self.fail('recorded already'), bare.model_settings(night=False))
        self.assertEqual(len(masks), 50)
        self.assertFalse(masks[39].any())
        self.assertGreater((masks[45][30:60, 40:70] > 0).mean(), 0.9)
        for first, second in zip(masks, again):
            np.testing.assert_array_equal(first, second)

    def test_values_of_the_presets(self):
        day, night = bare.model_settings(False), bare.model_settings(True)
        self.assertEqual((day['subsense_min_color_dist_threshold'], night['subsense_min_color_dist_threshold']), (25, 30))
        self.assertEqual(bare.model_settings(False, colour=15)['subsense_min_color_dist_threshold'], 15)
        author = bare.model_settings(False, author=True)
        self.assertEqual((author['subsense_bg_samples'], author['subsense_required_bg_samples']), (50, 2))


class WholeFile(WatchdogTestCase):
    def test_it_appears_only_when_it_is_complete(self):
        """Three processes may work side by side, and any of them may be stopped."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'new' / 'record.bin'
            with bare.whole_file(path) as first:
                first.write(b'one')
                with bare.whole_file(path) as second:                       # another one writes the same record
                    second.write(b'two')
                self.assertEqual(path.read_bytes(), b'two')
            self.assertEqual(path.read_bytes(), b'one')
            with self.assertRaises(KeyboardInterrupt):
                with bare.whole_file(path) as sink:
                    sink.write(b'hal')
                    raise KeyboardInterrupt
            self.assertEqual((path.read_bytes(), len(list(path.parent.iterdir()))), (b'one', 1))


    def test_it_waits_for_somebody_who_reads_the_old_one(self):
        """Windows does not let a file be replaced while it is open."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'record.bin'
            path.write_bytes(b'old')
            reader = open(path, 'rb')
            timer = threading.Timer(.4, reader.close)
            timer.start()
            with bare.whole_file(path) as sink:
                sink.write(b'new')
            timer.join()
            self.assertEqual(path.read_bytes(), b'new')


class MotionProof(WatchdogTestCase):
    def test_who_goes_is_proven_and_who_shakes_is_not(self):
        """Row F: when would the program's own proof of motion have spoken, track by track."""
        rng = np.random.default_rng(0)
        masks = np.zeros((90, 240, 320), np.uint8)
        for index in range(30, 90):
            x = 20 + 3 * (index - 30)
            masks[index, 40:80, x:x + 20] = 255
            y = 160 + int(rng.integers(-2, 3))
            masks[index, y:y + 20, 200:220] = 255
        sights = bare.follow(masks, 15.0)
        proven = bare.proofs(sights)
        walker, shaker = (next(int(t) for t, mine in sights.tracks().items() if sights.box[mine[0]][1] in rows_) for rows_ in ((40,), range(150, 170)))
        self.assertIn(walker, proven)
        self.assertTrue(33 <= proven[walker] <= 50, proven)
        self.assertNotIn(shaker, proven)


if __name__ == '__main__':
    unittest.main()
