"""Tracker acceptance (S13 T8): time to alert, false alarms, one id per object, a box that stays, on scenes with known truth.

    python -m tools.track_bench                                   # SuBSENSE and GSOC x Simple and OC-SORT, all frames
    python -m tools.track_bench --lost all,lost3of8,pause1s,half  # also with frames missing, as on a weak link
    python -m tools.track_bench --out .bench/track_after.json     # table on the screen, numbers in the file
    python -m tools.track_bench --real                            # real videos instead of scenes: see tools.track_real

The scenes come from tools.track_scenes and run through the same processors as the app. What the background model found
(blobs per frame) is kept in ``--cache``: another tracker setting on the same scenes needs seconds, not minutes.
``--full`` runs the whole processor on every frame instead (brightness changes: the model itself is under test).
Stored blobs carry no picture, so what the picture is asked before an alert (``second_look.py``, S21) is under test only there.

«пропущено» counts the objects the alarm never went off on: no box of an alerted identity ever covered them (tools.missed).
«без власної тривоги» also counts a person who walked beside another one inside the same alerted box.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import hashlib
import inspect
import json
import os
import pickle
import statistics
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

import frame_processor
from stabilizer import FrameStabilizer
from tools import eval_events, missed, track_scenes

ROOT = Path(__file__).resolve().parents[1]
ALGORITHMS, TRACKERS = ('subsense', 'gsoc'), ('simple', 'ocsort')
LOST = ('all', 'lost3of8', 'pause1s', 'half')
BRIGHTNESS = ('brightness_steps', 'brightness_ramps')
HALF_VISIBLE = 0.5


def analysed(count, fps, lost):
    """Indices of the frames the detector gets."""
    if lost == 'half':
        return list(range(0, count, 2))
    if lost == 'lost3of8':
        return [i for i in range(count) if i % 8 not in (3, 4, 6)]
    if lost == 'pause1s':                        # 1 s without frames every 4 s, after the warm-up
        return [i for i in range(count) if i < 3 * fps or (i - 3 * fps) % (4 * fps) < 3 * fps]
    return list(range(count))


def settings_for(algorithm, tracker, fps, extra=None):
    path = ROOT / 'presets' / '{}_day.json'.format(algorithm)               # MOG2 has none: its defaults
    preset = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    settings = dict(eval_events.BASE_SETTINGS)
    settings.update({k: v for k, v in preset.items() if k != 'meta'})
    settings.update(extra or {})
    return dict(settings, tracker_type=tracker, _capture_fps=float(fps), processing_max_dimension=320)


def small(frame):
    return eval_events.prepare_processing_frame(frame, 320)


def _process(processor, frame, index, stamp):
    """One frame the way the app gives it to the detector: steadied first when ``wind_stabilization`` is on, the boxes are put
    back onto the frame as it came."""
    shift = (0.0, 0.0)
    if getattr(processor, 'settings', {}).get('wind_stabilization'):
        steady = getattr(processor, 'bench_stabilizer', None)
        if steady is None:
            steady = processor.bench_stabilizer = FrameStabilizer(processor.settings)
        done = steady.process(frame, processor.roi_zones)
        frame, shift = done.frame, done.shift
        if done.rereferenced:
            processor.reset_for_scene_change()
    if 'timestamp' in inspect.signature(processor.process_frame).parameters:
        result = processor.process_frame(frame, frame_idx=index, timestamp=stamp)
    else:
        result = processor.process_frame(frame, frame_idx=index)          # before S13 T1
    if shift != (0.0, 0.0):
        result['confirmed_boxes'] = [(x1 + shift[0], y1 + shift[1], x2 + shift[0], y2 + shift[1])
                                     for x1, y1, x2, y2 in (box[:4] for box in result['confirmed_boxes'])]
    return result


def keep_blobs(processor, sink):
    """Every analysed frame's blobs go to ``sink`` instead of the tracker, each with its share of mere light: what the
    shadow filter drops also depends on the objects known by then, so that is decided in the replay."""
    def keep(_frame, _index, *_rest, **_named):
        sink.append([(b.minX, b.minY, b.maxX, b.maxY, float(getattr(b, 'area', 0)), float(getattr(b, 'fill', 1)),
                      getattr(b, 'light', None), bool(getattr(b, 'small', False))) for b in processor.blobs])
        return False, False, 0, [], []
    processor._update_tracking = keep
    processor._without_light = list


def model_blobs(frames, algorithm, fps, extra=None):
    """[None (warm-up) or [(x1, y1, x2, y2, area, fill), ...]] per frame: everything before the tracker."""
    eval_events.configure_determinism(True)
    processor = eval_events.create_processor(algorithm, 'simple', settings_for(algorithm, 'simple', fps, extra))
    found = []
    keep_blobs(processor, found)
    out = []
    for index, frame in enumerate(frames):
        found.clear()
        _process(processor, small(frame).copy(), index, index / fps)
        out.append(found[0] if found else None)
    return out


class Replay(frame_processor.BaseProcessor):
    """The tracking half of a processor, fed with stored blobs."""

    def __init__(self, settings, size):
        super().__init__(settings)
        self.detection_enabled = True
        self.update_settings(settings)
        self._picture = np.zeros((size[1], size[0], 3), np.uint8)
        self._timed = 'timestamp' in inspect.signature(self._update_tracking).parameters
        self._fed = False

    def feed(self, blobs, index, stamp):
        if not self._fed:                                # blobs begin where the warm-up ended
            self._fed = True                             # its own clock begins here too, not at the first frame of the clip
            self._quiet_since = self.clock.now + getattr(frame_processor, 'LARGE_AFTER_WARMUP_S', 0.0)
        self.blobs[:] = [SimpleNamespace(minX=b[0], minY=b[1], maxX=b[2], maxY=b[3], area=b[4], fill=b[5], id=i,
                                         light=b[6] if len(b) > 6 else None, small=len(b) > 7 and b[7])
                         for i, b in enumerate(blobs)]
        if getattr(self, '_shadow_setting', dict().get)('shadow_filter_enabled'):
            for known in self._known_blobs():
                self.blobs[known].light = None
            self.blobs[:] = self._without_light(self.blobs)
        timer = frame_processor.StageTimer()
        more = {'timestamp': stamp} if self._timed else {}
        _, _, _, boxes, new = self._update_tracking(self._picture, index, timer, **more)
        return boxes, self._ids_for(boxes), new, timer.timings['track']


def replay(blobs, picks, algorithm, tracker, fps, source_fps, extra=None):
    """(steps, ms per frame): one (frame index, boxes, ids, new ids) per analysed frame."""
    processor = Replay(settings_for(algorithm, tracker, fps, extra), (320, 240))
    steps, costs = [], []
    for number, (index, found) in enumerate(zip(picks, blobs)):
        if found is None:
            continue
        boxes, ids, new, cost = processor.feed(found, number, index / source_fps)
        steps.append((index, boxes, ids, new))
        costs.append(cost)
    return steps, costs


def full(frames, picks, algorithm, tracker, fps, source_fps, extra=None):
    eval_events.configure_determinism(True)
    processor = eval_events.create_processor(algorithm, tracker, settings_for(algorithm, tracker, fps, extra))
    steps, costs = [], []
    for number, index in enumerate(picks):
        picture = small(frames[index]).copy()
        begin = time.perf_counter()
        result = _process(processor, picture, number, index / source_fps)
        costs.append((time.perf_counter() - begin) * 1000.0)
        if not result.get('calibrating'):
            steps.append((index, result['confirmed_boxes'], result['confirmed_ids'], result['new_tracks']))
    return steps, costs


def _on(box, truth, margin=0.35):
    """The box belongs to the object: centres near each other for the object's size, or a real overlap."""
    x1, y1, x2, y2 = _clipped(truth)
    size = max(x2 - x1, y2 - y1, 6.0)
    dx = abs((box[0] + box[2]) / 2 - (x1 + x2) / 2)
    dy = abs((box[1] + box[3]) / 2 - (y1 + y2) / 2)
    if max(dx, dy) <= margin * size + 4:
        return True
    cross = max(0, min(box[2], x2) - max(box[0], x1)) * max(0, min(box[3], y2) - max(box[1], y1))
    return cross >= 0.3 * min((box[2] - box[0]) * (box[3] - box[1]), (x2 - x1) * (y2 - y1))


