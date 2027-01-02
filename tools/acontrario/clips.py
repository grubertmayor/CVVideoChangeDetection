"""The videos of the trial: where their pictures come from, what is in them, and which part stays sealed."""
import json
from dataclasses import dataclass, field

import numpy as np

from tools import eval_events, track_real
from tools.acontrario.truth import Truth

WORK = track_real.ROOT / '.bench' / 's22'
OPEN_SHARE = 0.8                       # of the marked part of a clip the mosaic is made of: the rest is its sealed end
CAUSES = {'dynamicBackground/fountain01': 'fountain', 'dynamicBackground/overpass': 'leaves', 'baseline/highway': 'branches', 'shadow/cubicle': 'shadows',
          'dynamicBackground/boats': 'water', 'dynamicBackground/canoe': 'water', 'badWeather/snowFall': 'snow'}     # canoe: boats has no false alert at 25 / 80
IN_MOSAIC = ('dynamicBackground/boats', 'badWeather/snowFall', 'dynamicBackground/fountain01')
SEALED = ('dynamicBackground/fall', 'dynamicBackground/fountain02', 'badWeather/wetSnow', 'nightVideos/winterStreet')


@dataclass
class Clip:
    name: str
    fps: float
    night: bool
    size: tuple                        # width, height
    count: int                         # frames used
    frames: object                     # () -> pictures
    truth: Truth
    cause: str = ''
    about: dict = field(default_factory=dict)
    begins: tuple = (0,)               # seconds at which learning may start; () for an exam piece: nothing is learned from it

    @property
    def folder(self):
        return WORK / 'clips' / self.name


def until(row, last):
    """The row with nothing behind frame ``last`` (from 1)."""
    return dict(row, eval_last=min(row['eval_last'], last), events=[e for e in row['events'] if e['first_object_frame'] <= last])


def last_open(row):
    return row['eval_first'] + int(OPEN_SHARE * (row['eval_last'] - row['eval_first'] + 1)) - 1


def answered(row, video, step):
    """The row without the end that comes without an answer: in some videos half of the marked part is «unknown» all over."""
    from tools.comparator import collect
    from tools.opt import cdnet
    source = cdnet.Video(video)
    return until(row, collect.last_answered(source, source.stepped(step)[:row['eval_last']]))


def cdnet(video):
    from tools import false_alerts
    from tools.opt import evaluate
    name = video.replace('/', '_')
    row = next(row for row in track_real.clip_rows([name]))
    gt = evaluate.load_gt(row, track_real.CLIPS)
    whole, row = row, answered(row, video, gt['step'])
    row = until(row, last_open(row) if video in IN_MOSAIC else row['eval_last'])
    path, size = track_real.CLIPS / row['clip'], tuple(gt['size'])

    def frames():
        for index, frame in enumerate(eval_events.iter_frames(path)):
            if index >= row['eval_last']:
                return
            yield frame
    return Clip(name, float(row['fps']), bool(row['night']), size, int(row['eval_last']), frames,
                Truth(row, gt, size, false_alerts._truth_of(video, gt)), CAUSES.get(video, ''), {'video': video, 'row': whole})


def work_clips():
    return [cdnet(video) for video in CAUSES]


def truth_of_boxes(name, fps, count, size, objects, first=1, last=None):
    """A truth made of boxes: ``objects`` {id: (kind, {frame from 1: box})}; ids of pasted ones begin with «s»."""
    at, events = {}, []
    for number, (kind, boxes) in objects.items():
        for frame, box in boxes.items():
            at.setdefault(str(int(frame)), []).append([*(float(v) for v in box), number])
        seen = sorted(int(f) for f in boxes)
        events.append({'object_id': number, 'first_object_frame': seen[0], 'motion_start_frame': seen[0], 'last_frame': seen[-1],
                       'kind': kind, 'class': kind, 'tier': 'required'})
    row = {'clip': name, 'fps': fps, 'night': False, 'split': '', 'negative': False, 'source': 'made', 'eval_first': first,
           'eval_last': last or count, 'events': events}
    return Truth(row, {'objects': at, 'dontcare': {}, 'roi_mask': None}, size)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix('.part')
    part.write_text(json.dumps(payload, default=lambda v: v.item() if isinstance(v, np.generic) else str(v)), encoding='utf-8')
    part.replace(path)


