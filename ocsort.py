"""
OC-SORT Tracker Implementation
Adapted from https://github.com/noahcao/OC_SORT (MIT License, Copyright (c) 2021 Yifu Zhang, 2022 Jinkun Cao).
The re-update after a loss (ORU) follows the paper, the original and roboflow/trackers (Apache-2.0); no code was copied
from the latter.

Differences from the original, because the detections are motion blobs from a camera on a weak link (S13 T1, T4):
- time is real: a step of the filter covers the seconds since the last frame, in units of the nominal frame period;
- a blob has no confidence. Every detection counts the same, so what the original does with the score (threshold, BYTE,
  score x direction cost) is left out;
- a small fast object moves further than its own size between two frames: a centre-distance gate helps where IoU is 0.
"""

from __future__ import print_function

import collections

import mkl_compat  # noqa: F401  (must precede numpy import)
import numpy as np
from scipy.optimize import linear_sum_assignment

from motion_confirmer import MotionConfirmer, velocity


def iou_batch(bboxes1, bboxes2):
    """
    From SORT: Computes IOU between two bboxes in the form [x1,y1,x2,y2]
    """
    bboxes2 = np.expand_dims(bboxes2, 0)
    bboxes1 = np.expand_dims(bboxes1, 1)

    xx1 = np.maximum(bboxes1[..., 0], bboxes2[..., 0])
    yy1 = np.maximum(bboxes1[..., 1], bboxes2[..., 1])
    xx2 = np.minimum(bboxes1[..., 2], bboxes2[..., 2])
    yy2 = np.minimum(bboxes1[..., 3], bboxes2[..., 3])
    w = np.maximum(0., xx2 - xx1)
    h = np.maximum(0., yy2 - yy1)
    wh = w * h
    o = wh / ((bboxes1[..., 2] - bboxes1[..., 0]) * (bboxes1[..., 3] - bboxes1[..., 1])
        + (bboxes2[..., 2] - bboxes2[..., 0]) * (bboxes2[..., 3] - bboxes2[..., 1]) - wh)
    return o


def giou_batch(bboxes1, bboxes2):
    bboxes2 = np.expand_dims(bboxes2, 0)
    bboxes1 = np.expand_dims(bboxes1, 1)

    xx1 = np.maximum(bboxes1[..., 0], bboxes2[..., 0])
    yy1 = np.maximum(bboxes1[..., 1], bboxes2[..., 1])
    xx2 = np.minimum(bboxes1[..., 2], bboxes2[..., 2])
    yy2 = np.minimum(bboxes1[..., 3], bboxes2[..., 3])
    w = np.maximum(0., xx2 - xx1)
    h = np.maximum(0., yy2 - yy1)
    wh = w * h
    union = ((bboxes1[..., 2] - bboxes1[..., 0]) * (bboxes1[..., 3] - bboxes1[..., 1])
        + (bboxes2[..., 2] - bboxes2[..., 0]) * (bboxes2[..., 3] - bboxes2[..., 1]) - wh)
    iou = wh / union

    xxc1 = np.minimum(bboxes1[..., 0], bboxes2[..., 0])
    yyc1 = np.minimum(bboxes1[..., 1], bboxes2[..., 1])
    xxc2 = np.maximum(bboxes1[..., 2], bboxes2[..., 2])
    yyc2 = np.maximum(bboxes1[..., 3], bboxes2[..., 3])
    wc = xxc2 - xxc1
    hc = yyc2 - yyc1
    assert ((wc > 0).all() and (hc > 0).all())
    area_enclose = wc * hc
    giou = iou - (area_enclose - union) / area_enclose
    giou = (giou + 1.) / 2.0
    return giou


