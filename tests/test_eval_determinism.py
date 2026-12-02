"""Deterministic evaluation mode: single-threaded OpenCV, reseeded C rand()."""

import itertools
import unittest
from contextlib import redirect_stdout
from io import StringIO

from tests import WatchdogTestCase

import cv2

from tools.eval_events import (
    BASE_SETTINGS,
    build_parser,
    configure_determinism,
    create_processor,
    prepare_processing_frame,
)
from tools.make_eval_clips import build_specs, iter_spec_frames

CLIP = 'silhouette_walk_25fps.avi'
FRAMES = 150


def _frames():
    spec = next(spec for spec in build_specs() if spec['name'] == CLIP)
    return [
        prepare_processing_frame(frame, 320)
        for frame in itertools.islice(iter_spec_frames(spec), FRAMES)
    ]


def _run(algorithm, frames):
    processor = create_processor(algorithm, 'simple', dict(BASE_SETTINGS))
    trace = []
    for number, frame in enumerate(frames, start=1):
        result = processor.process_frame(frame.copy(), frame_idx=number)
        blobs = tuple((b.minX, b.minY, b.maxX, b.maxY, b.area) for b in processor.blobs)
        trace.append((blobs, repr(result['confirmed_boxes']),
                      tuple(result.get('new_tracks') or ())))
    return trace


class DeterministicModeTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.frames = _frames()

    def setUp(self):
        super().setUp()
        self.threads = cv2.getNumThreads()

    def tearDown(self):
        configure_determinism(False, threads=self.threads)
        super().tearDown()

    def test_mode_uses_one_opencv_thread_and_off_restores(self):
        configure_determinism(True)
        self.assertEqual(cv2.getNumThreads(), 1)
        configure_determinism(False, threads=self.threads)
        self.assertEqual(cv2.getNumThreads(), self.threads)

    def test_gsoc_runs_are_identical(self):
        configure_determinism(True)
        first = _run('gsoc', self.frames)
        second = _run('gsoc', self.frames)
        self.assertTrue(any(new for _, _, new in first))  # the walker is alerted
        self.assertEqual(first, second)

    def test_subsense_runs_are_identical(self):
        configure_determinism(True)
        first = _run('subsense', self.frames)
        second = _run('subsense', self.frames)
        self.assertTrue(any(new for _, _, new in first))
        self.assertEqual(first, second)


class CommandLineTests(WatchdogTestCase):
    def test_deterministic_is_default_and_can_be_disabled(self):
        parser = build_parser()
        self.assertTrue(parser.parse_args(['c', 'l']).deterministic)
        self.assertFalse(parser.parse_args(['c', 'l', '--no-deterministic']).deterministic)

    def test_report_header_names_the_mode_and_threads_are_restored(self):
        import json
        import tempfile
        from pathlib import Path

        from tools.eval_events import main

        before = cv2.getNumThreads()
        with tempfile.TemporaryDirectory() as folder:
            labels = Path(folder) / 'labels.json'
            labels.write_text(json.dumps([]), encoding='utf-8')
            for flag, expected in (([], 'deterministic'), (['--no-deterministic'], 'multithreaded')):
                output = StringIO()
                with redirect_stdout(output):
                    main([folder, str(labels), '--algorithms', 'mog2', '--trackers', 'simple', *flag])
                with self.subTest(flag=flag):
                    self.assertIn('mode: {}'.format(expected), output.getvalue().splitlines()[0])
                    self.assertEqual(cv2.getNumThreads(), before)

    def test_importing_the_app_keeps_the_default_thread_count(self):
        before = cv2.getNumThreads()
        import app  # noqa: F401

        self.assertEqual(cv2.getNumThreads(), before)


if __name__ == '__main__':
    unittest.main()
