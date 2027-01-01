"""Before / after in alerts: the whole processor on stored masks and empty scenes, each clip with a network that never saw it.

    python -m tools.comparator.alerts <run> --part 1/3 [--rules before,never,twice,twice+half] [--trackers simple,ocsort]
    python -m tools.comparator.alerts <run> --table           # false alerts, missed objects, time to alert
    ... --videos exam                                         # step 8 only: networks and thresholds of the finished model

One run of the model (collect.py, preset level) serves all rules, so chance in SuBSENSE cannot look like a gain. Needs the
fold networks as ONNX (export.py) and the thresholds in numbers.json of the run. A finished clip is not run again.
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import contextlib
import json
import pickle
import statistics
import sys
import time
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

import motion_confirmer
from tools.comparator import collect, dataset, describe, videos
from tools.comparator import pictures as p
from tools.comparator.decide import HALF, NEVER, TWICE, USUAL, Decider
from tools.comparator.export import opened

RUNS = videos.WORK / 'runs'
RULES = {'before': None, 'never': (NEVER, None), 'twice': (TWICE, None), 'half': (USUAL, HALF), 'never+half': (NEVER, HALF),
         'twice+half': (TWICE, HALF)}


class Net:
    """A stored network in cv2.dnn."""

    def __init__(self, path, wider=None):
        self.net, self.wider, self.costs = opened(path), wider, []

    def score(self, now, empty, mask, box):
        begin = time.perf_counter()
        self.net.setInput(p.network_input(now, empty, mask, box, self.wider)[None])
        score = float(self.net.forward('score').ravel()[0])
        self.costs.append((time.perf_counter() - begin) * 1000)
        return score


class Stored:
    """Stands in for the model: its stored mask and empty scene, frame by frame. It keeps the picture it was given."""

    def __init__(self, run):
        from tools.track_real import _unpack
        self.masks, self._scenes, self._unpack = run['masks'], collect.stored_scenes(run) if 'scenes' in run else None, _unpack
        self.index, self.picture, self._at, self._scene = 0, None, 0, None

    @property
    def scene(self):
        """The model's empty scene at this frame; unpacked only when it is asked for."""
        while self._at < self.index:
            self._scene = next(self._scenes)
            self._at += 1
        return self._scene

    def apply(self, picture, *args, **kwargs):
        self.picture = picture
        mask = self._unpack(self.masks[self.index])
        self.index += 1
        return mask.copy()

    def __getattr__(self, name):
        if name.startswith('set'):
            return lambda *args, **kwargs: None
        raise AttributeError(name)


@contextlib.contextmanager
def way_of_proof(confirmer, share):
    """The motion proof with ``share`` of the usual way; nothing else of it changes."""
    if share == USUAL:
        yield
        return
    motion, small, growth = confirmer._motion, confirmer._motion_small, confirmer._growth
    confirmer._motion = tuple((window, shift * share, *rest) for window, shift, *rest in motion)
    confirmer._motion_small = tuple((window, shift * share, *rest) for window, shift, *rest in small)
    confirmer._growth = tuple((window, change * share, rest) for window, change, rest in growth)
    try:
        with mock.patch.object(motion_confirmer, 'EDGE_WAY_PX', motion_confirmer.EDGE_WAY_PX * max(share, USUAL)):
            yield
    finally:
        confirmer._motion, confirmer._motion_small, confirmer._growth = motion, small, growth