def diou_batch(bboxes1, bboxes2):
    bboxes2 = np.expand_dims(bboxes2, 0)
    bboxes1 = np.expand_dims(bboxes1, 1)

    xx1 = np.maximum(bboxes1[..., 0], bboxes2[..., 0])
    yy1 = np.maximum(bboxes1[..., 1], bboxes2[..., 1])
    xx2 = np.minimum(bboxes1[..., 2], bboxes2[..., 2])
    yy2 = np.minimum(bboxes1[..., 3], bboxes2[..., 3])
    w = np.maximum(0., xx2 - xx1)
    h = np.maximum(0., yy2 - yy1)
    wh = w * h
    union = ((bboxes1[..., 2] - bboxes1[..., 0]) * (bboxes1[..., 3] - bboxes1[..., 1])
        + (bboxes2[..., 2] - bboxes2[..., 0]) * (bboxes2[..., 3] - bboxes2[..., 1]) - wh)
    iou = wh / union
    centerx1 = (bboxes1[..., 0] + bboxes1[..., 2]) / 2.0
    centery1 = (bboxes1[..., 1] + bboxes1[..., 3]) / 2.0
    centerx2 = (bboxes2[..., 0] + bboxes2[..., 2]) / 2.0
    centery2 = (bboxes2[..., 1] + bboxes2[..., 3]) / 2.0

    inner_diag = (centerx1 - centerx2) ** 2 + (centery1 - centery2) ** 2

    xxc1 = np.minimum(bboxes1[..., 0], bboxes2[..., 0])
    yyc1 = np.minimum(bboxes1[..., 1], bboxes2[..., 1])
    xxc2 = np.maximum(bboxes1[..., 2], bboxes2[..., 2])
    yyc2 = np.maximum(bboxes1[..., 3], bboxes2[..., 3])

    outer_diag = (xxc2 - xxc1) ** 2 + (yyc2 - yyc1) ** 2
    diou = iou - inner_diag / outer_diag

    return (diou + 1) / 2.0


def ciou_batch(bboxes1, bboxes2):
    bboxes2 = np.expand_dims(bboxes2, 0)
    bboxes1 = np.expand_dims(bboxes1, 1)

    xx1 = np.maximum(bboxes1[..., 0], bboxes2[..., 0])
    yy1 = np.maximum(bboxes1[..., 1], bboxes2[..., 1])
    xx2 = np.minimum(bboxes1[..., 2], bboxes2[..., 2])
    yy2 = np.minimum(bboxes1[..., 3], bboxes2[..., 3])
    w = np.maximum(0., xx2 - xx1)
    h = np.maximum(0., yy2 - yy1)
    wh = w * h
    union = ((bboxes1[..., 2] - bboxes1[..., 0]) * (bboxes1[..., 3] - bboxes1[..., 1])
        + (bboxes2[..., 2] - bboxes2[..., 0]) * (bboxes2[..., 3] - bboxes2[..., 1]) - wh)
    iou = wh / union

    centerx1 = (bboxes1[..., 0] + bboxes1[..., 2]) / 2.0
    centery1 = (bboxes1[..., 1] + bboxes1[..., 3]) / 2.0
    centerx2 = (bboxes2[..., 0] + bboxes2[..., 2]) / 2.0
    centery2 = (bboxes2[..., 1] + bboxes2[..., 3]) / 2.0

    inner_diag = (centerx1 - centerx2) ** 2 + (centery1 - centery2) ** 2

    xxc1 = np.minimum(bboxes1[..., 0], bboxes2[..., 0])
    yyc1 = np.minimum(bboxes1[..., 1], bboxes2[..., 1])
    xxc2 = np.maximum(bboxes1[..., 2], bboxes2[..., 2])
    yyc2 = np.maximum(bboxes1[..., 3], bboxes2[..., 3])

    outer_diag = (xxc2 - xxc1) ** 2 + (yyc2 - yyc1) ** 2

    w1 = bboxes1[..., 2] - bboxes1[..., 0]
    h1 = bboxes1[..., 3] - bboxes1[..., 1]
    w2 = bboxes2[..., 2] - bboxes2[..., 0]
    h2 = bboxes2[..., 3] - bboxes2[..., 1]

    h2 = h2 + 1.
    h1 = h1 + 1.
    arctan = np.arctan(w2 / h2) - np.arctan(w1 / h1)
    v = (4 / (np.pi ** 2)) * (arctan ** 2)
    S = 1 - iou
    alpha = v / (S + v)
    ciou = iou - inner_diag / outer_diag - alpha * v

    return (ciou + 1) / 2.0