def _clipped(truth):
    """A truth box in processing pixels, only what is inside the picture."""
    x1, y1, x2, y2 = (v / 2.0 for v in truth[1:5])
    return max(x1, 0), max(y1, 0), min(x2, 320), min(y2, 240)


def score(steps, truth, info):
    """What the user sees: when the alert came, how many, false ones, how much of the time the object had a box."""
    fps = info['fps']
    rows = []
    false = 0
    alerted, covered, called, picture = {}, set(), set(), (320, 240)
    for index, boxes, ids, new in steps:
        called.update(new)
        covered.update(t[0] for t in truth[index] for number, box in zip(ids, boxes)
                       if number in called and missed.covers(box, _clipped(t), picture))
        for number, box in zip(ids, boxes):
            if number not in new:
                continue
            hit = [t[0] for t in truth[index] if _on(box, t)]
            if hit:
                alerted.setdefault(hit[0], []).append((index, number))
                if not missed.too_large(box, picture):
                    covered.add(hit[0])
            else:
                false += 1
    for number in range(info['objects']):
        seen = [i for i, t in enumerate(truth) if any(o[0] == number and o[5] >= HALF_VISIBLE for o in t)]
        if not seen:
            continue
        alerts = alerted.get(number, [])
        first = alerts[0][0] if alerts else None
        with_box = steps_after = doubles = 0
        ids_seen = set()
        for index, boxes, ids, _new in steps:
            mine = next((o for o in truth[index] if o[0] == number and o[5] >= HALF_VISIBLE), None)
            if mine is None or first is None or index < first:
                continue
            on = [i for i, b in zip(ids, boxes) if _on(b, mine)]
            steps_after += 1
            with_box += bool(on)
            doubles += len(on) > 1
            ids_seen.update(on)
        rows.append({'object': number, 'delay_s': None if first is None else round((first - seen[0]) / fps, 3),
                     'shown': number in covered, 'alerts': len(alerts), 'ids': len(ids_seen), 'doubles': doubles,
                     'box_share': round(with_box / steps_after, 3) if steps_after else None})
    return {'scene': info['name'], 'seed': info['seed'], 'night': bool(info.get('night')), 'objects': rows, 'false': false,
            'seconds': round(len(truth) / fps, 2)}