class Gate:
    """Puts the decider between the tracker and its motion proof."""

    def __init__(self, processor, model, net, decider):
        self.processor, self.model, self.net, self.decider = processor, model, net, decider
        self.numbers, self.picture, self.held = {}, None, set()
        self._track, self._reset = processor._update_tracking, processor.tracker.reset
        processor._update_tracking, processor.tracker.reset = self.tracking, self.reset
        self.confirmer, self._judge = processor.tracker.motion_confirmer, processor.tracker.motion_confirmer.judge
        self.confirmer.judge = self.judge

    def reset(self):
        self.decider.reset(self.processor.clock.now)
        self.numbers = {}
        return self._reset()

    def raw_tracks(self):
        """{identity of the list of times: number of the track}: the proof is asked with that list."""
        tracker = self.processor.tracker
        if hasattr(tracker, 'tracks'):
            return {id(track['times']): track['id'] for track in tracker.tracks}
        return {id(track.times): track.id + 1 for track in tracker.tracker.trackers}

    def judge(self, boxes, times, born, small=False):
        number = self.numbers.get(id(times))
        way = USUAL if number is None else self.decider.way(number, boxes[-1], self.picture)
        if way == NEVER:
            self.held.add(number)
            return motion_confirmer.MotionConfirmer._reject('held')
        with way_of_proof(self.confirmer, way):
            return self._judge(boxes, times, born, small)

    def tracking(self, frame, *args, **kwargs):
        self.picture = frame.shape[1], frame.shape[0]
        out = self._track(frame, *args, **kwargs)
        if self.processor.tracker.motion_confirmer is not self.confirmer:
            raise RuntimeError('the settings changed during a run')
        states, now = self.processor.tracker.get_track_states(), None
        for state in self.decider.looks(states, self.picture, self.processor.clock.now):
            if now is None:
                now, mask = collect.gray_input(self.model.picture), self.processor._mask
            self.decider.add(state['id'], self.net.score(now, self.model.scene, mask, state['box']))
        self.numbers = self.raw_tracks()
        return out


def unseen_by(folder, table):
    """{video: number of the fold whose network never saw it}, by what the run itself kept."""
    out = {}
    for path in sorted(folder.glob('fold*.npz')):
        with np.load(path) as data:
            out.update({str(video): int(path.stem[4:]) for video in np.unique(table['video'][data['unseen']])})
    return out


# -- one clip

def row_of(video):
    """(label row, folder of the clips) of a video of ours or of a new category."""
    from tools import track_real
    from tools.opt.build_datasets import label_row
    if not videos.is_new(video):
        return next(row for row in track_real.clip_rows([videos.slug(video)])), track_real.CLIPS
    path, gt = collect.clip_of(video)
    return label_row('cdnet/' + path.name, gt, gt['fps'], 'new', videos.is_night(video), 'cdnet', 
                     {'gt': path.stem + '.gt.json', 'roi': path.stem + '.roi.png'}), videos.NEW_CLIPS


def run_clip(video, model, tracker, rule, net=None, limits=None, upper=None, watch=None, extra=None):
    """``watch(processor, index, frame, result)`` sees every frame behind the warm-up; ``extra``: settings that differ."""
    from tools import eval_events, track_bench, track_real
    from tools.opt import evaluate, replay
    row, folder = row_of(video)
    path, _gt = collect.clip_of(video)
    stored = pickle.loads((collect.MODEL_RUNS / '{}__{}.pkl'.format(videos.slug(video), model)).read_bytes())
    eval_events.configure_determinism(True)
    stand_in, steps, size = Stored(stored), [], None
    owner, name = replay._FACTORIES[model]
    with mock.patch.object(owner, name, lambda *a, **k: stand_in):
        processor = eval_events.create_processor(model, tracker, dict(
            collect.settings_for(model, 'preset', row['night'], row['fps'], tracker), **(extra or {})))
        gate = None
        if RULES[rule] is not None:
            low, high = RULES[rule]
            gate = Gate(processor, stand_in, net, Decider(limits[bool(row['night'])], upper, low, high))
        for index, frame in enumerate(eval_events.iter_frames(path)):
            if stand_in.index == len(stored['masks']):
                break                                    # behind the last answered frame nothing was stored
            result = track_bench._process(processor, frame, index, index / row['fps'])
            size = frame.shape[1], frame.shape[0]
            if not result.get('calibrating'):
                steps.append((index, result['confirmed_boxes'], result['confirmed_ids'], result['new_tracks']))
                if watch is not None:
                    watch(processor, index, frame, result)
    with mock.patch.object(track_real, 'CLIPS', folder):
        out = track_real.score(row, steps, size)
    del evaluate
    costs = gate.net.costs if gate else []
    return dict(out, video=video, model=model, tracker=tracker, rule=rule, looks=len(costs), frames=len(steps),
                look_ms=round(statistics.median(costs), 2) if costs else None)