def normalized_center_distance(bboxes1, bboxes2):
    """Centre distance between two box sets in body lengths.

    Body length is ``max(width, height)`` of the larger box in each pair. This
    keeps narrow objects on the same scale as wide ones and avoids a fixed
    pixel gate that fails for small, fast movers.
    """
    bboxes2 = np.expand_dims(bboxes2, 0)
    bboxes1 = np.expand_dims(bboxes1, 1)

    centerx1 = (bboxes1[..., 0] + bboxes1[..., 2]) / 2.0
    centery1 = (bboxes1[..., 1] + bboxes1[..., 3]) / 2.0
    centerx2 = (bboxes2[..., 0] + bboxes2[..., 2]) / 2.0
    centery2 = (bboxes2[..., 1] + bboxes2[..., 3]) / 2.0

    width1 = np.maximum(0.0, bboxes1[..., 2] - bboxes1[..., 0])
    height1 = np.maximum(0.0, bboxes1[..., 3] - bboxes1[..., 1])
    width2 = np.maximum(0.0, bboxes2[..., 2] - bboxes2[..., 0])
    height2 = np.maximum(0.0, bboxes2[..., 3] - bboxes2[..., 1])
    body = np.maximum(
        np.maximum(width1, height1),
        np.maximum(width2, height2),
    )
    body = np.maximum(body, 1.0)
    distance = np.sqrt(
        (centerx1 - centerx2) ** 2 + (centery1 - centery2) ** 2
    )
    return distance / body


def ct_dist(bboxes1, bboxes2):
    bboxes2 = np.expand_dims(bboxes2, 0)
    bboxes1 = np.expand_dims(bboxes1, 1)

    centerx1 = (bboxes1[..., 0] + bboxes1[..., 2]) / 2.0
    centery1 = (bboxes1[..., 1] + bboxes1[..., 3]) / 2.0
    centerx2 = (bboxes2[..., 0] + bboxes2[..., 2]) / 2.0
    centery2 = (bboxes2[..., 1] + bboxes2[..., 3]) / 2.0

    ct_dist2 = (centerx1 - centerx2) ** 2 + (centery1 - centery2) ** 2

    ct_dist = np.sqrt(ct_dist2)

    if ct_dist.size == 0:
        return ct_dist
    maximum = ct_dist.max()
    if maximum <= 0:
        return np.zeros_like(ct_dist)
    return maximum - ct_dist


ASSO_FUNCS = {
    "iou": iou_batch,
    "giou": giou_batch,
    "ciou": ciou_batch,
    "diou": diou_batch,
    "ct_dist": ct_dist
}


def convert_bbox_to_z(bbox):
    """
    Takes a bounding box in the form [x1,y1,x2,y2] and returns z in the form
      [x,y,s,r] where x,y is the centre of the box and s is the scale/area and r is
      the aspect ratio
    """
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    x = bbox[0] + w / 2.
    y = bbox[1] + h / 2.
    s = w * h
    r = w / float(h + 1e-6)
    return np.array([x, y, s, r]).reshape((4, 1))


def convert_x_to_bbox(x, score=None):
    """
    Takes a bounding box in the centre form [x,y,s,r] and returns it in the form
      [x1,y1,x2,y2] where x1,y1 is the top left and x2,y2 is the bottom right
    """
    w = np.sqrt(x[2] * x[3])
    h = x[2] / w
    if score is None:
        return np.array([x[0] - w / 2., x[1] - h / 2., x[0] + w / 2., x[1] + h / 2.]).reshape((1, 4))
    else:
        return np.array([x[0] - w / 2., x[1] - h / 2., x[0] + w / 2., x[1] + h / 2., score]).reshape((1, 5))


def speed_direction(bbox1, bbox2):
    cx1, cy1 = (bbox1[0] + bbox1[2]) / 2.0, (bbox1[1] + bbox1[3]) / 2.0
    cx2, cy2 = (bbox2[0] + bbox2[2]) / 2.0, (bbox2[1] + bbox2[3]) / 2.0
    speed = np.array([cy2 - cy1, cx2 - cx1])
    norm = np.sqrt((cy2 - cy1) ** 2 + (cx2 - cx1) ** 2) + 1e-6
    return speed / norm


