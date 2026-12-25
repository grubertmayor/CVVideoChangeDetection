"""S15 R: «Записати приклад»: 20 s before and 10 s after the button, nothing on the disk before it, played by the bench."""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
import sample_recorder  # noqa: E402
from sample_recorder import SampleRecorder  # noqa: E402
from tests.test_reconnect import LiveRun, ScriptedCapture  # noqa: E402
from tools import obvious_scenes, track_bench  # noqa: E402

FPS = 10
SETTINGS = {'tracker_type': 'simple', 'min_area_px': 80, 'rtsp_url': 'rtsp://user:secret@camera/1', '_capture_fps': 10.0}


def picture(value, size=(240, 320)):
    return np.full(size + (3,), value % 250, np.uint8)


def result(box=None):
    return {'confirmed_ids': [7] if box else [], 'confirmed_boxes': [box] if box else [], 'new_tracks': [], 'calibrating': False}


class RecorderTests(WatchdogTestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix='samples_'))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.done, self.finished = [], threading.Event()

        def on_done(*what):
            self.done.append(what)
            self.finished.set()
        self.recorder = SampleRecorder(self.folder / 'samples', on_done)
        self.addCleanup(self.recorder.close)

    def feed(self, first, last, box=None):
        for index in range(first, last):
            while self.recorder._queue.qsize() > 8:              # a test feeds faster than any camera
                time.sleep(0.001)
            self.recorder.add(picture(index), 100 + index / FPS, result(box), SETTINGS, 'gsoc', [(1, 2, 30, 40)])

    def sample(self):
        folder = next((self.folder / 'samples').iterdir())
        return folder, json.loads((folder / 'sample.json').read_text(encoding='utf-8'))

    def test_twenty_seconds_before_and_ten_after(self):
        self.feed(0, 400)
        self.assertFalse((self.folder / 'samples').exists())                                 # nothing on the disk before
        self.assertTrue(self.recorder.save())
        self.assertFalse(self.recorder.save())                                               # one at a time
        self.feed(400, 520, box=(10, 20, 60, 80))
        self.assertTrue(self.finished.wait(10))
        self.assertFalse(self.recorder.busy)
        folder, sample = self.sample()
        times = [f['t'] for f in sample['frames']]
        self.assertAlmostEqual(sample['pressed_at'] - times[0], 20.0, delta=0.2)
        self.assertAlmostEqual(times[-1] - sample['pressed_at'], 10.0, delta=0.2)
        self.assertEqual(len(list(folder.glob('*.jpg'))), len(times))
        self.assertEqual(sample['frames'][-1]['boxes'], [[7, 10, 20, 60, 80]])
        self.assertEqual((sample['algorithm'], sample['size'], sample['zones']), ('gsoc', [320, 240], [[1, 2, 30, 40]]))
        self.assertEqual(self.done, [(str(folder), len(times), '')])
        _facts, frames = sample_recorder.load(folder)
        shown, record = next(frames)
        self.assertLess(abs(float(shown.mean()) - round((record['t'] - 100) * FPS) % 250), 3)      # its own time

    def test_no_address_and_no_password_in_the_file(self):
        self.feed(0, 5)
        self.recorder.save()
        self.recorder.close()
        folder, sample = self.sample()
        self.assertNotIn('secret', (folder / 'sample.json').read_text(encoding='utf-8'))
        self.assertEqual(sample['settings'], {'tracker_type': 'simple', 'min_area_px': 80, '_capture_fps': 10.0})

    def test_a_video_that_ends_leaves_what_there_is(self):
        self.feed(0, 30)
        self.recorder.save()
        self.feed(30, 45)
        self.recorder.close()
        self.assertEqual(len(self.sample()[1]['frames']), 45)
        self.assertFalse(self.recorder.save())                                               # closed: nothing to save

    def test_a_second_sample_right_after_the_first_is_whole_too(self):
        self.feed(0, 5)
        self.recorder.save()
        self.feed(5, 110)                                         # the first one is over with its last frame, none is kept
        self.assertTrue(self.finished.wait(10))
        while self.recorder._kept:
            self.recorder._kept.clear()
        self.finished.clear()
        self.assertTrue(self.recorder.save())
        self.feed(110, 215)
        self.assertTrue(self.finished.wait(10))
        self.assertGreater(self.done[1][1], 95)

    def test_the_memory_has_a_limit(self):
        self.assertEqual(sample_recorder.MAX_BYTES, 60 * 1024 * 1024)
        self.recorder.max_bytes = 300_000
        noise = np.random.default_rng(1).integers(0, 255, (240, 320, 3), np.uint8)           # about 100 kB each
        for index in range(12):
            self.recorder.add(noise, index / FPS, result(), SETTINGS, 'gsoc')
        self.recorder.save()
        self.recorder.close()
        self.assertTrue(1 <= len(self.sample()[1]['frames']) <= 4)

    def test_the_detector_never_waits(self):
        with patch.object(sample_recorder.cv2, 'imencode', side_effect=lambda *_: time.sleep(0.05) or (True, np.zeros(9, np.uint8))):
            begin = time.perf_counter()
            for index in range(200):
                self.recorder.add(picture(index), index / FPS, result(), SETTINGS, 'gsoc')
            self.assertLess(time.perf_counter() - begin, 0.5)
            self.assertGreater(self.recorder.left_out, 100)

    def test_a_folder_that_cannot_be_written_is_said_and_the_next_sample_works(self):
        (self.folder / 'samples').write_text('a file', encoding='utf-8')
        self.feed(0, 5)
        self.recorder.save()
        self.assertTrue(self.finished.wait(10))
        self.assertTrue(self.done[0][2])
        self.assertFalse(self.recorder.busy)
        (self.folder / 'samples').unlink()
        self.assertTrue(self.recorder.save())
        self.feed(5, 10)
        self.recorder.close()
        self.assertGreaterEqual(len(self.sample()[1]['frames']), 5)

    def test_the_bench_plays_it(self):
        frames, _truth, info = obvious_scenes.hand(**next(h for h in obvious_scenes.hand_clips(16)))
        settings = track_bench.settings_for('gsoc', 'simple', 16)
        for index, frame in enumerate(frames):
            while self.recorder._queue.qsize() > 8:
                time.sleep(0.001)
            self.recorder.add(frame, index / 16, result((1, 2, 30, 40) if index > 70 else None), settings, 'gsoc')
        self.recorder.save()
        self.recorder.close()
        folder, _sample = self.sample()
        text = track_bench.play_sample(folder)
        now = next(line for line in text.splitlines() if line.startswith('alerts now'))
        self.assertAlmostEqual(float(now.split()[2]), info['start'], delta=1.0)
        self.assertIn('#7(1,2,30,40)', text)
        with patch('builtins.print') as said:
            self.assertEqual(track_bench.main(['--sample', str(folder)]), 0)
        self.assertIn('alerts now', said.call_args[0][0])


class ProgramTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_live_camera_gives_a_sample_of_the_frames_the_detector_gets(self):
        folder = Path(tempfile.mkdtemp(prefix='samples_'))
        self.addCleanup(shutil.rmtree, folder, True)
        with LiveRun([ScriptedCapture()], processing_max_dimension=320) as run:
            run.worker.samples.folder = folder
            self.assertTrue(run.wait_for(lambda: len(run.worker.samples._kept) > 10, 20))
            self.assertTrue(run.worker.samples.save())
            time.sleep(0.5)
            size = run.worker._last_processing_size
            run.worker.samples.close()
        sample = json.loads(next(folder.glob('*/sample.json')).read_text(encoding='utf-8'))
        self.assertEqual(tuple(sample['size']), tuple(size))
        self.assertGreater(len(sample['frames']), 10)
        self.assertEqual(sample['algorithm'], 'mog2')

    def test_the_button_and_the_program_function(self):
        window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        self.assertIn('record.sample', [action for action, _group, _title in window.action_bindings.catalog.entries()])
        self.assertIn('лишаються на цьому ПК', window.sample_box.button.toolTip())
        self.assertIn('відео камери не працює', window._save_sample()[1])
        worker = Mock()
        worker.samples.busy = False
        worker.samples.save.return_value = True
        with patch.object(window, 'worker', worker), patch.object(window, 'worker_source_type', 'rtsp', create=True):
            window.sample_box.button.click()
        worker.samples.save.assert_called_once_with()
        self.assertFalse(window.sample_box.button.isEnabled())
        window._sample_done('C:/somewhere/2026-01-01_10-00-00', 300, '')
        self.assertTrue(window.sample_box.button.isEnabled())
        self.assertIn('кадрів: 300', window.sample_box.state.text())
        self.assertIn('2026-01-01_10-00-00', window.journal.entries()[-1].text if callable(getattr(window.journal, 'entries', None))
                      else list(window.journal.entries)[-1].text)


if __name__ == '__main__':
    unittest.main()
