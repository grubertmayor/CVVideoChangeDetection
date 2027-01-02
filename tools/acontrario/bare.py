"""SuBSENSE alone, connected parts of its mask, and the simple tracker with the proof of motion taken out.

None of the program's additions act here: the model gets the gray picture as it is, its mask is neither smoothed nor cleaned,
and a track only collects sights. What alerts is decided afterwards, on the recorded sights.
"""
import contextlib
import json
import os
import pickle
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

import frame_processor
from motion_confirmer import MotionConfirmer
from tools import eval_events, track_real

WARMUP = 30                                  # frames, as in the program
SMALLEST = 80                                # px of the mask: min_area_px of the program
CELL = 4
COVERED = 0.5                                # share of a cell that makes it a cell of the blob
# the authors' own values (St-Charles et al. 2015); the program uses fewer samples and a lower colour threshold
AUTHOR = {'subsense_rel_lbsp_threshold': 0.333, 'subsense_desc_dist_threshold_offset': 3, 'subsense_min_color_dist_threshold': 30,
          'subsense_bg_samples': 50, 'subsense_required_bg_samples': 2, 'subsense_samples_for_moving_avgs': 100}


REPLACE_TRIES = 200                          # of .05 s


@contextlib.contextmanager
def whole_file(path):
    """A file to write into that takes its name only when it is complete: several processes may make the same record, and each may be
    stopped at any time."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, part = tempfile.mkstemp(suffix='.part', prefix=path.stem[:40], dir=path.parent)
    try:
        with os.fdopen(handle, 'wb') as sink:
            yield sink
        for tries_left in range(REPLACE_TRIES, -1, -1):
            try:
                os.replace(part, path)
                break
            except PermissionError:                  # Windows: somebody is reading the old one
                if not tries_left:
                    raise
                time.sleep(.05)
    finally:
        Path(part).unlink(missing_ok=True)


# -- the model

def _preset(night):
    path = track_real.ROOT / 'presets' / 'subsense_{}.json'.format('night' if night else 'day')
    return json.loads(path.read_text(encoding='utf-8'))


def model_settings(night, colour=None, author=False):
    """The values the model is built with. ``colour``: another colour threshold, lower is more sensitive."""
    chosen = dict(AUTHOR) if author else {key: _preset(night)[key] for key in AUTHOR}
    return dict(chosen, **({} if colour is None else {'subsense_min_color_dist_threshold': colour}))


def record(path, frames, settings):
    """The masks of every picture of ``frames()``; the model runs on the first call only. Chance in it always starts alike."""
    path = Path(path)
    if path.exists():
        return [track_real._unpack(item) for item in pickle.loads(path.read_bytes())]
    eval_events.configure_determinism(True)
    eval_events._reseed_c_rand()
    model, kept = frame_processor.create_subsense_model(settings), []
    for frame in frames():
        mask = model.apply(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        kept.append(track_real._pack(np.where(mask == 255, 255, 0).astype(np.uint8)))
    with whole_file(path) as sink:
        pickle.dump(kept, sink, protocol=5)
    return [track_real._unpack(item) for item in kept]


# -- blobs and their cells

@dataclass
class Blob:
    box: tuple                               # x1, y1, x2, y2; right and bottom exclusive
    area: int
    cells: np.ndarray                        # n x 2: row, column


def blobs(mask, smallest=SMALLEST, cell=CELL):
    count, labels, stats, _ = cv2.connectedComponentsWithStats((mask > 0).astype(np.uint8), connectivity=8)
    found = []
    for number in range(1, count):
        x, y, w, h, area = (int(v) for v in stats[number])
        if area >= smallest:
            found.append(Blob((x, y, x + w, y + h), area, _cells(labels, number, (x, y, x + w, y + h), cell)))
    return found


def _cells(labels, number, box, cell):
    left, top, right, bottom = box[0] // cell, box[1] // cell, -(-box[2] // cell), -(-box[3] // cell)
    part = (labels[top * cell:bottom * cell, left * cell:right * cell] == number).astype(np.float32)
    whole = np.zeros(((bottom - top) * cell, (right - left) * cell), np.float32)
    whole[:part.shape[0], :part.shape[1]] = part                         # the picture may end inside a cell
    share = whole.reshape(bottom - top, cell, right - left, cell).mean((1, 3))
    inside = np.argwhere(share >= COVERED)
    if not len(inside):
        inside = np.array([np.unravel_index(np.argmax(share), share.shape)])
    return (inside + (top, left)).astype(np.int16)


# -- tracks

class SightCount:
    """Stands in for the proof of motion: a track is confirmed when it has been seen ``needed`` times."""

    history_s = MotionConfirmer().history_s                              # the tracker keeps as much as in the program

    def __init__(self, needed, fps=15.0):
        self.needed, self.fps, self.frame_size = needed, fps, None

    def configure(self, fps=None, frame_size=None, **_others):
        self.fps, self.frame_size = fps or self.fps, frame_size or self.frame_size
        return self

    def judge(self, boxes, times, born, small=False):
        return {'confirmed': len(times) >= self.needed, 'reason': 'seen', 'points': len(times)}


def tracker_for(fps, night=False, rule=None, size=(320, 240), proof=False, **values):
    """The program's simple tracker with the values of our presets; ``values``: other ones, for the trials. ``proof``: with its
    own proof of motion instead of ``rule``."""
    tracker = frame_processor.SimpleTracker()
    preset = {key: value for key, value in _preset(night).items() if key.startswith('tracker_')}
    tracker.update_settings(dict(preset, _capture_fps=fps, **values))
    if not proof:
        tracker.motion_confirmer = rule or SightCount(float('inf'))
    tracker.motion_confirmer.configure(fps=fps)
    tracker.set_frame_size(*size)
    return tracker


@dataclass
class Sights:
    """Every sight of every track, in the order of the frames. The cells of sight i are ``cells[begin[i]:begin[i + 1]]``."""

    frame: np.ndarray
    track: np.ndarray
    box: np.ndarray
    area: np.ndarray
    begin: np.ndarray
    cells: np.ndarray
    fps: float
    grid: tuple                              # rows, columns
    count: int                               # frames of the clip

    def __len__(self):
        return len(self.frame)

    def tracks(self):
        """{track: numbers of its sights}."""
        order = np.argsort(self.track, kind='stable')
        numbers, first = np.unique(self.track[order], return_index=True)
        return dict(zip(numbers.tolist(), np.split(order, first[1:])))

    def save(self, path):
        with whole_file(path) as sink:
            np.savez_compressed(sink, frame=self.frame, track=self.track, box=self.box, area=self.area, begin=self.begin,
                                cells=self.cells, about=np.array([self.fps, *self.grid, self.count], float))

    @classmethod
    def load(cls, path):
        with np.load(path) as data:
            fps, rows, cols, count = data['about'].tolist()
            return cls(*(data[name] for name in ('frame', 'track', 'box', 'area', 'begin', 'cells')),
                       fps, (int(rows), int(cols)), int(count))


def follow(masks, fps, night=False, smallest=SMALLEST, cell=CELL, **values):
    """All sights of a clip. The tracks do not depend on what is decided about them."""
    tracker, frame, track, box, area, begin, cells, count, shape = None, [], [], [], [], [0], [], 0, None
    for index, mask in enumerate(masks):
        count, shape = index + 1, mask.shape
        if index < WARMUP:
            continue
        tracker = tracker or tracker_for(fps, night, size=(mask.shape[1], mask.shape[0]), **values)
        found = blobs(mask, smallest, cell)
        tracker.update([blob.box for blob in found], index, index / fps)
        numbers = {}
        for each in tracker.tracks:
            if not each['missed']:
                numbers.setdefault(each['box'], []).append(each['id'])
        for blob in found:
            frame.append(index)
            track.append(numbers[blob.box].pop())
            box.append(blob.box)
            area.append(blob.area)
            cells.append(blob.cells)
            begin.append(begin[-1] + len(blob.cells))
    grid = tuple(-(-side // cell) for side in shape[:2])
    return Sights(np.array(frame, np.int32), np.array(track, np.int32), np.array(box, np.int16).reshape(-1, 4), np.array(area, np.int32),
                  np.array(begin, np.int64), np.concatenate(cells) if cells else np.zeros((0, 2), np.int16), float(fps), grid, count)


# -- what alerts

def proofs(sights, night=False, size=(320, 240), **values):
    """{track: frame} at which the program's proof of motion speaks for the track. The tracks are the same if the tracker gets the same
    ``values`` as in ``follow``: who belongs to whom does not depend on what is proven."""
    tracker, out = tracker_for(sights.fps, night, size=size, proof=True, **values), {}
    at = np.searchsorted(sights.frame, np.arange(sights.count + 1))
    for index in range(WARMUP, sights.count):
        tracker.update([tuple(box) for box in sights.box[at[index]:at[index + 1]].tolist()], index, index / sights.fps)
        out.update({number: index for number in tracker.get_newly_confirmed_ids()})
    return out


def counted(sights, needed):
    """{track: frame of its alert}: seen in ``needed`` analysed frames."""
    return {number: int(sights.frame[mine[needed - 1]]) for number, mine in sights.tracks().items() if len(mine) >= needed}


def steps(sights, alerts, count=None):
    """What the program would show: (frame, boxes of alerted tracks, their ids, new ids) for every frame behind the warm-up."""
    at = {index: ([], [], []) for index in range(WARMUP, count or sights.count)}
    for index, number, box in zip(sights.frame.tolist(), sights.track.tolist(), sights.box.tolist()):
        if number in alerts and index >= alerts[number] and index in at:
            boxes, ids, new = at[index]
            boxes.append(tuple(box))
            ids.append(number)
            if index == alerts[number]:
                new.append(number)
    return [(index, *each) for index, each in at.items()]
