"""One set of event files per new track: best frame, annotated copy, crop, first detection (P1.10).

The processing loop pushes every analysed frame that has track boxes (a reference to
the reader's frame: the reader allocates a new array per frame, so nothing is copied
here) with the boxes by track id in full-resolution pixels. When the processor reports
a new track, the earliest buffered frame with that track becomes the "first" frame
(motion confirmation takes ~1 s, so the confirmation frame can be late); then frames
are collected for ``window_ms`` of stream time and the best one (box fully inside the
image first, then the largest area) is chosen. The event is handed to the writer once;
copies, drawing and JPEG encoding happen only in the writer thread.

Frames without any track box are not kept: they can never be chosen, and holding them
would only cost memory.
"""

import collections
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Tuple

import cv2
import numpy as np

LOG = logging.getLogger(__name__)
_LOG_INTERVAL_S = 30.0
_last_logged = {}
_last_logged_lock = threading.Lock()


def _log_rate_limited(key, message, *args):
    now = time.monotonic()
    with _last_logged_lock:
        if now - _last_logged.get(key, -_LOG_INTERVAL_S) < _LOG_INTERVAL_S:
            return
        _last_logged[key] = now
    LOG.warning(message, *args)


@dataclass
class TrackEvent:
    track_id: int
    stamp: str                                  # YYYYMMDD_HHMMSS_mmm of the confirmation
    best_frame: np.ndarray                      # a reader frame, never modified
    best_box: Tuple[int, int, int, int]
    first_frame: Optional[np.ndarray] = None    # None when it is the best frame itself
    first_box: Optional[Tuple[int, int, int, int]] = None
    jpeg_quality: int = 90
    crop_margin: float = 0.15
    crop_min_px: int = 160
    sequences: dict = field(default_factory=dict)