def table(results):
    """One line per model, tracker, part of the day and rule."""
    lines = ['| model / tracker | | rule | false | missed | no own alert | time to alert, median / p90 s |', '|---|---|---|---|---|---|---|']
    keys = lambda name: list(dict.fromkeys(r[name] for r in results))  # noqa: E731
    parts = [(m, t, night) for m in keys('model') for t in keys('tracker') for night in (False, True)] + [(None, None, None)]
    for model, tracker, night in parts:
        for rule in [r for r in RULES if r in keys('rule')]:
            mine = [r for r in results if r['rule'] == rule and (model is None or (r['model'], r['tracker'], r['night']) == (model, tracker, night))]
            if not mine:
                continue
            objects = [o for r in mine for o in r['objects']]
            times = [o['tta_s'] for o in objects if o['tta_s'] is not None]
            lines.append('| {} | {} | {} | {} | {} of {} | {} | {} |'.format(
                'all' if model is None else '{} · {}'.format(model, tracker), {None: '', False: 'day', True: 'night'}[night], rule,
                sum(r['false'] for r in mine), sum(not o['shown'] for o in objects), len(objects), sum(not o['own'] for o in objects),
                '{:.2f} / {:.2f}'.format(statistics.median(times), float(np.percentile(times, 90))) if times else '-'))
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run')
    parser.add_argument('--part', default='1/1')
    parser.add_argument('--rules', default='before,never,twice,twice+half')
    parser.add_argument('--trackers', default='simple,ocsort')
    parser.add_argument('--videos', default='learn', help='learn, exam or names')
    parser.add_argument('--table', action='store_true')
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    exam = args.videos == 'exam'
    chosen = {'learn': videos.learning_videos, 'exam': videos.exam_videos}.get(args.videos, lambda: args.videos.split(','))()
    folder, out = RUNS / args.run, RUNS / args.run / ('alerts_exam' if exam else 'alerts')
    out.mkdir(parents=True, exist_ok=True)
    rules = args.rules.split(',')
    place = lambda *names: out / '{}__{}__{}__{}.json'.format(videos.slug(names[0]), *names[1:])  # noqa: E731
    tasks = [(video, model, tracker, rule) for video in chosen for model in videos.MODELS for tracker in args.trackers.split(',') for rule in rules]
    if args.table:
        found = [json.loads(place(*task).read_text(encoding='utf-8')) for task in tasks if place(*task).exists()]
        print('{} of {} runs'.format(len(found), len(tasks)))
        print(table(found))
        return
    cv2.setNumThreads(1)
    config = json.loads((folder / 'config.json').read_text(encoding='utf-8'))
    fold = {} if exam else unseen_by(folder, dataset.load('learn')[0])
    limits = json.loads((folder / 'numbers.json').read_text(encoding='utf-8'))
    with collect.own_folders():
        for task in collect.portion([(collect.cost(task[0], task[1]), task) for task in tasks], args.part):
            path = place(*task)
            if path.exists():
                continue
            begin = time.perf_counter()
            net = Net(folder / ('final.onnx' if exam else 'fold{}.onnx'.format(fold[task[0]])), describe.VARIANTS[config['variant']].get('wider'))
            result = run_clip(*task, net, limits['limits'], limits['upper'])
            path.write_text(json.dumps(result), encoding='utf-8')
            print(time.strftime('%H:%M'), *task, 'false', result['false'], 'missed', sum(not o['shown'] for o in result['objects']),
                  '{:.0f} s, looks {} at {} ms'.format(time.perf_counter() - begin, result['looks'], result['look_ms']), flush=True)


if __name__ == '__main__':
    main()
