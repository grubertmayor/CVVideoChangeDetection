"""Candidates of the detector with their pictures and the right answer.

    python -m tools.comparator.collect --part 1/3                  # a third of all videos; finished runs are skipped
    python -m tools.comparator.collect --videos baseline/office    # or --own: the user's recordings, no ground truth
    python -m tools.comparator.collect --wide --part 1/3           # the same looks with their surroundings: <run>.wide.bin

One run = video x model x level. The program is used as it is: only the two factories of the models and one method of the
processor are wrapped. Written per run, git-ignored:

* datasets/comparator/raw/<run>.bin: one ``RECORD`` of pictures per look; <run>.meta.pkl: a row per look, blobs, masks;
  <run>.wide.bin (--wide): the same looks at the same scale with twice the surroundings;
* .bench/s20/model/<video>__<model>.pkl (preset level): what the model answered on every frame, its mask and its picture of
  the empty scene, so that «before» and «after» can be compared on one and the same run of the model.

A track is looked at up to 12 times spread over its life (as in S19) and on its 1st, 3rd, 5th and 8th frame: in the program the
network decides within 0.3 s, when the object is often only half in the picture.
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import contextlib
import json
import os
import pickle
import sys
import tempfile
import time
import zlib
from collections import deque
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

from tools.comparator import pictures as p
from tools.comparator import videos

RAW = videos.OUT / 'raw'
MODEL_RUNS = videos.WORK / 'model'
LOOKS, AGO_S = 12, 0.3
EARLY = (1, 3, 5, 8)                             # sights of a track
PLAIN_BLUR = 5                                   # SuBSENSE gets no blur in the program; its pictures are blurred here
FOUND_SHARE, FOUND_BOX = 0.30, 4.0
MOST_LOOKS = 30000                               # of one run, 3 GB
RECORD = np.dtype([(name, np.uint8, (p.SIZE, p.SIZE)) for name in (*p.GRAY, 'truth')]
                  + [(name, np.uint8, (p.SIZE, p.SIZE, 3)) for name in p.COLOUR])
WIDE = np.dtype([(name, np.uint8, (p.WIDE_SIZE, p.WIDE_SIZE)) for name in (*p.GRAY, 'truth')])


def loosened(settings, model, night):
    """The loose level. GSOC: a LARGER hits threshold is the more sensitive way (measured in S19), and it hardly acts, so
    beta goes down by the same share as the SuBSENSE threshold."""
    out = dict(settings, min_area_px=min(40, settings['min_area_px']), morph_open_size=max(0, settings['morph_open_size'] - 2))
    if model == 'subsense':
        return dict(out, subsense_min_color_dist_threshold=18 if night else 15, subsense_required_bg_samples=1)
    return dict(out, gsoc_hits_threshold=90 if night else 51, gsoc_beta=settings['gsoc_beta'] * 0.6)


def settings_for(model, level, night, fps, tracker='simple'):
    from tools import track_real
    settings = track_real.settings_for({'fps': fps, 'night': night}, model, tracker)
    return loosened(settings, model, night) if level == 'loose' else settings


def gray_input(picture):
    """What the model gets, gray and blurred: GSOC gets it blurred in colour, SuBSENSE gray without a blur."""
    if picture.ndim == 3 and picture.shape[2] == 3:
        return cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY)
    return cv2.GaussianBlur(picture, (PLAIN_BLUR, PLAIN_BLUR), 0)


class ModelRun:
    """Mask and empty scene of every frame, small: a picture is kept as its difference from the one before."""

    def __init__(self):
        self.masks, self.scenes, self.shape, self._last = [], [], None, None

    def add(self, mask, scene):
        from tools.track_real import _pack
        self.masks.append(_pack(mask))
        self.shape = scene.shape
        before = np.zeros_like(scene) if self._last is None or self._last.shape != scene.shape else self._last
        self.scenes.append(zlib.compress((scene - before).tobytes(), 1))
        self._last = scene

    def write(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + '.{}.part'.format(os.getpid()))
        part.write_bytes(pickle.dumps({'masks': self.masks, 'scenes': self.scenes, 'shape': self.shape}, protocol=5))
        part.replace(path)


def stored_scenes(run):
    """The pictures of the empty scene of a stored run, one after another."""
    last = np.zeros(run['shape'], np.uint8)
    for packed in run['scenes']:
        last = last + np.frombuffer(zlib.decompress(packed), np.uint8).reshape(run['shape'])
        yield last


class Eye:
    """The real model; it remembers what it was given."""

    def __init__(self, model, seen, record=None):
        self._model, self._seen, self._record, self._scene = model, seen, record, None

    def apply(self, picture, *args, **kwargs):
        self._seen(self, picture)
        self._scene = None
        mask = self._model.apply(picture, *args, **kwargs)
        if self._record is not None:
            self._record.add(mask, self.background())
        return mask

    def background(self):
        """Gray picture of the empty scene, as smooth as ``gray_input``."""
        if self._scene is None:
            if hasattr(self._model, 'getBackgroundModel'):             # SuBSENSE
                self._scene = gray_input(p.without_border(self._model.getBackgroundModel()))
            else:
                self._scene = gray_input(cv2.convertScaleAbs(self._model.getBackgroundImage()))
        return self._scene

    def __getattr__(self, name):
        return getattr(self._model, name)


def whole_object(truth, box):
    """(share of the best held object that lies inside the box, its pixels there / pixels of the box): is an object of the
    ground truth whole in it, even if it fills only a small part?"""
    inside = p.pixels(truth, box)
    if not (inside == p.MOVING).any():
        return 0.0, 0.0
    _count, labels = cv2.connectedComponents((truth == p.MOVING).astype(np.uint8), connectivity=8)
    whole = np.bincount(labels.ravel())
    held = np.bincount(p.pixels(labels, box).ravel(), minlength=len(whole))
    whole[0] = held[0] = 0
    best = int(held.argmax())
    return float(held[best] / whole[best]), float(held[best] / max(1, inside.size))


class Taker:
    """Looks of every track of one run."""

    def __init__(self, run, processor, truth, seconds_per_frame, sink, objects=None, rng=None, wide=False):
        self.wide = wide
        self.run, self.processor, self.truth, self.objects = run, processor, truth, objects or {}
        self.period, self.rng, self.sink = seconds_per_frame, rng, sink
        self.tracks, self.epoch, self.index = {}, 0, 0
        self.rows = []
        self.blobs, self.masks, self.found = [], [], {}
        self.inputs = deque(maxlen=64)
        self.eye = None
        self._track = processor._update_tracking
        self._reset = processor.tracker.reset
        processor._update_tracking = self.tracking
        processor.tracker.reset = self.reset

    def seen(self, eye, picture):
        self.eye = eye
        self.inputs.append((self.index, gray_input(picture)))

    def reset(self):
        self.finish(set())
        self.epoch += 1
        return self._reset()

    # -- one frame

    def tracking(self, frame, *args, **kwargs):
        out = self._track(frame, *args, **kwargs)
        states = [s for s in self.processor.tracker.get_track_states()]
        mask = self.processor._mask
        for detail in self.processor.alert_details:
            track = self.tracks.get((self.epoch, detail.get('raw_id')))
            if detail.get('alerted') and track is not None and track['alert'] is None:
                track['alert'] = self.index
        self.finish({s['id'] for s in states})
        truth = self.truth(self.index) if self.truth else None
        if self.truth and not p.usable(truth):
            return out
        boxes = [(int(b.minX), int(b.minY), int(b.maxX), int(b.maxY), int(b.area)) for b in self.processor.blobs]
        self.blobs.append((self.index, boxes))
        self.masks.append((self.index, zlib.compress(np.packbits(mask > 0).tobytes(), 1)))
        if truth is not None:
            self.look_for_objects(truth, mask, boxes)
        for state in states:
            if not state['coasting']:
                self.sight(state, frame, mask, truth)
        return out

    def sight(self, state, frame, mask, truth):
        track = self.tracks.setdefault((self.epoch, state['id']), {
            'hits': 0, 'step': 1, 'looks': [], 'early': [], 'born': self.index, 'alert': None, 'confirmed': False})
        track['confirmed'] |= bool(state['confirmed'])
        track['last'] = self.index
        number = track['hits']
        track['hits'] += 1
        spread, early = number % track['step'] == 0, number + 1 in EARLY
        if not spread and not early:
            return
        look = self.look(state['box'], frame, mask, truth, number)
        if early:
            track['early'].append(look)
        if spread:
            track['looks'].append(look)
            if len(track['looks']) == 2 * LOOKS:
                track['looks'], track['step'] = track['looks'][::2], 2 * track['step']

    def look(self, box, frame, mask, truth, number):
        background = self.eye.background()
        now = self.inputs[-1][1]
        ago_index = self.index - max(1, int(round(AGO_S / self.period)))
        ago = min(self.inputs, key=lambda each: abs(each[0] - ago_index))[1]
        box = tuple(int(round(v)) for v in box[:4])
        place = p.square(box)
        difference, under_mask, in_box = p.likeness(now, background, mask, box)
        crops = {'now': now, 'empty': background, 'mask': np.where(mask > 0, 255, 0).astype(np.uint8), 'ago': ago,
                 'now_colour': frame, 'empty_colour': cv2.convertScaleAbs(self.processor._light.background)}
        row = {'frame': self.index + 1, 'seconds': round(self.index * self.period, 3), 'box': box, 'square': place,
               'share': round((box[2] - box[0]) * (box[3] - box[1]) / float(mask.size), 5),
               'sight': number, 'difference': difference, 'correlation': under_mask, 'correlation_box': in_box,
               'mask_px': int(np.count_nonzero(p.pixels(mask, box)))}
        record = np.zeros((), WIDE if self.wide else RECORD)
        for name in (name for name in record.dtype.names if name != 'truth'):
            exact = name == 'mask'
            record[name] = p.wide(crops[name], place, exact) if self.wide else p.scaled(p.cut(crops[name], place), exact)
        if truth is not None:
            row['answer'], numbers = p.answer(truth, mask, box)
            row['whole'], row['whole_share'] = whole_object(truth, box)
            row.update({key: round(value, 4) for key, value in numbers.items()})
            row['object'] = self.object_at(box, truth) if row['answer'] == p.OBJECT else ''
            record['truth'] = p.wide(truth, place, True, p.OUTSIDE) if self.wide else p.truth_crop(truth, place)
        else:
            row['answer'] = None
            record['truth'] = p.OUTSIDE
        return row, record

    # -- the ground truth

    def object_at(self, box, truth):
        """The object with the most of its box inside this one."""
        best = (0, '')
        for x1, y1, x2, y2, name in self.objects.get(str(self.index + 1), ()):
            left, top, right, bottom = max(x1, box[0]), max(y1, box[1]), min(x2, box[2]), min(y2, box[3])
            if right > left and bottom > top:
                best = max(best, (int(np.count_nonzero(truth[top:bottom, left:right] == p.MOVING)), str(name)))
        return best[1]

    def look_for_objects(self, truth, mask, boxes):
        """Which objects are in the mask: at least 30 % of their pixels, in a blob box at most 4 times their own."""
        objects = self.objects.get(str(self.index + 1), ())
        if not objects:
            return
        moving = (truth == p.MOVING).astype(np.uint8)
        _count, labels = cv2.connectedComponents(moving, connectivity=8)
        for x1, y1, x2, y2, name in objects:
            inside = labels[y1:y2, x1:x2]
            numbers = np.bincount(inside.ravel(), minlength=2)
            numbers[0] = 0
            own = np.zeros_like(moving)
            if numbers.any():                                          # else too small for the small truth: not found
                own[y1:y2, x1:x2] = inside == int(numbers.argmax())
            size = max(1, int(np.count_nonzero(own)))
            white = (own > 0) & (mask > 0)
            note = self.found.setdefault(str(name), {'frames': 0, 'in_mask': 0, 'found': 0, 'first_found': None, 'px': []})
            note['frames'] += 1
            note['px'].append(size)
            if np.count_nonzero(white) < FOUND_SHARE * size:
                continue
            note['in_mask'] += 1
            limit = FOUND_BOX * (x2 - x1) * (y2 - y1)
            if any((b[2] - b[0]) * (b[3] - b[1]) <= limit
                   and np.count_nonzero(white[b[1]:b[3], b[0]:b[2]]) >= FOUND_SHARE * size for b in boxes):
                note['found'] += 1
                note['first_found'] = note['first_found'] or self.index + 1

    # -- the end of a track

    def finish(self, alive):
        for key in [key for key in self.tracks if key[0] != self.epoch or key[1] not in alive]:
            track = self.tracks.pop(key)
            looks = track['looks']
            picks = sorted({int(round(v)) for v in np.linspace(0, len(looks) - 1, min(LOOKS, len(looks)))})
            chosen = {}
            for pick in picks:                                         # the order and the random numbers of S19
                row, _record = looks[pick]
                row.update(spread=True, chance=float(self.rng.random()))
                chosen[row['sight']] = looks[pick]
            for look in track['early']:
                chosen.setdefault(look[0]['sight'], look)
            for sight in sorted(chosen):
                row, record = chosen[sight]
                row.setdefault('spread', False)
                row.setdefault('chance', None)
                row.update(track='{}:{}:{}'.format(self.run, *key), early=sight + 1 in EARLY, hits=track['hits'],
                           alerted=track['alert'] is not None, confirmed=track['confirmed'], born=track['born'] + 1,
                           last=track['last'] + 1, alert_frame=None if track['alert'] is None else track['alert'] + 1,
                           alert_after=None if track['alert'] is None else round((track['alert'] - track['born']) * self.period, 3))
                if len(self.rows) < MOST_LOOKS:
                    self.sink.write(record.tobytes())
                    self.rows.append(row)

    def end(self):
        self.epoch += 1
        self.finish(set())


@contextlib.contextmanager
def watched(model, seen, record=None):
    import frame_processor
    owner, name = {'gsoc': (cv2.bgsegm, 'createBackgroundSubtractorGSOC'),
                   'subsense': (frame_processor, 'create_subsense_model')}[model]
    real = getattr(owner, name)
    with mock.patch.object(owner, name, lambda *a, **k: Eye(real(*a, **k), seen, record)):
        yield


def run_name(name, model, level):
    return '{}__{}__{}'.format(videos.slug(name), model, level)


def run(name, model, level, night, fps, frames, truth=None, objects=None, note=None, wide=False):
    """``wide``: the finished run once more, only for the pictures with their surroundings; the looks must be the same ones."""
    from tools import eval_events, track_bench
    target = RAW / (run_name(name, model, level) + ('.wide.bin' if wide else '.bin'))
    meta_path = RAW / (run_name(name, model, level) + '.meta.pkl')
    if target.exists() and meta_path.exists():
        return None
    begin = time.perf_counter()
    eval_events.configure_determinism(True)
    settings = settings_for(model, level, night, fps)
    rng = np.random.default_rng(zlib.crc32('{} {} {}'.format(name, model, level).encode()))
    holder, record = [], ModelRun() if level == 'preset' and truth is not None and not wide else None
    cv2.setRNGSeed(1)
    RAW.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + '.{}.part'.format(os.getpid()))
    with open(part, 'wb') as sink, watched(model, lambda eye, picture: holder[0].seen(eye, picture) if holder else None, record):
        processor = eval_events.create_processor(model, 'simple', settings)
        taker = Taker('{}:{}:{}'.format(name, model, level), processor, truth, 1.0 / fps, sink, objects, rng, wide)
        holder.append(taker)
        count = 0
        for index, frame in enumerate(frames):
            taker.index = index
            track_bench._process(processor, frame, index, index / fps)
            count += 1
        taker.end()
    seconds = time.perf_counter() - begin
    if wide:
        same = lambda rows: [(row['track'], row['sight'], row['frame'], tuple(row['box'])) for row in rows]  # noqa: E731
        if same(taker.rows) != same(pickle.loads(meta_path.read_bytes())['rows']):
            part.unlink()
            raise RuntimeError('{} {} {}: not the looks of the first run'.format(name, model, level))
        part.replace(target)
        return '{:7.0f} s  {} {} {}: wide, looks {}, {:.0f} MB'.format(seconds, name, model, level, len(taker.rows), target.stat().st_size / 1e6)
    for row in taker.rows:
        row.update(video=name, model=model, level=level, night=night)
    meta = {'name': name, 'model': model, 'level': level, 'night': night, 'fps': fps, 'frames': count, 'rows': taker.rows,
            'blobs': taker.blobs, 'masks': taker.masks, 'found': taker.found, 'settings': settings, 'seconds': seconds,
            'shape': processor._mask.shape if processor._mask is not None else None, 'restarts': processor.scene_resets,
            'note': note or {}}
    if record is not None:
        record.write(MODEL_RUNS / '{}__{}.pkl'.format(videos.slug(name), model))
    other = meta_path.with_name(meta_path.name + '.{}.part'.format(os.getpid()))
    other.write_bytes(pickle.dumps(meta, protocol=5))
    other.replace(meta_path)
    part.replace(target)
    answers = [row['answer'] for row in taker.rows]
    return '{:7.0f} s  {} {} {}: {} frames, tracks {}, looks {} (object {}, noise {}, doubtful {}), {:.0f} MB{}'.format(
        seconds, name, model, level, count, len({row['track'] for row in taker.rows}), len(answers), answers.count(p.OBJECT),
        answers.count(p.NOISE), answers.count(p.DOUBT), target.stat().st_size / 1e6,
        ' FULL' if len(answers) >= MOST_LOOKS else '')


# -- what is run

def clip_of(video):
    """(clip path, gt.json) of a video of ours or of a new category."""
    folder = videos.NEW_CLIPS if videos.is_new(video) else videos.ROOT / 'datasets' / 'clips' / 'cdnet'
    gt = json.loads((folder / (videos.slug(video) + '.gt.json')).read_text(encoding='utf-8'))
    return folder / (videos.slug(video) + '.mp4'), gt


def clip_fps(video, gt):
    if 'fps' in gt:
        return float(gt['fps'])
    from tools import track_real
    return float(next(row['fps'] for row in track_real.clip_rows([videos.slug(video)])))


def last_answered(source, natives):
    """Half of some videos comes without an answer: nothing behind the last answered frame is run."""
    last = len(natives)
    while last > 1 and not p.usable(source.gt(natives[last - 1])):
        last -= 1
    return last


def run_video(video, model, level, wide=False):
    from tools import eval_events
    from tools.opt.cdnet import Video
    path, gt = clip_of(video)
    fps, source = clip_fps(video, gt), Video(video, videos.CDNET)
    natives, size = source.stepped(gt['step']), tuple(gt['size'])
    last = last_answered(source, natives)

    def truth(index):
        if index >= len(natives) or not source.gt_path(natives[index]).is_file():
            return None
        return cv2.resize(source.gt(natives[index]), size, interpolation=cv2.INTER_NEAREST)

    def frames():
        for index, frame in enumerate(eval_events.iter_frames(path)):
            if index >= last:
                return
            yield frame

    return run(video, model, level, videos.is_night(video), fps, frames(), truth, gt['objects'], {'last': last}, wide)


def cost(video, model):
    _path, gt = clip_of(video)
    return max([int(f) for f in gt['objects']] or [gt['eval_last']]) * (55 if model == 'subsense' else 35)


def portion(items, part):
    """The items of part i/n, the long ones spread evenly."""
    number, count = (int(v) for v in part.split('/'))
    loads, mine = [0] * count, []
    for weight, item in sorted(items, key=lambda each: (-each[0], str(each[1]))):
        place = loads.index(min(loads))
        loads[place] += weight
        if place == number - 1:
            mine.append(item)
    return mine


@contextlib.contextmanager
def own_folders():
    """Nothing is written into the user's real settings."""
    with tempfile.TemporaryDirectory(prefix='comparator_', ignore_cleanup_errors=True) as folder:
        for key in ('FRAMEGUARD_APP_DATA_DIR', 'FRAMEGUARD_RUNS_DIR', 'FRAMEGUARD_ROBOT_SETTINGS_DIR'):
            os.environ[key] = folder
        os.environ['FRAMEGUARD_SETTINGS_FILE'] = str(Path(folder) / 'settings.ini')
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--part', default='1/1')
    parser.add_argument('--videos', type=lambda v: [n for n in v.split(',') if n], default=[])
    parser.add_argument('--own', action='store_true')
    parser.add_argument('--wide', action='store_true', help='finished runs once more, for the surroundings')
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    with own_folders():
        if args.own:
            from tools.comparator import own
            items = [(weight, task) for weight, task in own.tasks() if not args.videos or task[0] in args.videos]
            work = own.run_task
        else:
            chosen = args.videos or videos.learning_videos() + videos.exam_videos()
            items = [(cost(video, model), (video, model, level)) for video in chosen for model in videos.MODELS
                     for level in videos.LEVELS]
            work = run_video
        for task in portion(items, args.part):
            line = work(*task, wide=True) if args.wide else work(*task)
            if line:
                print(time.strftime('%H:%M'), line, flush=True)
    print(time.strftime('%H:%M'), 'part', args.part, 'done', flush=True)


if __name__ == '__main__':
    main()