def run_scene(task):
    """One scene, one algorithm, one way of losing frames; every tracker."""
    name, seed, algorithm, lost, trackers, cache, whole, extra = task
    made = hashlib.sha1(repr(sorted(settings_for(algorithm, 'simple', 25.0, extra).items(), key=str)).encode()).hexdigest()[:10]
    path = Path(cache) / 'blobs_{}_{}_{}_{}_{}.pkl'.format(name, seed, algorithm, lost, made)
    frames = None
    if path.exists() and not whole:
        picks, blobs, truth, info = pickle.loads(path.read_bytes())
    else:
        scene_path = Path(cache) / 'scene_{}_{}.pkl'.format(name, seed)
        if scene_path.exists():
            frames, truth, info = pickle.loads(scene_path.read_bytes())
        else:
            frames, truth, info = track_scenes.scene(name, seed)
            frames = [small(f) for f in frames]
            scene_path.write_bytes(pickle.dumps((frames, truth, info), protocol=5))
        picks = analysed(len(frames), info['fps'], lost)
    source = info['fps']
    fps = source / 2 if lost == 'half' else source
    if not whole and frames is not None:
        blobs = model_blobs([frames[i] for i in picks], algorithm, fps, extra)
        path.write_bytes(pickle.dumps((picks, blobs, truth, info), protocol=5))
    rows = []
    for tracker in trackers:
        steps, costs = (full(frames, picks, algorithm, tracker, fps, source, extra) if whole
                        else replay(blobs, picks, algorithm, tracker, fps, source, extra))
        row = score(steps, truth, info)
        row.update(algorithm=algorithm, tracker=tracker, lost=lost, limit=info['limit'],
                   ms_p95=round(float(np.percentile(costs, 95)), 2) if costs else None)
        rows.append(row)
    return rows


def _own_folder(parent):
    """pybgs reads the SuBSENSE parameters from a file in the app data folder: every process gets its own, and never the
    user's."""
    folder = Path(parent) / str(os.getpid())
    folder.mkdir(parents=True, exist_ok=True)
    os.environ['FRAMEGUARD_APP_DATA_DIR'] = str(folder)


