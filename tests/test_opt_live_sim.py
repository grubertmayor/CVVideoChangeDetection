"""tools.opt.live_sim: real-time pacing through the app's reader."""

import tempfile
import time
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import numpy as np

from params import default_settings
from tools.opt.encode import write_h264
from tools.opt.live_sim import PacedCapture, run_live


def write_clip(folder, frames=30, fps=30.0):
    images = []
    for index in range(frames):
        image = np.full((120, 160, 3), 90, np.uint8)
        image[40:80, 4 * index % 160:4 * index % 160 + 12] = 10
        images.append(image)
    path = Path(folder) / 'clip.mp4'
    write_h264(images, path, fps)
    return path


class LiveSimTests(WatchdogTestCase):
    def test_paced_capture_releases_frames_in_real_time(self):
        with tempfile.TemporaryDirectory() as folder:
            capture = PacedCapture(write_clip(folder, frames=15), 30.0)
            started = time.perf_counter()
            count = 0
            while capture.grab():
                count += 1
            elapsed = time.perf_counter() - started
            capture.release()
        self.assertEqual(count, 15)
        self.assertGreater(elapsed, 14 / 30.0 - 0.02)

    def test_run_live_processes_through_the_reader(self):
        with tempfile.TemporaryDirectory() as folder:
            write_clip(folder)
            row = {'clip': 'clip.mp4', 'fps': 30.0}
            run, stats = run_live(row, folder, 'mog2', 'simple', default_settings())
        self.assertEqual(stats['source_frames'], 30)
        self.assertGreater(stats['processed'], 0)
        self.assertLessEqual(stats['processed'], 30)
        self.assertEqual(len(stats['latency_ms']), stats['processed'])
        self.assertTrue(all(1 <= frame <= 30 for frame, _, _ in run.alerts))


if __name__ == '__main__':
    unittest.main()
