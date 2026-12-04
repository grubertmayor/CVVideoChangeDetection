"""Frozen reference copy of the trackers before the noisy-frame optimization.

Copied verbatim from frame_processor.py at commit 4240e6c (classes
StickyIdentityTracker and SimpleTracker).  Tests run it next to the
optimized classes and require identical tracks, alerts and ids.  Do not edit.
"""

from collections import deque

from motion_confirmer import MotionConfirmer


class StickyIdentityTracker:
    """Keep one alert identity across tracker gaps and box splits.

    The native trackers may retire an id while the physical object is still
    visible, or split one merged blob into several fresh raw tracks.  Counting
    those raw ids as new events creates duplicate alerts.  This class maps raw
    tracks back to a retained identity by size-normalised centre continuity,
    keeps the identity confirmed while it is alive, and re-runs the shared
    statistical gate on the combined history when a raw id changes.  It never
    filters an alert by IoU or proximity alone: it only preserves identity.
    """

    MATCH_BODIES = 1.5
    # A raw-id handover is only trusted for a short tracker gap.  Longer gaps
    # are treated as a new physical object so a delayed second object cannot
    # inherit the first object's alert identity.
    HANDOVER_GAP_FRAMES = 10

    def __init__(self, max_age=15, confirmer=None):
        self.max_age = max(1, int(max_age))
        self.confirmer = confirmer if confirmer is not None else MotionConfirmer()
        self.reset()

    def reset(self):
        self.identities = {}
        self._raw_to_id = {}
        self._next_id = 1
        self._frame_decisions = []
        self.alert_details = []
        self.confirmed_tracks = {}
        self.active_ids = []

    @staticmethod
    def _center(box):
        return ((float(box[0]) + float(box[2])) / 2.0,
                (float(box[1]) + float(box[3])) / 2.0)

    @staticmethod
    def _body(box):
        return max(abs(float(box[2]) - float(box[0])),
                   abs(float(box[3]) - float(box[1])))

    @classmethod
    def _predict_box(cls, frames, frame_index):
        items = sorted(
            (int(frame), tuple(box))
            for frame, box in frames.items()
            if box is not None
        )
        if not items:
            return None
        last_frame, last_box = items[-1]
        center = cls._center(last_box)
        velocity = (0.0, 0.0)
        if len(items) >= 2:
            previous_frame, previous_box = items[-2]
            elapsed = max(1, last_frame - previous_frame)
            previous_center = cls._center(previous_box)
            velocity = (
                (center[0] - previous_center[0]) / elapsed,
                (center[1] - previous_center[1]) / elapsed,
            )
        delta = max(0, int(frame_index) - last_frame)
        return (
            last_box[0] + velocity[0] * delta,
            last_box[1] + velocity[1] * delta,
            last_box[2] + velocity[0] * delta,
            last_box[3] + velocity[1] * delta,
        )

    @classmethod
    def _identity_distance(cls, frames, frame_index, box):
        predicted = cls._predict_box(frames, frame_index)
        if predicted is None or box is None:
            return float('inf')
        first = cls._center(predicted)
        second = cls._center(box)
        distance = ((first[0] - second[0]) ** 2 +
                    (first[1] - second[1]) ** 2) ** 0.5
        body = max(cls._body(predicted), cls._body(box), 1.0)
        return distance / body

    def _retain_frames(self, frames):
        limit = max(self.confirmer.stat_window_max + 2, 4)
        ordered = sorted(frames, key=lambda value: int(value))
        return {frame: frames[frame] for frame in ordered[-limit:]}

    def _metrics(self, frames, frame_index):
        window = max(self.confirmer.stat_window_max, self.confirmer.min_hits)
        first = int(frame_index) - window + 1
        indices = list(range(first, int(frame_index) + 1))
        boxes = [frames.get(index) for index in indices]
        return self.confirmer.metrics(boxes, indices)

    @staticmethod
    def _diagnostic_metrics(metrics):
        body = float(metrics.get('body', 0.0))
        speed = float(metrics.get('speed', 0.0))
        return {
            't_stat': float(metrics.get('t_stat', 0.0)),
            'net_body': float(metrics.get('net_body', 0.0)),
            'straightness': float(metrics.get('straightness', 0.0)),
            'max_step': float(metrics.get('max_step', 0.0)),
            'speed': speed,
            'body': body,
            'speed_body_frame': speed / body if body > 0.0 else 0.0,
            'conditions': dict(metrics.get('conditions') or {}),
            'reason': metrics.get('reason', 'insufficient_history'),
            'points': int(metrics.get('points', 0)),
        }

    def _is_confirmed(self, frames, frame_index, continuation):
        return bool(self._metrics(frames, frame_index)['confirmed'])

    def observe(
        self, raw_id, box, frames, frame_index, raw_confirmed, coasting=False
    ):
        """Observe one raw track and return its effective alert decision."""
        frame_index = int(frame_index)
        raw_id = None if raw_id is None else int(raw_id)
        identity = None
        continuation = False
        if raw_id is not None and raw_id in self._raw_to_id:
            identity = self.identities[self._raw_to_id[raw_id]]
            continuation = raw_id in identity['continued_raw_ids']
        else:
            best_score = None
            for candidate in self.identities.values():
                if frame_index - candidate['last_frame'] > self.max_age:
                    continue
                if (
                    frame_index - candidate['last_box_frame']
                    > self.HANDOVER_GAP_FRAMES
                ):
                    continue
                if (
                    candidate['last_frame'] == frame_index
                    and candidate['had_box_this_frame']
                ):
                    continue
                score = self._identity_distance(
                    candidate['frames'], frame_index, box
                )
                if score > self.MATCH_BODIES:
                    continue
                if best_score is None or score < best_score:
                    best_score = score
                    identity = candidate
            continuation = identity is not None

        if identity is None:
            canonical_id = self._next_id
            self._next_id += 1
            identity = {
                'id': canonical_id,
                'raw_id': raw_id,
                'frames': {},
                'box': None,
                'last_frame': frame_index,
                'last_box_frame': frame_index,
                'confirmed': False,
                'ever_confirmed': False,
                'continued_raw_ids': set(),
                'had_box_this_frame': False,
            }
            self.identities[canonical_id] = identity
        else:
            canonical_id = identity['id']
            identity['raw_id'] = raw_id if raw_id is not None else identity['raw_id']
            identity['last_frame'] = frame_index

        merged = dict(identity['frames'])
        for observed_frame, observed_box in (frames or {}).items():
            if observed_box is not None:
                merged[int(observed_frame)] = tuple(observed_box)
        identity['had_box_this_frame'] = not coasting and box is not None
        if identity['had_box_this_frame']:
            merged[frame_index] = tuple(box)
            identity['box'] = tuple(box)
            identity['last_box_frame'] = frame_index
        identity['frames'] = self._retain_frames(merged)
        if raw_id is not None:
            self._raw_to_id[raw_id] = canonical_id
            if continuation:
                identity['continued_raw_ids'].add(raw_id)

        already_confirmed = identity['ever_confirmed']
        metrics = {}
        if already_confirmed:
            confirmed = True
        elif continuation:
            metrics = self._metrics(identity['frames'], frame_index)
            confirmed = bool(metrics['confirmed'])
        else:
            confirmed = bool(raw_confirmed)
            if confirmed:
                # Raw confirmation already happened in the native tracker;
                # recompute the shared statistics here only for diagnostics.
                metrics = self._metrics(identity['frames'], frame_index)
        if confirmed:
            identity['confirmed'] = True
            identity['ever_confirmed'] = True

        first_confirmation = confirmed and not already_confirmed
        if already_confirmed:
            reason = 'same identity'
        elif first_confirmation and continuation:
            reason = 'sticky continuation from raw {}'.format(raw_id)
        elif first_confirmation:
            reason = 'new object'
        else:
            reason = 'candidate'

        decision = {
            'id': canonical_id,
            'raw_id': raw_id,
            'box': identity['box'],
            'frame': frame_index,
            'confirmed': confirmed,
            'new': first_confirmation,
            'coasting': bool(coasting or box is None),
            'reason': reason,
            'metrics': self._diagnostic_metrics(metrics),
        }
        self._frame_decisions.append(decision)
        self.alert_details.append({
            'frame': frame_index,
            'id': canonical_id,
            'raw_id': raw_id,
            'box': identity['box'],
            'reason': reason,
            'confirmed': confirmed,
            'new': first_confirmation,
            'active_ids': [],
            'metrics': decision['metrics'],
        })
        return decision

    def finish_frame(self, frame_index):
        """Close one frame and retire identities older than ``max_age``."""
        frame_index = int(frame_index)
        self.confirmed_tracks = {
            decision['id']: decision['box']
            for decision in self._frame_decisions
            if decision['confirmed'] and not decision['coasting']
            and decision['box'] is not None
        }
        self.active_ids = sorted({
            decision['id'] for decision in self._frame_decisions
            if decision['confirmed']
        })
        for detail in self.alert_details:
            if detail['frame'] == frame_index:
                detail['active_ids'] = list(self.active_ids)

        for identity_id, identity in list(self.identities.items()):
            if frame_index - identity['last_frame'] <= self.max_age:
                continue
            self.identities.pop(identity_id, None)
            for raw_id, mapped_id in list(self._raw_to_id.items()):
                if mapped_id == identity_id:
                    self._raw_to_id.pop(raw_id, None)
        self._frame_decisions = []
        return self.confirmed_tracks