def run(scenes, seeds=(0, 1), algorithms=ALGORITHMS, trackers=TRACKERS, lost=('all',), cache=None, whole=False,
        extra=None, workers=1):
    cache = Path(cache or ROOT / '.bench' / 'track_cache')
    cache.mkdir(parents=True, exist_ok=True)
    tasks = [(name, seed, algorithm, way, tuple(trackers), str(cache), whole or name in BRIGHTNESS, extra)
             for algorithm in algorithms for way in lost for name in scenes for seed in seeds]
    before = os.environ.get('FRAMEGUARD_APP_DATA_DIR')
    with tempfile.TemporaryDirectory(prefix='track_bench_', ignore_cleanup_errors=True) as folder:
        if workers > 1:
            with ProcessPoolExecutor(workers, initializer=_own_folder, initargs=(folder,)) as pool:
                return [row for rows in pool.map(run_scene, tasks) for row in rows]
        try:
            _own_folder(folder)
            return [row for task in tasks for row in run_scene(task)]
        finally:
            os.environ.pop('FRAMEGUARD_APP_DATA_DIR')
            if before is not None:
                os.environ['FRAMEGUARD_APP_DATA_DIR'] = before


def _cell(rows):
    """«0.4 / 0.6» worst delay per seed, MISS, and marks for several alerts or a thin box."""
    parts = []
    for row in rows:
        for o in row['objects']:
            parts.append('miss' if o['delay_s'] is None else '{:.1f}'.format(o['delay_s']))
    return ' '.join(parts)


def tables(rows):
    lines = []
    combos = sorted({(r['algorithm'], r['tracker']) for r in rows}, key=lambda c: (-len(c[0]), c[1] == 'ocsort'))
    for lost in [w for w in LOST if any(r['lost'] == w for r in rows)]:
        mine = [r for r in rows if r['lost'] == lost]
        lines += ['', '## frames: {}'.format(lost), '',
                  '| scene | ' + ' | '.join('{} · {}'.format(*c) for c in combos) + ' |', '|---|' + '---|' * len(combos)]
        for name in dict.fromkeys(r['scene'] for r in mine if r['objects']):
            cells = [_cell([r for r in mine if r['scene'] == name and (r['algorithm'], r['tracker']) == c]) for c in combos]
            lines.append('| {} | {} |'.format(name, ' | '.join(cells)))
        events = missed.totals([(r['night'], o['shown'], o['delay_s'] is not None) for r in mine for o in r['objects']
                                if (r['algorithm'], r['tracker']) == combos[0]])
        lines.append('| **подій: день {}, ніч {}** |{}'.format(events['day'][0], events['night'][0], ' |' * len(combos)))
        for title, value in ((missed.MISSED, lambda rs: sum(not o['shown'] for r in rs for o in r['objects'])),
                             (missed.NO_OWN, lambda rs: sum(o['delay_s'] is None for r in rs for o in r['objects'])),
                             ('extra alerts for one object', lambda rs: sum(max(0, o['alerts'] - 1) for r in rs for o in r['objects'])),
                             ('extra ids for one object', lambda rs: sum(max(0, o['ids'] - 1) for r in rs for o in r['objects'])),
                             ('frames with two boxes on one object', lambda rs: sum(o['doubles'] for r in rs for o in r['objects'])),
                             ('share of frames with a box, mean', lambda rs: _share(rs, statistics.mean)),
                             ('share of frames with a box, worst', lambda rs: _share(rs, min)),
                             ('false alarms on moving scenes', lambda rs: sum(r['false'] for r in rs if r['objects'])),
                             ('false alarms, nothing moves', lambda rs: sum(r['false'] for r in rs if not r['objects'])),
                             ('ms per frame, p95 worst', lambda rs: max(r['ms_p95'] or 0 for r in rs))):
            cells = [str(value([r for r in mine if (r['algorithm'], r['tracker']) == c])) for c in combos]
            lines.append('| **{}** | {} |'.format(title, ' | '.join(cells)))
    return '\n'.join(lines)


def _share(rows, how):
    values = [o['box_share'] for r in rows for o in r['objects'] if o['box_share'] is not None]
    return round(how(values), 3) if values else '-'


def pooled(call, tasks, workers):
    """``call`` over all tasks, each process with its own app data folder; results in the order of the tasks."""
    with tempfile.TemporaryDirectory(prefix='track_bench_', ignore_cleanup_errors=True) as folder:
        with ProcessPoolExecutor(max(1, workers), initializer=_own_folder, initargs=(folder,)) as pool:
            return [row for rows in pool.map(call, tasks) for row in rows]


