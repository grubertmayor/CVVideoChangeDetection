"""Sprite bank (A4): people and vehicles cut from CDnet ground truth.

A sprite is a short RGBA sequence of one GT object (alpha = GT 255 inside
its box) plus metadata.  Sprites are cut from the day videos of every split
and used only inside the split they came from, so the splits never share
an object.  HOLDOUT sprites serve only HOLDOUT composites (never tuning).

Layout: datasets/sprites/<split>/<video>_<object id>/{f00.png, ..., meta.json}
"""

import json
from pathlib import Path

import cv2
import numpy as np

from tools.opt.fetch_cdnet import DEFAULT_ROOT
from tools.opt.gt_events import GT_MOTION

SPRITE_ROOT = Path(DEFAULT_ROOT).parent / 'sprites'

# [ПРИПУЩЕННЯ] values below
MIN_HEIGHT_PX = 24        # native px; smaller sprites carry too little shape
MIN_FRAMES = 8
MAX_FRAMES = 24           # consecutive native frames kept (about one gait cycle)
BORDER_MARGIN = 2         # the box must not touch the frame border
PAD = 2                   # transparent margin around the object
MIN_FILL = 0.15           # mask share of the box; lower = broken GT
MAX_SPRITES_PER_VIDEO = 12


def _inside(box, shape, margin=BORDER_MARGIN):
    height, width = shape[:2]
    return box[0] >= margin and box[1] >= margin and box[2] <= width - margin and box[3] <= height - margin


def _overlaps(a, b):
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def usable_frames(event, objects, shape, min_height=MIN_HEIGHT_PX):
    """Longest run of consecutive frames where the event's object is whole,
    isolated (no other GT box overlaps it) and tall enough."""
    oid = event['object_id']
    best, run = [], []
    for frame in range(event['first_object_frame'], event['last_frame'] + 1):
        boxes = objects.get(frame, [])
        own = [box for box in boxes if box[4] == oid]
        good = False
        if own:
            box = own[0][:4]
            others = [other for other in boxes if other[4] != oid]
            good = (
                _inside(box, shape)
                and box[3] - box[1] >= min_height
                and not any(_overlaps(box, other[:4]) for other in others)
            )
        if good:
            run.append((frame, box))
            if len(run) > len(best):
                best = list(run)
        else:
            run = []
    return best


def cut(image, mask, box, pad=PAD):
    """RGBA crop of ``box`` (padded); alpha = 255 where mask is GT motion."""
    height, width = mask.shape[:2]
    x1, y1 = max(0, box[0] - pad), max(0, box[1] - pad)
    x2, y2 = min(width, box[2] + pad), min(height, box[3] + pad)
    rgba = np.zeros((y2 - y1, x2 - x1, 4), np.uint8)
    rgba[..., :3] = image[y1:y2, x1:x2]
    rgba[..., 3] = np.where(mask[y1:y2, x1:x2] == GT_MOTION, 255, 0)
    return rgba


def sprite_from_event(event, objects, read_frame, read_mask, shape, max_frames=MAX_FRAMES):
    """(frames RGBA list, meta dict) or None when the object is unusable."""
    if event['kind'] not in ('person', 'vehicle'):
        return None
    run = usable_frames(event, objects, shape)
    if len(run) < MIN_FRAMES:
        return None
    middle = len(run) // 2
    start = max(0, middle - max_frames // 2)
    run = run[start:start + max_frames]
    frames = []
    for frame, box in run:
        rgba = cut(read_frame(frame), read_mask(frame), box)
        fill = float((rgba[..., 3] > 0).mean())
        if fill < MIN_FILL:
            return None
        frames.append(rgba)
    (fa, ba), (fb, bb) = run[0], run[-1]
    dx = ((bb[0] + bb[2]) - (ba[0] + ba[2])) / 2.0
    dy = ((bb[1] + bb[3]) - (ba[1] + ba[3])) / 2.0
    heights = [box[3] - box[1] for _, box in run]
    widths = [box[2] - box[0] for _, box in run]
    meta = {
        'kind': event['kind'],
        'object_id': event['object_id'],
        'native_frames': [run[0][0], run[-1][0]],
        'dx': dx, 'dy': dy,
        'height': float(np.median(heights)),
        'width': float(np.median(widths)),
    }
    return frames, meta


def save_sprite(folder, frames, meta):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for index, rgba in enumerate(frames):
        if not cv2.imwrite(str(folder / 'f{:02d}.png'.format(index)), rgba):
            raise IOError('cannot write sprite frame in {}'.format(folder))
    meta = dict(meta, frames=len(frames))
    (folder / 'meta.json').write_text(json.dumps(meta, indent=1), encoding='utf-8')


class Sprite:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.meta = json.loads((self.folder / 'meta.json').read_text(encoding='utf-8'))
        self.kind = self.meta['kind']
        self.frames = []
        for index in range(self.meta['frames']):
            image = cv2.imread(str(self.folder / 'f{:02d}.png'.format(index)), cv2.IMREAD_UNCHANGED)
            if image is None or image.ndim != 3 or image.shape[2] != 4:
                raise IOError('broken sprite frame {} in {}'.format(index, self.folder))
            self.frames.append(image)

    @property
    def faces_right(self):
        return self.meta['dx'] >= 0


def load_bank(split, root=SPRITE_ROOT):
    folder = Path(root) / split
    if not folder.is_dir():
        return []
    return [Sprite(path) for path in sorted(folder.iterdir()) if (path / 'meta.json').is_file()]