def event_stamp(moment=None):
    moment = moment or datetime.now()
    return moment.strftime('%Y%m%d_%H%M%S_') + '{:03d}'.format(moment.microsecond // 1000)


def event_file_names(stamp, track_id):
    base = '{}_track{}'.format(stamp, track_id)
    return {kind: '{}_{}.jpg'.format(base, kind) for kind in ('full', 'annotated', 'crop', 'first')}


def best_score(box, width, height):
    """Larger is better: a box fully inside the image first, then the larger area."""
    x1, y1, x2, y2 = box
    inside = x1 > 0 and y1 > 0 and x2 < width and y2 < height
    return (1 if inside else 0, max(0, x2 - x1) * max(0, y2 - y1))


def crop_rect(box, width, height, margin, min_size):
    """(x1, y1, x2, y2) around ``box`` with ``margin`` of its size per side, at least
    ``min_size`` px per side (so a tiny object stays visible), shifted into the image."""
    x1, y1, x2, y2 = (int(round(value)) for value in box)
    pad_x = int(round((x2 - x1) * margin))
    pad_y = int(round((y2 - y1) * margin))
    x1, y1, x2, y2 = x1 - pad_x, y1 - pad_y, x2 + pad_x, y2 + pad_y
    x1, x2 = _fit_span(x1, x2, min(int(min_size), width), width)
    y1, y2 = _fit_span(y1, y2, min(int(min_size), height), height)
    return x1, y1, x2, y2


def _fit_span(start, end, minimum, limit):
    if end - start < minimum:
        grow = minimum - (end - start)
        start -= grow // 2
        end = start + minimum
    if end - start > limit:
        return 0, limit
    if start < 0:
        start, end = 0, end - start
    if end > limit:
        start, end = start - (end - limit), limit
    return start, end


def annotate(frame, box, track_id, stamp):
    """A copy of ``frame`` with the box, '#id' and the time (writer thread only)."""
    image = frame.copy()
    height = image.shape[0]
    thickness = max(2, height // 360)
    scale = max(0.6, height / 900.0)
    colour = (100, 255, 100)
    x1, y1, x2, y2 = (int(round(value)) for value in box)
    cv2.rectangle(image, (x1, y1), (x2, y2), colour, thickness)
    _label(image, 'NEW OBJECT #{}'.format(track_id), (x1, y1), scale, thickness, colour)
    _label(image, '{}-{}-{} {}:{}:{}.{}'.format(stamp[0:4], stamp[4:6], stamp[6:8], stamp[9:11], stamp[11:13],
                                               stamp[13:15], stamp[16:19]),
           (4, height - 4), scale, thickness, (255, 255, 255), above=False)
    return image


def _label(image, text, anchor, scale, thickness, colour, above=True):
    font = cv2.FONT_HERSHEY_SIMPLEX
    (width, height), baseline = cv2.getTextSize(text, font, scale, thickness)
    pad = 3
    x = max(0, min(anchor[0], image.shape[1] - width - 2 * pad))
    if above:
        top = anchor[1] - height - baseline - 2 * pad - thickness
        if top < 0:
            top = max(0, anchor[1] + thickness)       # the box touches the top: inside it
    else:
        top = max(0, anchor[1] - height - baseline - 2 * pad)
    cv2.rectangle(image, (x, top), (x + width + 2 * pad, top + height + baseline + 2 * pad), (22, 13, 8), -1)
    cv2.putText(image, text, (x + pad, top + pad + height), font, scale, colour, thickness, cv2.LINE_AA)


class EventSnapshots:
    """Chooses the frames of one event per new track; the writer saves them."""

    def __init__(self, writer, ring_frames=15, window_ms=300, jpeg_quality=90, crop_margin=0.15,
                 crop_min_px=160, now=datetime.now):
        self.writer = writer
        self._now = now
        self._ring = collections.deque(maxlen=max(1, int(ring_frames)))
        self._pending = {}                 # track id -> state while the best frame is collected
        self._done = set()                 # track ids that got their set (this id generation)
        self._generation = None            # the processor's alert generation: ids restart with it
        self._last_t = None
        self.configure(ring_frames=ring_frames, window_ms=window_ms, jpeg_quality=jpeg_quality,
                       crop_margin=crop_margin, crop_min_px=crop_min_px)

    def configure(self, ring_frames=None, window_ms=None, jpeg_quality=None, crop_margin=None, crop_min_px=None):
        if ring_frames is not None and int(ring_frames) != self._ring.maxlen:
            self._ring = collections.deque(self._ring, maxlen=max(1, int(ring_frames)))
        if window_ms is not None:
            self.window_s = max(0.0, float(window_ms) / 1000.0)
        if jpeg_quality is not None:
            self.jpeg_quality = int(jpeg_quality)
        if crop_margin is not None:
            self.crop_margin = float(crop_margin)
        if crop_min_px is not None:
            self.crop_min_px = int(crop_min_px)

    def push(self, frame, sequence, t, boxes, generation=None):
        """One analysed frame (``t``: stream time, s) with its track boxes {id: box} in frame pixels.

        ``generation`` is the processor's alert generation: when it changes, track ids
        restart from 1, so everything keyed by id starts over (pending events are written).
        """
        if generation != self._generation:
            if self._generation is not None:
                self.reset()
            self._generation = generation
        if self._last_t is not None and t < self._last_t:
            self.flush()                                   # a seek back in a file: deadlines are void
        self._last_t = t
        if boxes:
            if any(old[0] is frame for old in self._ring) or (
                    self._ring and self._ring[-1][1] == int(sequence)):
                # one reader frame is one entry: a frame handed over again changes nothing
                self._emit_due(float(t))
                return
            entry = (frame, int(sequence), float(t), dict(boxes))
            self._ring.append(entry)
            for track_id, state in self._pending.items():
                if track_id in boxes and t <= state['deadline']:
                    self._consider(state, entry)
        self._emit_due(float(t))

    def new_tracks(self, track_ids):
        """Called after push() of the frame whose result reported ``track_ids`` as new."""
        for track_id in track_ids:
            track_id = int(track_id)
            if track_id in self._pending or track_id in self._done:
                continue                                   # a track never gets a second set
            entries = [entry for entry in self._ring if track_id in entry[3]]
            if not entries:
                # the worker always pushes the confirmed box of a new track: this is a bug upstream
                _log_rate_limited('no-box', 'Event screenshots: new track %s has no box in the buffer', track_id)
                continue
            confirmation_t = entries[-1][2]
            state = {'id': track_id, 'stamp': event_stamp(self._now()), 'first': entries[0], 'best': None,
                     'deadline': confirmation_t + self.window_s}
            for entry in entries:
                self._consider(state, entry)
            self._pending[track_id] = state
        if self._ring:
            self._emit_due(self._ring[-1][2])

    def flush(self):
        """Hand every pending event to the writer now (stop, reconnect, end of file)."""
        for track_id in list(self._pending):
            self._emit(track_id)

    def reset(self):
        """Track ids restart (processor reset): write what is pending, forget ids and frames."""
        self.flush()
        self._done.clear()
        self._ring.clear()
        self._last_t = None

    def _consider(self, state, entry):
        frame, _sequence, _t, boxes = entry
        height, width = frame.shape[:2]
        score = best_score(boxes[state['id']], width, height)
        if state['best'] is None or score > state['best_score']:
            state['best'], state['best_score'] = entry, score

    def _emit_due(self, t):
        for track_id in [key for key, state in self._pending.items() if t >= state['deadline']]:
            self._emit(track_id)

    def _emit(self, track_id):
        state = self._pending.pop(track_id)
        best, first = state['best'], state['first']
        event = TrackEvent(
            track_id=track_id, stamp=state['stamp'],
            best_frame=best[0], best_box=tuple(int(round(v)) for v in best[3][track_id]),
            # the same reader frame (by its sequence number) is written once, as _full
            first_frame=None if first[1] == best[1] else first[0],
            first_box=None if first[1] == best[1] else tuple(int(round(v)) for v in first[3][track_id]),
            jpeg_quality=self.jpeg_quality, crop_margin=self.crop_margin, crop_min_px=self.crop_min_px,
            sequences={'first': first[1], 'best': best[1]},
        )
        self._done.add(track_id)
        try:
            self.writer.enqueue_track_event(event)
        except RuntimeError as error:                      # the writer is shutting down
            _log_rate_limited('enqueue', 'Event screenshots for track %s not queued: %s', track_id, error)