def play_sample(folder, extra=None):
    """The text of ``--sample``: the alerts and the boxes now, beside those that were recorded (S15 R)."""
    import sample_recorder

    sample, frames = sample_recorder.load(folder)
    settings = dict(eval_events.BASE_SETTINGS, **sample['settings'])
    settings.update(extra or {})
    processor = eval_events.create_processor(sample['algorithm'], settings.get('tracker_type', 'simple'), settings)
    if sample.get('zones'):
        processor.set_roi_zones([tuple(zone) for zone in sample['zones']])
    lines, alerts, start = [], [], None
    lines += ['{} · {} · {}x{}'.format(sample['algorithm'], settings.get('tracker_type', 'simple'), *sample['size']),
              '| t, s | boxes now | boxes then |', '|---|---|---|']
    before = None
    for index, (picture, record) in enumerate(frames):
        start = record['t'] if start is None else start
        result = _process(processor, picture, index, record['t'])
        at = round(record['t'] - start, 2)
        now = [[int(n)] + [int(v) for v in box] for n, box in zip(result.get('confirmed_ids') or (), result['confirmed_boxes'])]
        alerts += [(at, number, 'now') for number in result['new_tracks']] + [(at, number, 'then') for number in record['new']]
        shown = 'learning' if result.get('calibrating') else _boxes_text(now), _boxes_text(record['boxes'])
        if (len(now), len(record['boxes']), shown[0] == 'learning') != before:       # a line when the number of boxes changes
            lines.append('| {:.2f} | {} | {} |'.format(at, *shown))
        before = len(now), len(record['boxes']), shown[0] == 'learning'
    for when, title in (('now', 'alerts now'), ('then', 'alerts then')):
        lines.append('{}: {}'.format(title, ', '.join('{:.2f} s id {}'.format(at, n) for at, n, w in alerts if w == when) or 'none'))
    return '\n'.join(lines)


def _boxes_text(boxes):
    return ' '.join('#{}({},{},{},{})'.format(*box) for box in boxes) or '-'


def _main_real(args, extra, begin):
    from tools import track_real

    tasks = track_real.tasks([n for n in args.clips.split(',') if n], args.algorithms.split(','), args.trackers.split(','),
                             args.cache, extra, args.tracks)
    rows = pooled(track_real.run_one, tasks, args.workers)
    if args.out:
        Path(args.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
    print(track_real.table(rows))
    print('\n{} runs, {:.0f} s'.format(len(rows), time.perf_counter() - begin))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--scenes', default=','.join(track_scenes.POSITIVE + track_scenes.NEGATIVE + track_scenes.SPECIAL))
    p.add_argument('--seeds', default='0,1')
    p.add_argument('--algorithms', default=','.join(ALGORITHMS))
    p.add_argument('--trackers', default=','.join(TRACKERS))
    p.add_argument('--lost', default='all')
    p.add_argument('--cache', default=None, help='scenes and blobs (default .bench/track_cache)')
    p.add_argument('--full', action='store_true', help='the whole processor on every frame, no stored blobs')
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE')
    p.add_argument('--workers', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    p.add_argument('--out', default=None)
    p.add_argument('--real', action='store_true', help='CDnet videos instead of the scenes (tools.track_real)')
    p.add_argument('--clips', default='', help='--real: only clips whose name starts with one of these')
    p.add_argument('--sample', default=None, metavar='FOLDER', help='play a folder of «Записати приклад»: alerts and boxes')
    p.add_argument('--tracks', action='store_true', help='--real: only the trackers, on stored blobs')
    args = p.parse_args(argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    extra = {k: eval_events._parse_override(v) for k, v in (item.split('=', 1) for item in args.set)}
    begin = time.perf_counter()
    if args.sample:
        with tempfile.TemporaryDirectory(prefix='track_bench_', ignore_cleanup_errors=True) as folder:
            _own_folder(folder)
            print(play_sample(args.sample, extra))
        return 0
    if args.real:
        return _main_real(args, extra, begin)
    rows = run([s for s in args.scenes.split(',') if s], [int(s) for s in args.seeds.split(',')],
               args.algorithms.split(','), args.trackers.split(','), args.lost.split(','), args.cache, args.full,
               extra, args.workers)
    if args.out:
        Path(args.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
    print(tables(rows))
    print('\n{} runs, {:.0f} s'.format(len(rows), time.perf_counter() - begin))
    return 0


if __name__ == '__main__':
    cv2.setNumThreads(1)
    sys.exit(main())