# -- the long videos

def _between(marks, first, last):
    """Objects seen by eye in the street, {id: {kind, boxes}}; frames first ... last (from 1), counted anew from 1."""
    out = {}
    for number, about in marks.items():
        boxes = {int(f) - first + 1: box for f, box in about['boxes'].items() if first <= int(f) <= last}
        if boxes:
            out[number] = (about['kind'], boxes)
    return out


def street_marks():
    """Real people, vehicles and birds of the street, marked by eye once; kept on this PC only."""
    path = WORK / 'street_marks.json'
    return read_json(path) if path.exists() else {}


def long_clip(name, sealed=False):
    """«S», «M»: the whole video up to minute 18 (``sealed``: 20). «S_clean», «M_v1» ...: the exam piece behind one minute of run-up."""
    from tools.acontrario import long_video as lv
    video, _, piece = name.partition('_')
    path = lv.LONG / '{}{}.mp4'.format(name, '_sealed' if sealed and piece else '')
    whole = lv.COUNT if sealed else lv.WORK_UNTIL
    first, count = (lv.LEARN - lv.LEAD + 1, whole - lv.LEARN + lv.LEAD) if piece else (1, whole)
    real = _between(street_marks(), first, first + count - 1) if video == 'S' else {}
    pasted = {} if piece in ('', 'clean') else {o['id']: (o['kind'], {int(f): b for f, b in o['boxes'].items()}) for o in read_json(path.with_suffix('.json'))}
    begin = lv.LEAD + 1 if piece else 31
    if sealed and piece and piece not in lv.NEVER_OPEN:
        begin += lv.SEALED_FROM
    truth = truth_of_boxes(name, float(lv.FPS), count, (lv.WIDTH, lv.HEIGHT), {**real, **pasted}, begin, count)
    for event in truth.row['events']:
        if event['object_id'] in real or event['first_object_frame'] < begin:
            event['tier'] = 'other'

    def frames():
        for index, frame in enumerate(eval_events.iter_frames(path)):
            if index >= count:
                return
            yield frame
    return Clip(name + ('_sealed' if sealed else ''), float(lv.FPS), False, (lv.WIDTH, lv.HEIGHT), count, frames, truth,
                {'S': 'branches', 'M': 'everything'}[video], {'begin': first - 1}, () if piece else (0, 300, 600))


# -- drawn hands and drawn light of the program's own bench

def drawn(what, how):
    """One clip of tools.obvious_scenes: ``what`` «hand» or «light»."""
    from tools import obvious_bench
    pictures, boxes, info = obvious_bench.clip(what, how)
    name, fps, size = '{}_{}'.format(info['name'], info['seed']), float(info['fps']), pictures[0].shape[1::-1]
    hand = {index + 1: box for index, box in enumerate(boxes) if box is not None}
    truth = truth_of_boxes(name, fps, len(pictures), size, {'s1': ('person', hand)} if hand else {}, 31)
    return Clip(name, fps, False, size, len(pictures), lambda: iter(pictures), truth, {'hand': 'hands', 'light': 'light'}[what])


def drawn_clips(what):
    from tools import obvious_scenes
    for how in (obvious_scenes.hand_clips() if what == 'hand' else obvious_scenes.light_clips()):
        yield drawn(what, how)


def any_clip(name):
    """«S_v4_sealed»: a piece of the sealed data."""
    if name.partition('_')[0] in ('S', 'M'):
        return long_clip(name.removesuffix('_sealed'), sealed=name.endswith('_sealed'))
    return cdnet(name)