def linear_assignment(cost_matrix):
    try:
        import lap
        _, x, y = lap.lapjv(cost_matrix, extend_cost=True)
        return np.array([[y[i], i] for i in x if i >= 0])
    except ImportError:
        from scipy.optimize import linear_sum_assignment
        x, y = linear_sum_assignment(cost_matrix)
        return np.array(list(zip(x, y)))


def speed_direction_batch(dets, tracks):
    tracks = tracks[..., np.newaxis]
    CX1, CY1 = (dets[:, 0] + dets[:, 2]) / 2.0, (dets[:, 1] + dets[:, 3]) / 2.0
    CX2, CY2 = (tracks[:, 0] + tracks[:, 2]) / 2.0, (tracks[:, 1] + tracks[:, 3]) / 2.0
    dx = CX1 - CX2
    dy = CY1 - CY2
    norm = np.sqrt(dx ** 2 + dy ** 2) + 1e-6
    dx = dx / norm
    dy = dy / norm
    return dy, dx


def _filter_matches(matched_indices, iou_matrix, iou_threshold, num_dets, num_trks):
    if matched_indices.shape[0] > 0:
        unmatched_dets = np.setdiff1d(np.arange(num_dets), matched_indices[:, 0])
        unmatched_trks = np.setdiff1d(np.arange(num_trks), matched_indices[:, 1])
        iou_vals = iou_matrix[matched_indices[:, 0], matched_indices[:, 1]]
        low_iou_mask = iou_vals < iou_threshold
        unmatched_dets = np.concatenate([unmatched_dets, matched_indices[low_iou_mask, 0]])
        unmatched_trks = np.concatenate([unmatched_trks, matched_indices[low_iou_mask, 1]])
        matches = matched_indices[~low_iou_mask]
    else:
        unmatched_dets = np.arange(num_dets)
        unmatched_trks = np.arange(num_trks)
        matches = np.empty((0, 2), dtype=int)
    return matches, unmatched_dets.astype(int), unmatched_trks.astype(int)


def associate(
    detections,
    trackers,
    iou_threshold,
    velocities,
    previous_obs,
    vdc_weight,
    center_gate_bodies=0.0,
    gates=None,
):
    if len(trackers) == 0:
        return np.empty((0, 2), dtype=int), np.arange(len(detections)), np.empty((0, 5), dtype=int)

    Y, X = speed_direction_batch(detections, previous_obs)
    inertia_Y, inertia_X = velocities[:, 0], velocities[:, 1]
    inertia_Y = inertia_Y[:, np.newaxis]
    inertia_X = inertia_X[:, np.newaxis]
    diff_angle_cos = inertia_X * X + inertia_Y * Y
    diff_angle_cos = np.clip(diff_angle_cos, a_min=-1, a_max=1)
    diff_angle = np.arccos(diff_angle_cos)
    diff_angle = (np.pi / 2.0 - np.abs(diff_angle)) / np.pi

    valid_mask = np.any(velocities != 0, axis=1).astype(np.float64)      # no direction before the second sight

    iou_matrix = iou_batch(detections, trackers)
    if center_gate_bodies > 0:
        # Centre-distance fallback for fast or narrow objects: IoU can be zero
        # even when the detection is only a fraction of a body length away from
        # its predicted track.  Keep the IoU score where it already qualifies,
        # and give qualifying fallback pairs a score between the IoU threshold
        # and 1.0 so the existing Hungarian matcher and filter stay unchanged.
        distances = normalized_center_distance(detections, trackers)
        gate = np.full(len(trackers), float(center_gate_bodies)) if gates is None else np.asarray(gates, dtype=np.float64)
        gate = gate[np.newaxis, :]
        fallback = (distances <= gate) & (iou_matrix < iou_threshold)
        fallback_scores = (
            iou_threshold
            + (1.0 - iou_threshold)
            * (1.0 - distances / np.maximum(gate, 1e-6))
        )
        iou_matrix = np.where(
            fallback,
            np.maximum(iou_matrix, fallback_scores),
            iou_matrix,
        )
    valid_mask = valid_mask[:, np.newaxis]

    angle_diff_cost = (valid_mask * diff_angle) * vdc_weight
    angle_diff_cost = angle_diff_cost.T

    if min(iou_matrix.shape) > 0:
        a = (iou_matrix > iou_threshold).astype(np.int32)
        if a.sum(1).max() == 1 and a.sum(0).max() == 1:
            matched_indices = np.stack(np.where(a), axis=1)
        else:
            matched_indices = linear_assignment(-(iou_matrix + angle_diff_cost))
    else:
        matched_indices = np.empty(shape=(0, 2))

    return _filter_matches(matched_indices, iou_matrix, iou_threshold, len(detections), len(trackers))


