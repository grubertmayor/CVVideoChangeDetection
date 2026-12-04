"""Stage-3 metric: blobs (the app's grouping and filters) against exact object masks.

Blobs are the app's: mask pixels grouped by connectivity of the mask dilated
with an elliptical kernel of ``blob_merge_distance`` (library.Blob.
extract_blobs), kept when area >= min_area and, with fill_ratio > 0, pixel
area / box area >= fill_ratio (library.utils.filter_blobs; max_area off).
group_blobs() computes every group once per frame and distance, so all
min_area x fill_ratio points of that distance share it; the 8-connected
components are computed once per frame and joined per distance.

Per point (distance, min_area, fill_ratio), on the frames of mask_metrics:
- detection and coverage as in mask_metrics, on the pixels of KEPT blobs
  (an object is covered when kept blobs hold >= COVER_SHARE of it);
- a blob holds an object when it has >= PART_SHARE of the object's visible
  pixels [ПРИПУЩЕННЯ]; objects: scored instances with >= MIN_OBJECT_PX
  visible pixels on a scored frame;
- SPLIT: an object held by more than one kept blob; split rate = split
  object-frames / covered object-frames (pieces under PART_SHARE do not
  count, so it is a lower bound);
- MERGE: a kept blob holding more than one object; merge rate = merged
  blob-frames / blob-frames holding an object;
- false blobs: kept blobs touching no object (grown by OBJECT_MARGIN_PX,
  incl. unscored ones), sized by their pixels outside don't-care: SMALL <
  SMALL_COMPONENT_PX <= LARGE (per minute); blobs wholly in don't-care are
  ignored; false pixels = pixels of false blobs on background.  With
  distance 0 and no filters the detections and coverage are the mask
  metric's; false counts may differ (mask_metrics splits components at
  don't-care pixels and counts every false foreground pixel).
"""

from collections import namedtuple

import cv2
import numpy as np

from library.Blob import _dilation_kernel
from tools.opt.size_spec import scored_pixels
from tools.opt.mask_metrics import (CONSECUTIVE, COVER_SHARE, DETECT_WINDOW_S, MIN_OBJECT_PX, SCORED_TIERS,
                                    SMALL_COMPONENT_PX, aggregate as mask_aggregate)

PART_SHARE = 0.1
Point = namedtuple('Point', 'distance min_area fill')


class Groups:
    """Per-group arrays (index = group id; 0 = no group) of one mask and distance;
    ``of_component`` maps each 8-connected mask component to its group."""

    def __init__(self, of_component, count, area, x0, y0, x1, y1):
        self.of_component, self.count = of_component, count
        self.area, self.x0, self.y0, self.x1, self.y1 = area, x0, y0, x1, y1
        box = (x1 - x0) * (y1 - y0)
        self.fill = np.divide(area, box, out=np.zeros(count, np.float64), where=box > 0)

    def kept(self, min_area, fill):
        """Groups the app keeps: extract_blobs(min_area) then filter_blobs(max_area 0, fill)."""
        return self.kept_matrix(np.array([min_area]), np.array([fill]))[0]

    def kept_matrix(self, min_areas, fills):
        """[points x groups] of kept(min_area, fill) per point."""
        keep = self.area[None, :] >= np.maximum(1, min_areas)[:, None]
        keep &= (fills[:, None] <= 0) | (self.fill[None, :] >= fills[:, None])
        keep[:, 0] = False
        return keep


class Components:
    """The 8-connected components of one mask, shared by every grouping distance."""

    def __init__(self, mask):
        self.mask = mask if mask.dtype == np.uint8 else (mask > 0).astype(np.uint8) * 255
        self.count, labels, stats, _ = cv2.connectedComponentsWithStats(self.mask, connectivity=8)
        self.flat = labels.ravel()
        self.foreground = np.flatnonzero(self.flat)
        self.area = stats[:, cv2.CC_STAT_AREA].astype(np.int64)
        self.area[0] = 0
        self.x0 = stats[:, cv2.CC_STAT_LEFT].astype(np.int64)
        self.y0 = stats[:, cv2.CC_STAT_TOP].astype(np.int64)
        self.x1 = self.x0 + stats[:, cv2.CC_STAT_WIDTH]
        self.y1 = self.y0 + stats[:, cv2.CC_STAT_HEIGHT]

    def groups(self, distance):
        """Groups of extract_blobs(mask, distance): components joined by the dilated connectivity."""
        distance = max(0, int(distance))
        if distance == 0:
            of_component, count = np.arange(self.count), self.count
        else:
            count, labels = cv2.connectedComponents(cv2.dilate(self.mask, _dilation_kernel(distance)), connectivity=8)
            of_component = np.zeros(self.count, np.int64)
            of_component[self.flat[self.foreground]] = labels.ravel()[self.foreground]
        area = np.bincount(of_component, weights=self.area, minlength=count).astype(np.int64)
        x0 = np.full(count, np.iinfo(np.int64).max)
        y0 = np.full(count, np.iinfo(np.int64).max)
        x1 = np.zeros(count, np.int64)
        y1 = np.zeros(count, np.int64)
        real = np.arange(1, self.count)
        np.minimum.at(x0, of_component[real], self.x0[real])
        np.minimum.at(y0, of_component[real], self.y0[real])
        np.maximum.at(x1, of_component[real], self.x1[real])
        np.maximum.at(y1, of_component[real], self.y1[real])
        empty = area == 0
        x0[empty] = y0[empty] = x1[empty] = y1[empty] = 0
        return Groups(of_component, count, area, x0, y0, x1, y1)

    def per_group(self, values, groups):
        """Sum per group of a per-component quantity."""
        return np.bincount(groups.of_component, weights=values, minlength=groups.count)


