"""tools.opt.object_masks: exact per-frame object masks for stage 1."""

import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import numpy as np

from tools.opt import compose
from tools.opt.object_masks import DONTCARE, OTHER, MaskReader, MaskWriter, cdnet_labels


def solid_sprite(width, height, value=(10, 200, 30)):
    rgba = np.zeros((height, width, 4), np.uint8)
    rgba[..., :3] = value
    rgba[..., 3] = 255
    rgba[:height // 3, :width // 3, 3] = 100        # partly transparent corner: below ALPHA_VISIBLE
    return rgba


def track(start, positions, rgba):
    return compose.Track('person', start, positions, [rgba.shape[0]] * len(positions),
                         lambda i: rgba, 1.0, 1.7, 15.0, 'single')


class ComposerMaskTests(WatchdogTestCase):
    def test_exported_masks_match_the_rendered_sprites(self):
        background = [np.full((60, 80, 3), 90, np.uint8) for _ in range(4)]
        rgba = solid_sprite(12, 18)
        tracks = [track(1, [(20.0, 30.0), (30.0, 30.0)], rgba),
                  track(2, [(34.0, 32.0), (78.0, 58.0)], rgba)]   # overlaps the first, then leaves the frame
        sink = {}
        boxes = [dict() for _ in tracks]
        frames = list(compose.render_iter(background, tracks, boxes, blur=False,
                                          drawn_sink=lambda n, drawn: sink.__setitem__(n, drawn)))
        plain, _ = compose.render(background, tracks, blur=False)
        for a, b in zip(frames, plain):
            self.assertTrue(np.array_equal(a, b))          # the sink does not change the video
        self.assertEqual(sink[1], [])                       # nothing drawn on frame 1
        # expected masks from the sprite itself: alpha > ALPHA_VISIBLE at the pasted place
        for number, frame_index, (cx, cy) in ((0, 2, (30.0, 30.0)), (1, 2, (34.0, 32.0))):
            expected = np.zeros((60, 80), bool)
            x1, y1 = int(round(cx - 6)), int(round(cy - 9))
            expected[y1:y1 + 18, x1:x1 + 12] = rgba[..., 3] > compose.ALPHA_VISIBLE
            drawn = dict(sink[frame_index + 1])[number]
            self.assertTrue(np.array_equal(drawn, expected))
        # the second track is drawn last: it wins where both overlap
        writer = MaskWriter((60, 80))
        first = writer.label('s1', {'class': 'person'})
        second = writer.label('s2', {'class': 'person'})
        both = dict(sink[3])
        labels = writer.paint(np.zeros((60, 80), np.uint8), [(first, both[0]), (second, both[1])])
        overlap = both[0] & both[1]
        self.assertTrue(overlap.any())
        self.assertTrue((labels[overlap] == second).all())
        self.assertTrue((labels[both[0] & ~both[1]] == first).all())
        # partly visible at the edge (x1=72, y1=49): the inside 8 x 11 part minus the
        # transparent 4 x 6 corner
        self.assertEqual(int(dict(sink[4])[1].sum()), 8 * 11 - 4 * 6)


class CdnetLabelTests(WatchdogTestCase):
    def test_gt_values_map_to_labels(self):
        gt = np.zeros((40, 60), np.uint8)
        gt[5:15, 5:12] = 255          # event object c3
        gt[20:30, 40:50] = 255        # a GT object that is not an event
        gt[30:38, 5:15] = 170         # unknown motion
        gt[2:6, 30:40] = 50           # shadow: background
        gt[:, 55:] = 85               # outside ROI
        gt[10:12, 56:58] = 255        # motion outside the ROI
        roi = np.ones_like(gt, bool)
        roi[:, 55:] = False
        objects = [[5, 5, 12, 15, 'c3'], [40, 20, 50, 30, 'c4']]
        writer = MaskWriter(gt.shape)
        labels = cdnet_labels(gt, roi, objects, {'c3': {'class': 'person', 'tier': 'required'}}, writer)
        self.assertTrue((labels[5:15, 5:12] == writer.label('c3')).all())
        self.assertTrue((labels[20:30, 40:50] == OTHER).all())
        self.assertTrue((labels[30:38, 5:15] == DONTCARE).all())
        self.assertTrue((labels[2:6, 30:40] == 0).all())
        self.assertTrue((labels[:, 55:] == DONTCARE).all())
        self.assertEqual(writer.instances[writer.label('c3')]['tier'], 'required')


class DiscardTests(WatchdogTestCase):
    def test_a_track_without_an_event_becomes_other(self):
        writer = MaskWriter((6, 6))
        kept = writer.label('s1', {'class': 'person'})
        dropped = writer.label('s2', {'class': 'bird'})
        frame = np.zeros((6, 6), np.uint8)
        frame[0, :3] = kept
        frame[1, :3] = dropped
        writer.add(1, frame)
        writer.discard('s2')
        self.assertNotIn(writer.label('s3', {'class': 'car'}), (kept, dropped))   # labels are not reused
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'y.masks.npz'
            writer.save(path, frames=1)
            reader = MaskReader(path)
            self.assertTrue((reader.frame(1)[1, :3] == OTHER).all())
            self.assertTrue((reader.frame(1)[0, :3] == kept).all())
            self.assertNotIn(dropped, reader.instances)
            reader.close()


class StorageTests(WatchdogTestCase):
    def test_round_trip_keeps_empty_frames_empty(self):
        writer = MaskWriter((10, 12))
        label = writer.label('s1', {'class': 'bird', 'tier': 'desired_high', 'kind': 'bird_approaching'})
        frame = np.zeros((10, 12), np.uint8)
        frame[2:4, 3:6] = label
        writer.add(3, frame)
        writer.add(4, np.zeros((10, 12), np.uint8))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'x.masks.npz'
            writer.save(path, frames=5, fps=15.0)
            reader = MaskReader(path)
            self.assertTrue(np.array_equal(reader.frame(3), frame))
            self.assertFalse(reader.frame(4).any())
            self.assertEqual(reader.frame(5).shape, (10, 12))
            self.assertEqual(reader.instances[label]['id'], 's1')
            self.assertEqual(reader.meta['frames'], 5)
            reader.close()


class ProceduralMaskTests(WatchdogTestCase):
    def test_procedural_masks_cover_exactly_the_drawn_mover_and_negative_shapes(self):
        from tools import make_eval_clips
        specs = {s['name']: s for s in make_eval_clips.build_specs()}
        spec = dict(specs['person_walk_15fps.avi'], frames=40)
        masks = []
        frames = list(make_eval_clips.iter_spec_frames(spec, masks=masks))
        plain = list(make_eval_clips.iter_spec_frames(spec))
        self.assertTrue(all(np.array_equal(a, b) for a, b in zip(frames, plain)))
        self.assertEqual(len(masks), 40)
        before = spec['first_frame'] - 2
        self.assertFalse(masks[before][0].any())
        objects, dontcare = masks[spec['first_frame'] + 5]
        self.assertTrue(objects.any())
        self.assertFalse(dontcare.any())
        drawn = frames[spec['first_frame'] + 5][objects]
        self.assertTrue(np.isin(drawn, (200, 220)).all())
        w, h = spec['body']
        self.assertGreaterEqual(int(objects.sum()), w * h)          # body plus the leg strip
        sway = dict(specs['rigid_sway.avi'], frames=5)
        masks = []
        list(make_eval_clips.iter_spec_frames(sway, masks=masks))
        objects, dontcare = masks[2]
        self.assertFalse(objects.any())
        self.assertEqual(int(dontcare.sum()), 40 * 30)


if __name__ == '__main__':
    unittest.main()