class KalmanFilterNew:
    """Constant-velocity Kalman filter of a box (x, y, area, aspect, and the speeds of the first three)."""

    def __init__(self, dim_x=7, dim_z=4):
        self.x = np.zeros((dim_x, 1))
        self.P = np.eye(dim_x)
        self.Q = np.eye(dim_x)
        self.F = np.eye(dim_x)
        self.H = np.eye(dim_z, dim_x)
        self.R = np.eye(dim_z)
        self._I = np.eye(dim_x)
        self._frozen = None

    def predict(self, step=1.0):
        """``step``: frame periods since the last frame (1.0 without lost frames)."""
        self.F[0, 4] = self.F[1, 5] = self.F[2, 6] = step
        if self.x[6, 0] * step + self.x[2, 0] <= 0:
            self.x[6] = 0.0
        self.x = self.F @ self.x
        self.P = self.F @ self.P @ self.F.T + self.Q * step

    def update(self, z):
        z = np.asarray(z, dtype=np.float64).reshape((4, 1))
        pht = self.P @ self.H.T
        gain = pht @ np.linalg.inv(self.H @ pht + self.R)
        self.x = self.x + gain @ (z - self.H @ self.x)
        rest = self._I - gain @ self.H
        self.P = rest @ self.P @ rest.T + gain @ self.R @ gain.T

    def freeze(self, state):
        """Keep the state of the last real sight: everything predicted after it is a guess."""
        self._frozen = state

    def unfreeze(self, steps, path):
        """ORU: the object is found again. Go back to its last real sight and walk the straight way to the new one
        (``path``: a box per virtual frame, ``steps``: their lengths), so the speed is that of the way really gone and
        not the error the blind prediction has piled up."""
        if self._frozen is None:
            return False
        self.x, self.P = self._frozen
        self._frozen = None
        for step, box in zip(steps, path):
            self.predict(step)
            self.update(box)
        return True