def group_blobs(mask, distance):
    return Components(mask).groups(distance)


class _Detection:
    """mask_metrics._Instance for every object x point at once (vectorized over points)."""

    def __init__(self, metas, window, points):
        self.metas, self.window = metas, window
        objects = len(metas)
        self.first_visible = np.full(objects, -1, np.int64)
        self.window_start = np.full(objects, -1, np.int64)
        self.counted = np.zeros(objects, np.int64)
        self.last_counted = np.full(objects, -(10 ** 9), np.int64)
        self.run = np.zeros((objects, points), np.int64)
        self.covered = np.zeros((objects, points), np.int64)
        self.detected = np.zeros((objects, points), bool)
        self.detected_frame = np.full((objects, points), -1, np.int64)   # detection inside the window
        self.run_frame = np.full((objects, points), -1, np.int64)        # first full run, any time

    def observe(self, frame, visible, covered, scored):
        seen = visible >= MIN_OBJECT_PX
        self.run[~seen] = 0
        self.first_visible[seen & (self.first_visible < 0)] = frame
        if not scored or not seen.any():
            return
        self.window_start[seen & (self.window_start < 0)] = frame
        self.counted[seen] += 1
        self.covered[seen] += covered[seen]
        consecutive = self.last_counted == frame - 1
        self.last_counted[seen] = frame
        run = np.where(covered, np.where(consecutive[:, None], self.run + 1, 1), 0)
        self.run[seen] = run[seen]
        in_window = frame < self.window_start + self.window
        full = np.zeros_like(self.detected)
        full[seen] = self.run[seen] >= CONSECUTIVE
        new = full & ~self.detected & in_window[:, None]
        self.detected_frame[new] = frame
        self.run_frame[full & (self.run_frame < 0)] = frame
        self.detected |= new

    def instances(self, column):
        out = []
        for row, meta in enumerate(self.metas):
            if self.window_start[row] < 0:
                continue
            out.append(dict(meta, first_visible=int(self.first_visible[row]), window_start=int(self.window_start[row]),
                            detected=bool(self.detected[row, column]), covered_frames=int(self.covered[row, column]),
                            detected_frame=_frame(self.detected_frame[row, column]),
                            run_frame=_frame(self.run_frame[row, column]),
                            counted_frames=int(self.counted[row])))
        return out


def _frame(value):
    return None if value < 0 else int(value)


COUNTS = ('small', 'large', 'false_px', 'split_objects', 'covered_objects', 'merged_blobs', 'object_blobs')


