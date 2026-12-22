"""tools.opt.sprites: cutting RGBA sprites out of GT objects."""

import tempfile
import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.opt.gt_events import GT_MOTION, analyze
from tools.opt.sprites import Sprite, cut, save_sprite, sprite_from_event, usable_frames

H, W = 120, 200


def scene(count=40):
    """A 10x30 'person' walking right from x=20 (2 px/frame) on frames 5..count."""
    images, masks = [], []
    for frame in range(1, count + 1):
        image = np.full((H, W, 3), 40, np.uint8)
        mask = np.zeros((H, W), np.uint8)
        if frame >= 5:
            x = 20 + 2 * (frame - 5)
            image[40:70, x:x + 10] = (0, 0, 200)
            mask[40:70, x:x + 10] = GT_MOTION
        images.append(image)
        masks.append(mask)
    return images, masks


def read_long():
    images, masks = scene(count=13)
    return (lambda f: images[f - 1]), (lambda f: masks[f - 1])


class SpriteTests(WatchdogTestCase):
    def test_cut_keeps_object_pixels_opaque_and_background_transparent(self):
        images, masks = scene()
        rgba = cut(images[9], masks[9], (30, 40, 40, 70), pad=2)
        self.assertEqual(rgba.shape, (34, 14, 4))
        self.assertTrue((rgba[2:-2, 2:-2, 3] == 255).all())
        self.assertTrue((rgba[2:-2, 2:-2, :3] == (0, 0, 200)).all())
        self.assertEqual(int(rgba[0, 0, 3]), 0)

    def test_sprite_from_a_walking_person(self):
        images, masks = scene()
        result = analyze(masks, fps=15.0)
        event = result['events'][0]
        frames, meta = sprite_from_event(
            event, result['objects'], lambda f: images[f - 1], lambda f: masks[f - 1], (H, W),
            max_frames=10,
        )
        self.assertEqual(len(frames), 10)
        self.assertEqual(meta['kind'], 'person')
        self.assertGreater(meta['dx'], 0)
        self.assertEqual(meta['height'], 30)
        with tempfile.TemporaryDirectory() as folder:
            save_sprite(folder, frames, meta)
            sprite = Sprite(folder)
        self.assertEqual(len(sprite.frames), 10)
        self.assertTrue(sprite.faces_right)
        self.assertTrue(np.array_equal(sprite.frames[3], frames[3]))

    def test_frames_with_an_overlapping_object_or_at_the_border_are_skipped(self):
        event = {'object_id': 1, 'first_object_frame': 1, 'last_frame': 6}
        objects = {
            1: [[0, 10, 10, 40, 1]],                             # touches the border
            2: [[20, 10, 30, 40, 1]],
            3: [[22, 10, 32, 40, 1], [25, 20, 35, 30, 2]],       # overlapped
            4: [[24, 10, 34, 40, 1]],
            5: [[26, 10, 36, 40, 1]],
            6: [[28, 10, 38, 40, 1]],
        }
        self.assertEqual([f for f, _ in usable_frames(event, objects, (H, W))], [4, 5, 6])

    def test_unknown_kind_or_short_run_gives_no_sprite(self):
        images, masks = scene(count=10)
        objects = {f: [[20 + 2 * (f - 5), 40, 30 + 2 * (f - 5), 70, 1]] for f in range(5, 11)}
        event = {'object_id': 1, 'first_object_frame': 5, 'last_frame': 10, 'kind': 'person'}
        read = (lambda f: images[f - 1]), (lambda f: masks[f - 1])
        self.assertIsNone(sprite_from_event(event, objects, *read, (H, W)))     # 6 < 8 frames
        long_objects = {f: [[20 + 2 * (f - 5), 40, 30 + 2 * (f - 5), 70, 1]] for f in range(5, 14)}
        long_event = dict(event, last_frame=13)
        self.assertIsNotNone(sprite_from_event(long_event, long_objects, *read_long(), (H, W)))
        self.assertIsNone(sprite_from_event(dict(long_event, kind='unknown'), long_objects, *read_long(), (H, W)))


if __name__ == '__main__':
    unittest.main()
