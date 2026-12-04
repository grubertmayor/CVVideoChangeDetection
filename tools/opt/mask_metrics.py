"""Stage-1 metric: the raw foreground mask against exact object masks.

Per clip, on frames first_frame..last_frame (earlier frames are warm-up;
later ones are outside the CDnet temporal ROI):

- object-frame coverage: an object is covered in a frame when the
  foreground covers >= COVER_SHARE of its visible pixels; frames where the
  object shows < MIN_OBJECT_PX pixels are ignored [ПРИПУЩЕННЯ];
- object-level detection: covered on >= CONSECUTIVE consecutive frames
  within DETECT_WINDOW_S from its first frame with >= MIN_OBJECT_PX pixels
  (an ignored frame breaks the run) [ПРИПУЩЕННЯ].  For an object already
  visible during warm-up the window starts at its first scored frame
  [ПРИПУЩЕННЯ];
- background noise: 8-connected foreground components that touch no object
  (objects incl. unscored ones, grown by OBJECT_MARGIN_PX px) after removing
  don't-care pixels; SMALL < SMALL_COMPONENT_PX px <= LARGE [ПРИПУЩЕННЯ];
  false-pixel ratio = false foreground pixels / background pixels (both
  outside the grown objects and don't-care).

Required tiers: person and vehicle; desired: birds weighted per kind.  A
required object below size_spec.REQUIRED_MIN_SIZE counts as not visible on
that frame (min_area decision after stage 3).
"""

import cv2
import numpy as np

from tools.opt.object_masks import DONTCARE
from tools.opt.size_spec import scored_pixels

COVER_SHARE = 0.5
MIN_OBJECT_PX = 20
CONSECUTIVE = 3
DETECT_WINDOW_S = 1.5
SMALL_COMPONENT_PX = 30
OBJECT_MARGIN_PX = 2
DESIRED_WEIGHTS = {'bird_approaching': 2, 'bird_passing': 1}
SCORED_TIERS = ('required', 'desired', 'desired_high')
_MARGIN_KERNEL = np.ones((2 * OBJECT_MARGIN_PX + 1, 2 * OBJECT_MARGIN_PX + 1), np.uint8)


class _Instance:
    def __init__(self, meta, window):
        self.meta = meta
        self.window = window
        self.first_visible = None
        self.window_start = None
        self.covered = 0
        self.counted = 0
        self.run = 0
        self.detected = False
        self.last_counted = None

    def observe(self, frame, visible, covered, scored):
        if visible < MIN_OBJECT_PX:
            self.run = 0
            return
        if self.first_visible is None:
            self.first_visible = frame
        if not scored:
            return
        if self.window_start is None:
            self.window_start = frame
        self.counted += 1
        self.covered += int(covered)
        consecutive = self.last_counted == frame - 1
        self.last_counted = frame
        self.run = (self.run + 1 if consecutive else 1) if covered else 0
        if self.run >= CONSECUTIVE and frame < self.window_start + self.window:
            self.detected = True


class FrameLabels:
    """One label map prepared once (shared by every mask scored against it)."""

    def __init__(self, labels):
        self.shape = labels.shape
        self.width = labels.shape[1]
        present = np.unique(labels)
        self.pixels = {int(label): np.flatnonzero(labels == label) for label in present
                       if 0 < label < DONTCARE}
        self.dontcare = labels == DONTCARE
        objects = (labels > 0) & ~self.dontcare
        self.near = cv2.dilate(objects.astype(np.uint8), _MARGIN_KERNEL).astype(bool) if objects.any() else objects
        self.background = ~self.near & ~self.dontcare
        self.background_px = int(self.background.sum())


def prepare(labels):
    return FrameLabels(labels)


class ClipScorer:
    """Feed (frame number, bool foreground, label map or prepared labels) frame by frame."""

    def __init__(self, instances, fps, first_frame, last_frame=None):
        self.fps = float(fps)
        self.first_frame = int(first_frame)
        self.last_frame = None if last_frame is None else int(last_frame)
        window = int(round(DETECT_WINDOW_S * self.fps))
        self.instances = {int(label): _Instance(meta, window) for label, meta in instances.items()
                          if meta.get('tier') in SCORED_TIERS}
        self.frames = 0
        self.small = 0
        self.large = 0
        self.false_px = 0
        self.background_px = 0

    def add(self, frame_number, foreground, labels=None, prepared=None):
        if prepared is None:
            prepared = FrameLabels(labels)
        scored = frame_number >= self.first_frame and (self.last_frame is None or frame_number <= self.last_frame)
        flat = foreground.reshape(-1)
        for label, instance in self.instances.items():
            pixels = prepared.pixels.get(label)
            if pixels is not None:
                visible = scored_pixels(instance.meta, pixels, prepared.width)
                covered = visible > 0 and int(flat[pixels].sum()) >= COVER_SHARE * visible
            else:
                visible, covered = 0, False
            instance.observe(frame_number, visible, covered, scored)
        if not scored:
            return
        self.frames += 1
        fg = foreground & ~prepared.dontcare
        self.background_px += prepared.background_px
        self.false_px += int((fg & prepared.background).sum())
        if not fg.any():
            return
        count, components, stats, _ = cv2.connectedComponentsWithStats(fg.astype(np.uint8), connectivity=8)
        touching = set(np.unique(components[prepared.near & fg]).tolist())
        for index in range(1, count):
            if index in touching:
                continue
            if stats[index][cv2.CC_STAT_AREA] < SMALL_COMPONENT_PX:
                self.small += 1
            else:
                self.large += 1

    def result(self):
        instances = []
        for instance in self.instances.values():
            if instance.window_start is None:          # never visible on a scored frame
                continue
            instances.append(dict(instance.meta, first_visible=instance.first_visible,
                                  window_start=instance.window_start,
                                  detected=instance.detected, covered_frames=instance.covered,
                                  counted_frames=instance.counted))
        return {'instances': instances, 'minutes': self.frames / self.fps / 60.0, 'small': self.small,
                'large': self.large, 'false_px': self.false_px, 'background_px': self.background_px}


def aggregate(results):
    """Summary over clip results of one preset."""
    required = [i for r in results for i in r['instances'] if i['tier'] == 'required']
    desired = [i for r in results for i in r['instances'] if i['tier'] in ('desired', 'desired_high')]
    by_class = {}
    for item in required:
        entry = by_class.setdefault(item['class'], [0, 0])
        entry[0] += int(item['detected'])
        entry[1] += 1
    by_kind = {}
    for item in desired:
        entry = by_kind.setdefault(item['kind'], [0, 0])
        entry[0] += int(item['detected'])
        entry[1] += 1
    minutes = sum(r['minutes'] for r in results)
    counted = sum(i['counted_frames'] for i in required)
    background = sum(r['background_px'] for r in results)
    weight = lambda item: DESIRED_WEIGHTS.get(item['kind'], 1)  # noqa: E731
    return {
        'required_detected': sum(int(i['detected']) for i in required),
        'required_total': len(required),
        'required_by_class': by_class,
        'desired_weighted': sum(weight(i) for i in desired if i['detected']),
        'desired_weighted_max': sum(weight(i) for i in desired),
        'desired_by_kind': by_kind,
        'coverage': sum(i['covered_frames'] for i in required) / counted if counted else float('nan'),
        'small_per_min': sum(r['small'] for r in results) / minutes if minutes else float('nan'),
        'large_per_min': sum(r['large'] for r in results) / minutes if minutes else float('nan'),
        'false_pixel_ratio': sum(r['false_px'] for r in results) / background if background else float('nan'),
        'minutes': minutes,
    }