class BlobClipScorer:
    """Feed (frame number, mask or None, prepared labels) frame by frame; results() per point."""

    def __init__(self, instances, fps, first_frame, last_frame, points):
        self.fps = float(fps)
        self.first_frame = int(first_frame)
        self.last_frame = None if last_frame is None else int(last_frame)
        scored = {int(label): meta for label, meta in instances.items() if meta.get('tier') in SCORED_TIERS}
        self.labels = sorted(scored)
        self.metas = [scored[label] for label in self.labels]
        self.points = list(points)
        self.detection = _Detection([scored[label] for label in self.labels],
                                    int(round(DETECT_WINDOW_S * self.fps)), len(self.points))
        self.counts = {key: np.zeros(len(self.points), np.int64) for key in COUNTS}
        self.by_distance = {}
        for index, point in enumerate(self.points):
            self.by_distance.setdefault(point.distance, []).append(index)
        self.by_distance = {d: (np.array(i), np.array([self.points[k].min_area for k in i]),
                                np.array([self.points[k].fill for k in i], float))
                            for d, i in self.by_distance.items()}
        self.frames = 0
        self.background_px = 0
        self.multi_object_frames = 0

    def add(self, frame_number, mask, prepared):
        scored = frame_number >= self.first_frame and (self.last_frame is None or frame_number <= self.last_frame)
        visible = np.array([scored_pixels(self.metas[row], prepared.pixels[label], prepared.width)
                            if label in prepared.pixels else 0 for row, label in enumerate(self.labels)], np.int64)
        eligible = (visible >= MIN_OBJECT_PX) & scored
        if scored:
            self.frames += 1
            self.background_px += prepared.background_px
            self.multi_object_frames += int(eligible.sum() >= 2)
        covered = np.zeros((len(self.labels), len(self.points)), bool)
        if scored and mask is not None and (mask > 0).any():       # unscored: observe ignores coverage
            components = Components(mask)
            held_components = np.zeros((len(self.labels), components.count), np.float64)
            for row, label in enumerate(self.labels):
                pixels = prepared.pixels.get(label)
                if pixels is not None:
                    held_components[row] = np.bincount(components.flat[pixels], minlength=components.count)
            held_components[:, 0] = 0
            touching = np.bincount(components.flat[prepared.near.ravel()], minlength=components.count) > 0
            outside = np.bincount(components.flat[~prepared.dontcare.ravel()], minlength=components.count)
            background = np.bincount(components.flat[prepared.background.ravel()], minlength=components.count)
            for distance, (indices, min_areas, fills) in self.by_distance.items():
                groups = components.groups(distance)
                kept = groups.kept_matrix(min_areas, fills)
                held = np.stack([components.per_group(h, groups) for h in held_components]) if len(self.labels) \
                    else np.zeros((0, groups.count))
                covered[:, indices] = held @ kept.T >= COVER_SHARE * visible[:, None]
                if not scored:
                    continue
                self._count(indices, groups, components, kept, held, covered[:, indices], visible, eligible,
                            touching, outside, background)
        self.detection.observe(frame_number, visible, covered, scored)

    def _count(self, indices, groups, components, kept, held, covered, visible, eligible, touching, outside,
               background):
        counts = self.counts
        holds = (held >= PART_SHARE * visible[:, None]) & (held > 0) & eligible[:, None]
        columns = holds.any(0)
        holding = holds[:, columns].astype(np.int64)
        kept_columns = kept[:, columns].astype(np.int64)
        per_object = holding @ kept_columns.T                          # objects x points: kept blobs holding it
        per_blob = kept_columns * holding.sum(0)[None, :]               # points x blobs: objects held
        counts['covered_objects'][indices] += (covered & eligible[:, None]).sum(0)
        counts['split_objects'][indices] += ((per_object >= 2) & covered & eligible[:, None]).sum(0)
        counts['object_blobs'][indices] += (per_blob >= 1).sum(1)
        counts['merged_blobs'][indices] += (per_blob >= 2).sum(1)
        touching_group = components.per_group(touching.astype(np.float64), groups) > 0
        outside_group = components.per_group(outside.astype(np.float64), groups)
        false = ~touching_group & (outside_group > 0)
        small = false & (outside_group < SMALL_COMPONENT_PX)
        large = false & (outside_group >= SMALL_COMPONENT_PX)
        counts['small'][indices] += kept[:, small].sum(1)
        counts['large'][indices] += kept[:, large].sum(1)
        false_px = np.where(false, components.per_group(background.astype(np.float64), groups), 0.0)
        counts['false_px'][indices] += np.rint(kept @ false_px).astype(np.int64)

    def results(self):
        out = {}
        for column, point in enumerate(self.points):
            out[point] = dict({key: int(self.counts[key][column]) for key in COUNTS},
                              instances=self.detection.instances(column), minutes=self.frames / self.fps / 60.0,
                              background_px=self.background_px, multi_object_frames=self.multi_object_frames)
        return out


def aggregate(results):
    """mask_metrics.aggregate plus split and merge rates over clip results of one point."""
    summary = mask_aggregate(results)
    totals = {key: sum(r[key] for r in results) for key in
              ('split_objects', 'covered_objects', 'merged_blobs', 'object_blobs', 'multi_object_frames')}
    summary.update(totals)
    summary['split_rate'] = (totals['split_objects'] / totals['covered_objects'] if totals['covered_objects']
                             else float('nan'))
    summary['merge_rate'] = (totals['merged_blobs'] / totals['object_blobs'] if totals['object_blobs']
                             else float('nan'))
    return summary