class KalmanBoxTracker:
    count = 0
    ORU_STEPS = 24                       # virtual frames of the longest way that is rebuilt

    def __init__(self, bbox, delta_t=3, now=0.0, fps=25.0, history_s=2.1):
        self.kf = KalmanFilterNew(dim_x=7, dim_z=4)
        self.kf.R[2:, 2:] *= 10.
        self.kf.P[4:, 4:] *= 1000.
        self.kf.P *= 10.
        self.kf.Q[-1, -1] *= 0.01
        self.kf.Q[4:, 4:] *= 0.01
        box = np.asarray(bbox, dtype=np.float64)[:4]
        self.kf.x[:4] = convert_bbox_to_z(box)
        self.id = KalmanBoxTracker.count
        KalmanBoxTracker.count += 1
        self.fps, self.history_s, self.delta_t = float(fps), float(history_s), delta_t
        # the detection that creates the track is its first hit
        self.hits = 1
        self.missed = 0                  # analysed frames without a blob
        # confirmation is sticky: a coasting track stays confirmed until it is retired
        self.confirmed = False
        self.metrics = {}
        self.last_observation = box
        self.born = now
        self.times, self.boxes = collections.deque([now]), collections.deque([tuple(box)])
        self.velocity = None             # unit direction (dy, dx) over the last delta_t frames
        self._predicted_at = now

    def earlier_box(self, now):
        """The box about ``delta_t`` frame periods ago, else the last one."""
        wanted = now - (self.delta_t + 0.5) / self.fps
        for t, box in zip(self.times, self.boxes):
            if t >= wanted:
                return box
        return self.boxes[-1]

    def update(self, bbox, now):
        if bbox is None:
            if self.missed == 0:
                self.kf.freeze(self._last_state)
            self.missed += 1
            return
        box = np.asarray(bbox, dtype=np.float64)[:4]
        self.velocity = speed_direction(self.earlier_box(now), box)
        gap = max(now - self.times[-1], 1e-6) * self.fps         # in frame periods
        rebuilt = False
        if gap > 1.5:
            if self.missed == 0:                                # frames were lost, not the object
                self.kf.freeze(self._last_state)
            count = int(min(max(2, round(gap)), self.ORU_STEPS))
            shares = [(i + 1) / count for i in range(count)]
            path = [convert_bbox_to_z(self.last_observation + share * (box - self.last_observation)) for share in shares]
            rebuilt = self.kf.unfreeze([gap / count] * count, path)
        if not rebuilt:
            self.kf.update(convert_bbox_to_z(box))
        self._last_state = (self.kf.x.copy(), self.kf.P.copy())
        self.last_observation = box
        self.times.append(now)
        self.boxes.append(tuple(box))
        while self.times[0] < now - self.history_s or len(self.times) > 256:
            self.times.popleft()
            self.boxes.popleft()
        self.missed = 0
        self.hits += 1

    def predict(self, now):
        if self.hits == 1 and self.missed == 0:
            self._last_state = (self.kf.x.copy(), self.kf.P.copy())
        self.kf.predict(max(now - self._predicted_at, 0.0) * self.fps)
        self._predicted_at = now
        return self.get_state()

    def get_state(self):
        return convert_x_to_bbox(self.kf.x)

    def speed(self):
        """Centre speed in px/s from the observations, as the simple tracker measures it."""
        return velocity(self.times, self.boxes)


