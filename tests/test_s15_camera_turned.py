"""S15 D4: a turned camera makes the detector learn the scene again; an object before the lens does not."""

import unittest
from unittest.mock import patch

import cv2
import numpy as np

from tests import WatchdogTestCase

import app
from camera_turned import CameraTurned
from frame_processor import GSOCFrameProcessor
from tools import obvious_scenes, session_scenes, track_bench

FPS = 16


def noisy(picture, seed):
    return np.clip(picture + np.random.default_rng(seed).normal(0, 3, picture.shape), 0, 255).astype(np.uint8)


def places():
    """Two directions of one camera."""
    return obvious_scenes.street(0).astype(np.float32), obvious_scenes.street(4)[::-1, ::-1].astype(np.float32).copy()


def turns(pictures, scene, start=0.0, fps=FPS):
    watch = CameraTurned()
    return [i for i, picture in enumerate(pictures) if watch.look(noisy(picture, i), scene, start + i / fps)]


class CameraTurnedTests(WatchdogTestCase):
    def setUp(self):
        self.here, self.there = places()

    def test_another_direction_is_seen_after_a_second(self):
        for fps in (8, 16, 30):
            with self.subTest(fps=fps):
                found = turns([self.here] * fps + [self.there] * (3 * fps), self.here, fps=fps)
                self.assertGreaterEqual(len(found), 1)
                self.assertTrue(1.0 <= found[0] / fps - 1.0 <= 2.1, found[0] / fps - 1.0)

    def test_the_same_place_in_another_light(self):
        self.assertEqual(turns([self.here] * 8 + [self.here * 0.45] * 40, self.here), [])
        self.assertEqual(turns([self.here] * 8 + [np.minimum(self.here * 1.5, 255)] * 40, self.here), [])
        self.assertEqual(turns([self.here * 0.04] * 40, self.here), [])                       # the light went out

    def test_an_object_close_to_the_lens(self):
        for share in (0.6, 0.8, 1.0):
            with self.subTest(share=share):
                near = self.here.copy()
                near[:, :int(320 * share)] = (70, 90, 140)                                    # plain, out of focus
                self.assertEqual(turns([near] * 48, self.here), [])

    def test_a_patterned_coat_that_covers_all_but_one_side(self):
        near = self.there.copy()
        near[:, 280:] = self.here[:, 280:]
        self.assertEqual(turns([near] * 48, self.here), [])

    def test_a_camera_that_keeps_moving_is_not_judged(self):
        wide = np.hstack([self.here, self.there, self.here])
        self.assertEqual(turns([wide[:, 8 * i:8 * i + 320] for i in range(80)], self.here), [])

    def test_the_whole_second_must_stand_still(self):
        """Somebody in a patterned coat before the lens: still for a moment, then moving, then still again."""
        wide = np.hstack([self.there, self.here[:, ::-1], self.there])
        moving = [wide[:, 24 * i:24 * i + 320] for i in range(1, 16)]
        pictures = [self.there] * 14 + moving + [wide[:, 360:680]] * 12
        self.assertEqual(turns(pictures, self.here), [])

    def test_a_scene_without_texture_says_nothing(self):
        self.assertEqual(turns([self.there] * 48, np.full((240, 320, 3), 120, np.float32)), [])

    def test_a_pause_of_the_video_starts_the_second_anew(self):
        watch, answers = CameraTurned(), []
        for start in (0.0, 5.0, 10.0):
            answers += [watch.look(noisy(self.there, i), self.here, start + i / FPS) for i in range(16)]
        self.assertFalse(any(answers))


class ProcessorTests(WatchdogTestCase):
    def run_clip(self, pictures, **extra):
        processor = GSOCFrameProcessor(track_bench.settings_for('gsoc', 'simple', FPS, extra))
        processor.start_detection()
        return processor, [processor.process_frame(noisy(p, i), frame_idx=i, timestamp=i / FPS) for i, p in enumerate(pictures)]

    def test_the_background_is_learned_again_and_no_box_stays(self):
        here, there = places()
        pictures = [here] * 60 + [there] * 110
        processor, results = self.run_clip(pictures)
        self.assertEqual(sum(r['camera_turned'] for r in results), 1)
        self.assertEqual(processor.scene_resets, 1)
        self.assertEqual(results[-1]['confirmed_boxes'], [])
        self.assertLess(float(np.abs(processor._light.background - there).mean()), 6)
        processor, results = self.run_clip(pictures, clean_mask_enabled=False)
        self.assertEqual((sum(r['camera_turned'] for r in results), processor.scene_resets), (0, 0))

    def test_the_journal_says_it(self):
        self.assertEqual(app.CAMERA_TURNED_LINE, 'Камеру зрушено, вчу фон заново')
        worker = app.CaptureWorker.__new__(app.CaptureWorker)
        said = []
        with patch.object(app.CaptureWorker, 'cameraTurned', create=True) as signal:
            signal.emit = said.append
            app.CaptureWorker._note_camera_turned(worker, {'camera_turned': False})
            app.CaptureWorker._note_camera_turned(worker, {'camera_turned': True})
        self.assertEqual(said, [app.CAMERA_TURNED_LINE])


@unittest.skipIf(session_scenes.session_folder() is None, 'the pictures of screenshots/session19 are not here')
class UserFrameTests(WatchdogTestCase):
    def test_the_users_camera(self):
        folder = str(session_scenes.session_folder())
        small = lambda name: track_bench.small(session_scenes.frame(folder, name)).astype(np.float32)       # noqa: E731
        scene = small('181447')
        self.assertTrue(turns([small('182211')] * 48, scene))                                # the camera was turned
        for name in ('181502', '181525', '182154', '182201', '182153'):                      # a hand, a person
            with self.subTest(name):
                self.assertEqual(turns([small(name)] * 48, scene), [])


if __name__ == '__main__':
    unittest.main()
