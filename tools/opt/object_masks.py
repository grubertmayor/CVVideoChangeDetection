"""Exact per-frame object masks for mask-level (stage 1) evaluation.

One label map per frame (uint8, clip frame size):
  0          background (CDnet GT 0 and GT 50 shadow);
  1..253     a scored object instance (meta ``instances``: id, class, tier, kind);
  OTHER      an object pixel that is not a scored instance (CDnet GT 255 of
             an object that is not an event, a synthetic track never visible
             enough to become an event);
  DONTCARE   GT 170 (unknown motion), GT 85 / outside the CDnet ROI, and the
             moving shapes of procedural negatives.
Synthetic objects are painted over CDnet labels in draw order, so the label
of a pixel is the object visible there.

Stored as <clip>.masks.npz: one compressed array per non-empty frame
('f<frame>', 1-based frame number) plus 'meta' (a JSON string).
"""

import json

import cv2
import numpy as np

OTHER = 254
DONTCARE = 255
MAX_INSTANCES = 253
GT_SHADOW, GT_OUTSIDE, GT_UNKNOWN, GT_MOTION = 50, 85, 170, 255


class MaskWriter:
    def __init__(self, shape):
        self.shape = tuple(shape)
        self.instances = {}            # label -> meta (with 'id')
        self._labels = {}              # object id -> label
        self._frames = {}
        self._next = 1                 # labels are never reused, even after discard()

    def label(self, object_id, meta=None):
        """Label of an object id; a new id needs its meta (class, tier, kind)."""
        if object_id not in self._labels:
            if meta is None:
                raise KeyError(object_id)
            if self._next > MAX_INSTANCES:
                raise ValueError('more than {} instances in one clip'.format(MAX_INSTANCES))
            label = self._next
            self._next += 1
            self._labels[object_id] = label
            self.instances[label] = dict(meta, id=object_id)
        return self._labels[object_id]

    def discard(self, object_id):
        """Turn an instance into OTHER (e.g. a track that never became an event)."""
        label = self._labels.pop(object_id)
        del self.instances[label]
        for frame in self._frames.values():
            frame[frame == label] = OTHER

    @staticmethod
    def paint(labels, drawn):
        """Paint [(label, bool mask)] over ``labels`` in order (later wins)."""
        for label, mask in drawn:
            labels[mask] = label
        return labels

    def add(self, frame_number, labels):
        if labels.shape != self.shape:
            raise ValueError('label map {} != {}'.format(labels.shape, self.shape))
        if labels.any():
            self._frames['f{}'.format(int(frame_number))] = labels.astype(np.uint8)

    def save(self, path, **extra):
        meta = dict(extra, shape=list(self.shape),
                    instances={str(k): v for k, v in self.instances.items()})
        np.savez_compressed(path, meta=np.array(json.dumps(meta)), **self._frames)


class MaskReader:
    def __init__(self, path):
        self._file = np.load(path)
        self.meta = json.loads(str(self._file['meta']))
        self.shape = tuple(self.meta['shape'])
        self.instances = {int(k): v for k, v in self.meta['instances'].items()}
        self._present = set(self._file.files)

    def frame(self, frame_number):
        key = 'f{}'.format(int(frame_number))
        if key in self._present:
            return self._file[key]
        return np.zeros(self.shape, np.uint8)

    def close(self):
        self._file.close()


def cdnet_labels(gt, roi, objects, events, writer):
    """Label map of one CDnet GT frame (at clip size).

    objects: [[x1, y1, x2, y2, id]] of this frame (boxes of the 8-connected
    GT 255 components inside the ROI, as in gt_events); events: {id: meta}
    of the scored CDnet events."""
    labels = np.zeros(gt.shape, np.uint8)
    motion = (gt == GT_MOTION) & roi
    count, components, stats, _ = cv2.connectedComponentsWithStats(motion.astype(np.uint8), connectivity=8)
    by_box = {tuple(int(v) for v in obj[:4]): obj[4] for obj in objects}
    for index in range(1, count):
        x, y, w, h = (int(v) for v in stats[index][:4])
        object_id = by_box.get((x, y, x + w, y + h))
        label = writer.label(object_id, events[object_id]) if object_id in events else OTHER
        labels[components == index] = label
    labels[(gt == GT_UNKNOWN) | (gt == GT_OUTSIDE) | ~roi] = DONTCARE
    return labels