class SimpleTracker:
    """IoU tracker with velocity-assisted association and motion confirmation."""

    def __init__(self):
        self.tracks = []
        self.next_id = 1
        self.max_age = 15
        self.frame_width = 640
        self.frame_height = 480
        self.iou_threshold = 0.3
        self.ioumin_threshold = 0.2
        self.confirm_n = 3
        self.confirm_m = 5
        self.center_gate = 2.5
        self.motion_confirmer = MotionConfirmer(min_hits=self.confirm_n)
        self._frame_idx = 0
        self._confirmed_tracks = {}
        self._newly_confirmed_ids = []

    def configure(
        self,
        iou_threshold,
        ioumin_threshold,
        confirm_n,
        confirm_m,
        displacement_pct=None,
        max_age=None,
        center_gate=2.5,
        motion_window=None,
        path_efficiency=None,
        direction_consistency=None,
        min_displacement_bodies=None,
        min_size_growth=None,
        size_growth_cv=None,
        stillness_bodies=None,
        gating_factor=None,
        net_displacement_pct=None,
        size_change_weight=None,
        t_stat_min=None,
        straightness_min=None,
        stat_window_min=None,
        stat_window_max=None,
        sigma_floor_px=None,
        max_step_bodies=None,
        fps=None,
    ):
        """Configure association and the shared statistical motion gate.

        Legacy heuristic, percent-of-diagonal and additive-size arguments are
        accepted for old callers but deliberately ignored.
        """
        self.iou_threshold = iou_threshold
        self.ioumin_threshold = ioumin_threshold
        self.confirm_n = max(1, int(confirm_n))
        self.confirm_m = max(self.confirm_n, int(confirm_m))
        self.center_gate = max(0.01, float(center_gate))
        self.motion_confirmer.configure(
            min_hits=self.confirm_n,
            min_displacement_bodies=min_displacement_bodies,
            min_size_growth=min_size_growth,
            size_growth_cv=size_growth_cv,
            stillness_bodies=stillness_bodies,
            t_min=t_stat_min,
            straightness_min=straightness_min,
            stat_window_min=stat_window_min,
            stat_window_max=stat_window_max,
            sigma_floor_px=sigma_floor_px,
            max_step_bodies=max_step_bodies,
            fps=fps,
        )
        if max_age is not None:
            self.max_age = max(1, int(max_age))
        history_length = max(self.confirm_m, self.motion_confirmer.stat_window_max)
        for track in self.tracks:
            for key in ('history', 'positions', 'frames'):
                track[key] = deque(track[key], maxlen=history_length)

    def set_frame_size(self, width, height):
        self.frame_width = width
        self.frame_height = height
        self.motion_confirmer.configure(frame_size=(width, height))

    def set_capture_fps(self, fps):
        """Scale confirmation windows and noise floor to the capture rate."""
        if fps and fps > 0:
            self.motion_confirmer.configure(fps=float(fps))
            history_length = max(
                self.confirm_m, self.motion_confirmer.stat_window_max
            )
            for track in self.tracks:
                for key in ('history', 'positions', 'frames'):
                    track[key] = deque(track[key], maxlen=history_length)

    def reset(self):
        self.tracks = []
        self.next_id = 1
        self._frame_idx = 0
        self._confirmed_tracks = {}
        self._newly_confirmed_ids = []

    @staticmethod
    def _center(box):
        return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)

    @staticmethod
    def _distance(first, second):
        return ((first[0] - second[0]) ** 2 + (first[1] - second[1]) ** 2) ** 0.5

    @staticmethod
    def _area(box):
        return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])

    def _iou(self, box1, box2):
        x1 = max(box1[0], box2[0])
        y1 = max(box1[1], box2[1])
        x2 = min(box1[2], box2[2])
        y2 = min(box1[3], box2[3])
        inter = max(0, x2 - x1) * max(0, y2 - y1)
        area1 = (box1[2] - box1[0]) * (box1[3] - box1[1])
        area2 = (box2[2] - box2[0]) * (box2[3] - box2[1])
        union = area1 + area2 - inter
        return inter / union if union > 0 else 0

    def _ioumin(self, box1, box2):
        x1 = max(box1[0], box2[0])
        y1 = max(box1[1], box2[1])
        x2 = min(box1[2], box2[2])
        y2 = min(box1[3], box2[3])
        inter = max(0, x2 - x1) * max(0, y2 - y1)
        area1 = (box1[2] - box1[0]) * (box1[3] - box1[1])
        area2 = (box2[2] - box2[0]) * (box2[3] - box2[1])
        return inter / min(area1, area2) if min(area1, area2) > 0 else 0

    def _new_track(self, box, frame_idx):
        history_length = max(self.confirm_m, self.motion_confirmer.stat_window_max)
        track = {
            'id': self.next_id,
            'box': tuple(box),
            'history': deque(maxlen=history_length),
            'positions': deque(maxlen=history_length),
            'frames': deque(maxlen=history_length),
            'missed': 0,
            'confirmed': False,
            'start_center': self._center(box),
            'velocity': None,
            'last_frame': frame_idx,
        }
        self.next_id += 1
        self._record_hit(track, box, frame_idx)
        return track

    def _last_valid_position(self, track):
        for box, frame_idx in zip(reversed(track['positions']), reversed(track['frames'])):
            if box is not None:
                return box, frame_idx
        return track['box'], track['last_frame']

    def _record_hit(self, track, box, frame_idx):
        previous_box, previous_frame = self._last_valid_position(track)
        if frame_idx > previous_frame:
            previous_center = self._center(previous_box)
            current_center = self._center(box)
            delta = frame_idx - previous_frame
            track['velocity'] = (
                (current_center[0] - previous_center[0]) / delta,
                (current_center[1] - previous_center[1]) / delta,
            )
        track['box'] = tuple(box)
        track['last_frame'] = frame_idx
        track['missed'] = 0
        track['history'].append(True)
        track['positions'].append(tuple(box))
        track['frames'].append(frame_idx)

    def _record_miss(self, track, frame_idx):
        track['missed'] += 1
        track['history'].append(False)
        track['positions'].append(None)
        track['frames'].append(frame_idx)

    def _predict_box(self, track, frame_idx):
        box, last_frame = self._last_valid_position(track)
        velocity = track.get('velocity')
        if velocity is None or frame_idx <= last_frame:
            return box
        delta = frame_idx - last_frame
        return (
            box[0] + velocity[0] * delta,
            box[1] + velocity[1] * delta,
            box[2] + velocity[0] * delta,
            box[3] + velocity[1] * delta,
        )

    def _match_score(self, track, box, frame_idx):
        predicted = self._predict_box(track, frame_idx)
        center_distance = self._distance(self._center(predicted), self._center(box))
        size = max(
            predicted[2] - predicted[0], predicted[3] - predicted[1],
            box[2] - box[0], box[3] - box[1],
        )
        # A fast object can move more than one box width between frames. Scale
        # the centre gate by the frame-number delta so skipped frames never
        # cause an existing track to be replaced by a new identity.
        elapsed = max(1, frame_idx - self._last_valid_position(track)[1])
        gate = max(self.center_gate * size, 8.0) * min(elapsed, 30)
        if center_distance > gate:
            return None
        iou = self._iou(predicted, box)
        ioumin = self._ioumin(predicted, box)
        overlap_score = max(iou, ioumin)
        if iou < self.iou_threshold and ioumin < self.ioumin_threshold:
            overlap_score = min(overlap_score, self.iou_threshold / 2.0)
        return overlap_score + (1.0 - center_distance / gate)

    def _is_confirmed(self, track):
        if track['confirmed']:
            return True
        # Rebuild a frame-aligned history: missing detections stay as None so
        # the shared MotionConfirmer can see pauses and gaps correctly.
        observed = dict(zip(track['frames'], track['positions']))
        last_frame = track['frames'][-1]
        first_frame = last_frame - self.motion_confirmer.stat_window_max + 1
        frames = list(range(first_frame, last_frame + 1))
        boxes = [observed.get(frame_idx) for frame_idx in frames]
        return self.motion_confirmer.is_confirmed(boxes, frames)

    def update(self, boxes, frame_idx=None):
        if frame_idx is None:
            self._frame_idx += 1
            frame_idx = self._frame_idx
        else:
            frame_idx = int(frame_idx)
            self._frame_idx = frame_idx

        candidates = []
        for track_index, track in enumerate(self.tracks):
            for box_index, box in enumerate(boxes):
                score = self._match_score(track, box, frame_idx)
                if score is not None:
                    candidates.append((score, track_index, box_index))

        candidates.sort(reverse=True)
        matched_tracks = set()
        matched_boxes = set()
        for _, track_index, box_index in candidates:
            if track_index in matched_tracks or box_index in matched_boxes:
                continue
            self._record_hit(self.tracks[track_index], boxes[box_index], frame_idx)
            matched_tracks.add(track_index)
            matched_boxes.add(box_index)

        for index, track in enumerate(self.tracks):
            if index not in matched_tracks:
                self._record_miss(track, frame_idx)

        for box_index, box in enumerate(boxes):
            if box_index not in matched_boxes:
                self.tracks.append(self._new_track(box, frame_idx))

        self.tracks = [
            track for track in self.tracks
            if track['missed'] < self.max_age or track['history'][-1]
        ]

        previous_ids = {
            track['id'] for track in self.tracks if track['confirmed']
        }
        for track in self.tracks:
            if self._is_confirmed(track):
                track['confirmed'] = True

        visible = [
            track for track in self.tracks
            if track['confirmed'] and track['history'][-1]
        ]
        self._confirmed_tracks = {track['id']: tuple(track['box']) for track in visible}
        self._newly_confirmed_ids = [
            track['id'] for track in visible if track['id'] not in previous_ids
        ]
        return [track['id'] for track in visible]

    def get_confirmed_count(self):
        return sum(1 for t in self.tracks if t['confirmed'])

    def get_alive_confirmed_tracks(self):
        """Confirmed, non-retired tracks, including coasting tracks."""
        return {
            track['id']: {
                'box': tuple(track['box']),
                'coasting': not track['history'][-1],
            }
            for track in self.tracks
            if track['confirmed']
        }

    def get_confirmed_tracks(self):
        return dict(self._confirmed_tracks)

    def get_confirmed_boxes(self):
        return list(self._confirmed_tracks.values())

    def get_newly_confirmed_ids(self):
        return list(self._newly_confirmed_ids)

    def get_track_states(self):
        """Expose all tracks, including candidates, for sticky identities."""
        states = []
        for track in self.tracks:
            observed = dict(zip(
                (int(frame) for frame in track['frames']), track['positions']
            ))
            states.append({
                'id': track['id'],
                'box': tuple(track['box']),
                'frames': observed,
                'confirmed': bool(track['confirmed']),
                'coasting': not bool(track['history'][-1]) if track['history'] else False,
            })
        return states

    def update_settings(self, settings):
        self.configure(
            settings.get('tracker_iou_threshold', 0.3),
            settings.get('tracker_ioumin_threshold', 0.2),
            settings.get('tracker_confirm_n', 3),
            settings.get('tracker_confirm_m', 5),
            max_age=settings.get(
                'tracker_max_age', settings.get('ocsort_max_age', 15)
            ),
            center_gate=settings.get('tracker_center_gate', 2.5),
            min_displacement_bodies=settings.get('tracker_min_displacement_bodies'),
            min_size_growth=settings.get('tracker_min_size_growth'),
            size_growth_cv=settings.get('tracker_size_growth_cv'),
            stillness_bodies=settings.get('tracker_stillness_bodies'),
            t_stat_min=settings.get('tracker_t_stat_min'),
            straightness_min=settings.get('tracker_straightness_min'),
            stat_window_min=settings.get('tracker_stat_window_min'),
            stat_window_max=settings.get('tracker_stat_window_max'),
            sigma_floor_px=settings.get('tracker_sigma_floor_px'),
            max_step_bodies=settings.get('tracker_max_step_bodies'),
            fps=settings.get('_capture_fps'),
        )
