"""tools.opt.replay: recorded foreground masks replay exactly (B3)."""

import itertools
import unittest

from tests import WatchdogTestCase

import cv2
import numpy as np

from tools.eval_events import BASE_SETTINGS, configure_determinism, prepare_processing_frame
from tools.make_eval_clips import build_specs, iter_spec_frames
from tools.opt import replay as replay_module
from tools.opt.replay import ReplayError, record_run, replay_run, run_direct

FRAMES = 120


def _frames():
    spec = next(s for s in build_specs() if s['name'] == 'silhouette_walk_25fps.avi')
    return [prepare_processing_frame(f, 320) for f in itertools.islice(iter_spec_frames(spec), FRAMES)]


POST_VARIANTS = (
    {},
    {'min_area_px': 40, 'morph_open_size': 5, 'subsense_morph_open_size': 5},
    {'tracker_type': 'ocsort', 'blob_merge_distance': 4, 'tracker_confirm_n': 2},
)


class ReplayTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.frames = _frames()

    def setUp(self):
        super().setUp()
        self.threads = cv2.getNumThreads()
        configure_determinism(True)

    def tearDown(self):
        configure_determinism(False, threads=self.threads)
        super().tearDown()

    def test_subsense_replay_equals_direct_run(self):
        self.check_replay('subsense')

    def test_gsoc_replay_equals_direct_run(self):
        self.check_replay('gsoc')

    def test_mog2_replay_equals_direct_run(self):
        self.check_replay('mog2')

    def check_replay(self, algorithm):
        settings = dict(BASE_SETTINGS)
        recorded_trace, recording = record_run(algorithm, settings, self.frames)
        self.assertEqual(len(recording.masks), FRAMES)
        for variant in POST_VARIANTS:
            post = dict(settings, **variant)
            with self.subTest(algorithm=algorithm, variant=variant):
                direct = run_direct(algorithm, post, self.frames)
                replayed = replay_run(algorithm, post, self.frames, recording)
                self.assertEqual(replayed, direct)
                self.assertTrue(any(new for *_, new in direct))
        self.assertEqual(recorded_trace, run_direct(algorithm, settings, self.frames))

    def test_replay_rejects_a_model_key_change(self):
        settings = dict(BASE_SETTINGS)
        _, recording = record_run('gsoc', settings, self.frames[:5])
        with self.assertRaises(ValueError):
            replay_run('gsoc', dict(settings, gsoc_alpha=0.02), self.frames[:5], recording)

    def test_replay_fails_loudly_when_frames_and_masks_disagree(self):
        settings = dict(BASE_SETTINGS)
        _, recording = record_run('mog2', settings, self.frames[:5])
        with self.assertRaises(ReplayError):
            replay_run('mog2', settings, self.frames[:7], recording)   # runs past the masks
        with self.assertRaises(ReplayError):
            replay_run('mog2', settings, self.frames[:3], recording)   # masks left over

    def test_a_failed_apply_is_recorded_and_replayed_as_a_failure(self):
        class Flaky:
            calls = 0

            def apply(self, *args, **kwargs):
                Flaky.calls += 1
                if Flaky.calls == 2:
                    raise RuntimeError('decoder hiccup')
                return np.full(2, Flaky.calls, np.uint8)

        sink = []
        model = replay_module._RecordingModel(Flaky(), sink)
        self.assertEqual(model.apply()[0], 1)
        with self.assertRaises(RuntimeError):
            model.apply()
        self.assertEqual(model.apply()[0], 3)
        self.assertEqual([None if m is None else int(m[0]) for m in sink], [1, None, 3])

        replayed = replay_module._ReplayModel(replay_module._Stream(sink))
        self.assertEqual(replayed.apply()[0], 1)
        with self.assertRaises(RuntimeError):
            replayed.apply()
        self.assertEqual(replayed.apply()[0], 3)


if __name__ == '__main__':
    unittest.main()