class OCSort:
    """
    OC-SORT tracker over motion blobs.

    Parameters:
        max_age: analysed frames a track is kept without a blob
        min_hits: observations a track needs before it can be confirmed
        iou_threshold: overlap needed for an association
        delta_t: frame periods over which the direction of motion is taken
        asso_func: overlap measure of the second round ('iou', 'giou', 'ciou', 'diou', 'ct_dist')
        inertia: weight of keeping the direction
        center_gate_bodies: centre distance, in body lengths, that also associates when boxes do not overlap
    """

    BLIND_S = 3.0                 # unseen for longer in real time: the object memory looks for it, not this track
    GATE_PERIODS = 3.0            # the centre gate grows with the time since the last sight, up to this many frames
    FIRST_GATE_BODIES = 2.5       # one sight only: no speed yet, so a fast object needs the wide gate

    def __init__(self, max_age=30, min_hits=3, iou_threshold=0.3, delta_t=3, asso_func="iou", inertia=0.2,
                 motion_confirmer=None, center_gate_bodies=0.0):
        self.max_age = max_age
        self.min_hits = min_hits
        self.motion_confirmer = motion_confirmer or MotionConfirmer(min_hits=min_hits)
        self.iou_threshold = iou_threshold
        self.trackers = []
        self.frame_count = 0
        self.delta_t = delta_t
        self.asso_func = ASSO_FUNCS[asso_func]
        self.inertia = inertia
        self.center_gate_bodies = float(center_gate_bodies)
        self._now = None

    def _gates(self, tracks, now):
        """Centre gate of each track in body lengths: wider while its speed is unknown and after a gap."""
        if self.center_gate_bodies <= 0:
            return np.zeros(len(tracks))
        fps = self.motion_confirmer.fps
        return np.array([
            max(self.center_gate_bodies, self.FIRST_GATE_BODIES if track.hits == 1 else 0.0)
            * min(max((now - track.times[-1]) * fps, 1.0), self.GATE_PERIODS) for track in tracks])

    def update(self, dets, now=None):
        """``dets``: [[x1, y1, x2, y2], ...] of this frame, ``now`` its time in seconds. Returns
        [[x1, y1, x2, y2, id], ...] of the confirmed tracks, coasting ones too."""
        if dets is None:
            return np.empty((0, 5))
        fps = self.motion_confirmer.fps
        self.frame_count += 1
        if now is None:
            now = self.frame_count / fps
        if self._now is not None and now <= self._now:
            now = self._now + 1.0 / fps
        self._now = now
        dets = np.asarray(dets, dtype=np.float64)
        dets = dets[:, :4] if dets.size else np.empty((0, 4))

        self.trackers = [t for t in self.trackers if now - t.times[-1] <= self.BLIND_S]
        predicted = [track.predict(now)[0] for track in self.trackers]
        alive = [i for i, box in enumerate(predicted) if np.all(np.isfinite(box))]
        self.trackers = [self.trackers[i] for i in alive]
        trks = np.array([predicted[i] for i in alive]).reshape(-1, 4)
        gates = self._gates(self.trackers, now)

        # first round: predicted boxes, overlap or centre distance, plus keeping the direction
        if len(dets) and len(trks):
            matched, unmatched_dets, unmatched_trks = associate(
                dets, trks, self.iou_threshold,
                np.array([t.velocity if t.velocity is not None else (0.0, 0.0) for t in self.trackers]),
                np.array([t.earlier_box(now) for t in self.trackers]),
                self.inertia, self.center_gate_bodies, gates)
        else:
            matched, unmatched_dets, unmatched_trks = [], np.arange(len(dets)), np.arange(len(trks))
        for d, t in matched:
            self.trackers[t].update(dets[d], now)

        # second round (OCR): what is left, against the last real sight instead of the prediction
        if len(unmatched_dets) and len(unmatched_trks):
            left = dets[unmatched_dets]
            last = np.array([self.trackers[t].last_observation for t in unmatched_trks])
            score = np.array(self.asso_func(left, last))
            near = normalized_center_distance(left, last) <= gates[unmatched_trks][np.newaxis, :]
            score = np.where(near, np.maximum(score, self.iou_threshold + 1e-3), score)
            if score.max() > self.iou_threshold:
                done_dets, done_trks = [], []
                for i, j in linear_assignment(-score):
                    if score[i, j] < self.iou_threshold:
                        continue
                    self.trackers[unmatched_trks[j]].update(dets[unmatched_dets[i]], now)
                    done_dets.append(unmatched_dets[i])
                    done_trks.append(unmatched_trks[j])
                unmatched_dets = np.setdiff1d(unmatched_dets, done_dets)
                unmatched_trks = np.setdiff1d(unmatched_trks, done_trks)
        for t in unmatched_trks:
            self.trackers[t].update(None, now)

        confirmer = self.motion_confirmer
        for d in unmatched_dets:
            self.trackers.append(KalmanBoxTracker(dets[d], delta_t=self.delta_t, now=now, fps=fps,
                                                  history_s=confirmer.history_s))
        for track in self.trackers:
            if track.confirmed or track.missed or len(track.times) < confirmer.required_observations:
                continue
            track.metrics = confirmer.metrics(track.boxes, track.times)
            track.confirmed = track.metrics['confirmed']
        self.trackers = [t for t in self.trackers if t.missed < self.max_age]
        rows = [np.append(t.last_observation, t.id + 1) for t in self.trackers if t.confirmed]
        return np.array(rows) if rows else np.empty((0, 5))

    def reset(self):
        """Reset tracker state without reusing track IDs."""
        self.trackers = []
        self.frame_count = 0
        self._now = None

    def get_confirmed_count(self):
        """Return number of confirmed tracks that have not been retired."""
        return sum(1 for trk in self.trackers if trk.confirmed)

    def get_alive_confirmed_tracks(self):
        """{id: {'box', 'coasting'}} of confirmed, non-retired tracks, including coasting ones."""
        return {trk.id + 1: {'box': tuple(float(v) for v in trk.last_observation), 'coasting': trk.missed > 0}
                for trk in self.trackers if trk.confirmed}
