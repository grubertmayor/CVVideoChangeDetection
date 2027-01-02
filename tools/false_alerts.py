"""The false alerts we really have (S21): every one with its place, its proof and its pictures, and two runs compared by name.

    python -m tools.false_alerts run <name> --part 1/3 [--sets work,street] [--set key=value]    # finished clips are skipped
    python -m tools.false_alerts table <name> [--sets work]                 # false alerts and events by category and cause
    python -m tools.false_alerts compare <before> <after> [--sets work]     # objects lost and won by name, time to alert
    python -m tools.false_alerts strips <name> [--sets work]                # one strip per event into screenshots/s21

The masks are those the models gave once (``.bench/s20/model``, made by tools.comparator.collect), so «before» and «after» see the
same noise. Everything behind the model runs for real. Counted over SuBSENSE and GSOC, Simple and OC-SORT.

* No false alert: the shadow of a moving object (by rule: at least half of the mask in the box is 50, or 50 and 255, in the CDnet
  ground truth) and the reflection of one (by eye: tools/false_alert_marks.json). The old count stands beside the new one.
* One event: alerts of any of the four pairs at the same place within a second.
* The recording of the user's street has no ground truth: each alert there is false until it is marked. Its marks tell who passed
  there and when, so they stay on this PC (``.bench/s21/street_marks.json``).
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import json
import pickle
import statistics
import sys
import time
from collections import deque
from pathlib import Path

import cv2
import numpy as np

from tools.comparator import videos
from tools.opt.attribution import FALSE_ALARM

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / '.bench' / 's21'
SHEETS = ROOT / 'screenshots' / 's21'
MARKS = (ROOT / 'tools' / 'false_alert_marks.json', WORK / 'street_marks.json')
PAIRS = [(model, tracker) for model in ('subsense', 'gsoc') for tracker in ('simple', 'ocsort')]
STREET = 'own/street'
STREET_START_S, STREET_S, STREET_FPS = 600, 1260, 15.0           # the 21 minutes of S16
SHADOW, MOVING, SHADOW_SHARE = 50, 255, 0.5
SAME_EVENT_S, LATER_S = 1.0, 1.0
BEFORE_S = 0.5


def videos_of(name):
    if name == 'street':
        return [STREET]
    chosen = {'work': videos.learning_videos, 'check': videos.exam_videos}[name]()
    return [video for video in chosen if not video.startswith('thermal/')]


# -- what is false

def truth_pixels(truth, mask, box):
    """{level of the ground truth: pixels of the mask inside the box}."""
    x1, y1, x2, y2 = (max(0, int(round(v))) for v in box[:4])
    levels = truth[y1:y2, x1:x2][mask[y1:y2, x1:x2] > 0]
    return {int(level): int(count) for level, count in zip(*np.unique(levels, return_counts=True))}


def kind_of(old, pixels):
    """object, ignored, shadow or false: the old answer with the shadow of a moving object taken out."""
    if old != FALSE_ALARM:
        return old
    shadow, total = (pixels or {}).get(SHADOW, 0), sum((pixels or {}).values())
    return 'shadow' if shadow and shadow + pixels.get(MOVING, 0) >= SHADOW_SHARE * total else 'false'


def _touch(first, second):
    return min(first[2], second[2]) > max(first[0], second[0]) and min(first[3], second[3]) > max(first[1], second[1])


def marks():
    return [mark for path in MARKS if path.exists() for mark in json.loads(path.read_text(encoding='utf-8'))]


def judged(alert, known):
    """The alert with what the eye said about it: another kind, or the cause."""
    if alert['kind'] != 'false':
        return alert
    for mark in known:
        x, y = (alert['box'][0] + alert['box'][2]) / 2, (alert['box'][1] + alert['box'][3]) / 2
        if (mark['video'] == alert['video'] and mark['frames'][0] <= alert['frame'] <= mark['frames'][1]
                and mark['box'][0] <= x <= mark['box'][2] and mark['box'][1] <= y <= mark['box'][3]):
            return dict(alert, kind=mark['kind'], cause=mark.get('cause', ''))
    return alert


def events(alerts):
    """False alerts at one place within a second are one event: [{'video', 'frame', 'box', 'pairs', 'reasons', 'cause', 'alerts'}]."""
    groups = []
    for alert in sorted((a for a in alerts if a['kind'] == 'false'), key=lambda a: (a['video'], a['frame'])):
        near = [group for group in groups if any(
            other['video'] == alert['video'] and alert['frame'] - other['frame'] <= SAME_EVENT_S * alert['fps']
            and _touch(alert['box'], other['box']) for other in group)]
        merged = [alert] + [each for group in near for each in group]
        groups = [group for group in groups if not any(group is each for each in near)] + [merged]
    out = []
    for group in groups:
        group.sort(key=lambda a: a['frame'])
        boxes = np.array([a['box'] for a in group])
        out.append({'video': group[0]['video'], 'frame': group[0]['frame'], 'alerts': group,
                    'box': [*boxes[:, :2].min(axis=0).tolist(), *boxes[:, 2:].max(axis=0).tolist()],
                    'pairs': sorted({(a['model'], a['tracker']) for a in group}),
                    'reasons': sorted({a['reason'] for a in group}),
                    'cause': next((a['cause'] for a in group if a.get('cause')), '')})
    return sorted(out, key=lambda e: (e['video'], e['frame']))


# -- one clip

class Watch:
    """Keeps every alert of a run, with the pictures a strip needs for those that are not on an object."""

    def __init__(self, row, gt, truth, video, model, tracker, looks=None):
        self.row, self.gt, self.truth, self.looks = row, gt, truth, looks
        self.about = {'video': video, 'model': model, 'tracker': tracker, 'fps': row['fps']}
        self.alerts, self._seen = [], deque(maxlen=max(1, int(round(BEFORE_S * row['fps']))) + 1)

    def __call__(self, processor, index, frame, result):
        from tools.opt import evaluate
        self._seen.append(frame.copy())
        for box, number in zip(result['confirmed_boxes'], result['confirmed_ids']):
            if number not in result['new_tracks']:
                continue
            box, at = [round(float(v), 1) for v in box[:4]], index + 1
            detail = next((d for d in processor.alert_details if d['id'] == number and d.get('alerted')), {})
            raw = next((s for s in processor.tracker.get_track_states() if s['id'] == detail.get('raw_id')), None)
            old = FALSE_ALARM
            if self.gt is not None:
                counted = self.row['eval_first'] <= at <= self.row['eval_last']
                old = evaluate._attribute(self.row, self.gt, at, box)[0] if counted else evaluate.IGNORED
            truth = self.truth(index) if self.truth and old == FALSE_ALARM else None
            pixels = None if truth is None else truth_pixels(truth, processor._mask, box)
            metrics = detail.get('metrics', {})
            self.alerts.append(dict(
                self.about, frame=at, track=int(number), box=box, old=old, kind=kind_of(old, pixels), pixels=pixels or {},
                reason=metrics.get('reason', ''), window=metrics.get('window', 0.0), t_stat=round(metrics.get('t_stat', 0.0), 1),
                born=None if raw is None else round(raw['born'], 3), now=round(processor.clock.now, 3),
                path=[] if raw is None else [[round(t, 3), *(int(round(v)) for v in b[:4])] for t, b in zip(raw['times'], raw['boxes'])]))
            if old == FALSE_ALARM and self.looks is not None:
                self.looks.mkdir(parents=True, exist_ok=True)
                scene = processor._light.background
                empty = np.zeros_like(frame) if scene is None else cv2.resize(cv2.convertScaleAbs(scene), frame.shape[1::-1])
                cv2.imwrite(str(self.looks / look_name(self.alerts[-1])), np.hstack(
                    [self._seen[0], frame, empty, cv2.cvtColor(processor._mask, cv2.COLOR_GRAY2BGR)]))


def look_name(alert):
    return '{}__{}__{}__{}_{}.png'.format(videos.slug(alert['video']), alert['model'], alert['tracker'], alert['frame'], alert['track'])


def _truth_of(video, gt):
    """The ground truth of a frame (from 0) at the size of the clip, as the collector of S20 reads it."""
    from tools.opt.cdnet import Video
    source, size = Video(video, videos.CDNET), tuple(gt['size'])
    natives = source.stepped(gt['step'])

    def truth(index):
        return cv2.resize(source.gt(natives[index]), size, interpolation=cv2.INTER_NEAREST)
    return truth


def run_video(video, model, tracker, extra=None, looks=None):
    from unittest import mock
    from tools import track_real
    from tools.comparator import alerts, collect
    from tools.opt import evaluate
    if video == STREET:
        return run_street(model, tracker, extra, looks)
    row, folder = alerts.row_of(video)
    with mock.patch.object(track_real, 'CLIPS', folder):
        gt = evaluate.load_gt(row, folder)
    watch = Watch(row, gt, _truth_of(video, collect.clip_of(video)[1]), video, model, tracker, looks)
    out = alerts.run_clip(video, model, tracker, 'before', watch=watch, extra=extra)
    return dict(out, alerts=watch.alerts)


# -- the user's street

def street_frames(start_s=STREET_START_S, seconds=STREET_S):
    """The recording as in tools.room_scenes (the plate and the clock painted over), at 320 px, one picture after another."""
    import av
    from tools import room_scenes, track_bench
    with av.open(str(room_scenes.street())) as video:
        stream = video.streams.video[0]
        video.seek(int(start_s / stream.time_base), stream=stream)
        for number, picture in enumerate(video.decode(stream)):
            if number >= seconds * STREET_FPS:
                return
            picture = cv2.resize(picture.to_ndarray(format='bgr24')[room_scenes.STREET_PART],
                                 (room_scenes.WIDTH, room_scenes.HEIGHT), interpolation=cv2.INTER_AREA)
            picture[498:568, 6:556], picture[20:44, 520:690] = (60, 70, 60), (230, 230, 210)
            yield track_bench.small(picture).copy()


def street_settings(model, tracker, extra=None):
    from tools import track_bench
    return track_bench.settings_for(model, tracker, STREET_FPS, extra or {})


def street_masks(model):
    """Path of the stored masks of the street; the first call runs the model over it (10-15 minutes)."""
    from tools import track_real
    path = WORK / 'masks' / 'own_street__{}.pkl'.format(model)
    if not path.exists():
        track_real.recorded_masks(path, model, street_settings(model, 'simple'), STREET_FPS, street_frames)
    return path


def run_street(model, tracker, extra=None, looks=None):
    from unittest import mock
    from tools import eval_events, track_bench
    from tools.comparator import alerts
    from tools.opt import replay
    stand_in = alerts.Stored({'masks': pickle.loads(street_masks(model).read_bytes())})
    eval_events.configure_determinism(True)
    watch = Watch({'fps': STREET_FPS}, None, None, STREET, model, tracker, looks)
    owner, name = replay._FACTORIES[model]
    with mock.patch.object(owner, name, lambda *a, **k: stand_in):
        processor = eval_events.create_processor(model, tracker, street_settings(model, tracker, extra))
        for index, frame in enumerate(street_frames()):
            result = track_bench._process(processor, frame, index, index / STREET_FPS)
            if not result.get('calibrating'):
                watch(processor, index, frame, result)
    return {'video': STREET, 'model': model, 'tracker': tracker, 'night': False, 'minutes': STREET_S / 60.0, 'objects': [],
            'false': len(watch.alerts), 'duplicates': 0, 'restarts': processor.scene_resets, 'alerts': watch.alerts}


# -- results

def path_of(name, video, model, tracker):
    return WORK / 'runs' / name / '{}__{}__{}.json'.format(videos.slug(video), model, tracker)


def load(name, sets=('work',), chosen=()):
    """The finished runs of these sets; the alerts judged by the marks as they are now."""
    known, out = marks(), []
    for video in (video for each in sets for video in videos_of(each) if not chosen or video in chosen):
        for model, tracker in PAIRS:
            path = path_of(name, video, model, tracker)
            if path.exists():
                row = json.loads(path.read_text(encoding='utf-8'))
                out.append(dict(row, alerts=[judged(alert, known) for alert in row['alerts']]))
    return out


def objects_of(rows):
    return {(r['video'], r['model'], r['tracker'], str(o['id'])): o for r in rows for o in r['objects']}


def compared(before, after):
    """Objects by name: lost, won, later by more than a second; the times to the alert. An unfinished run is an error: its
    missing clips would look like alerts that are gone."""
    clips = [{(r['video'], r['model'], r['tracker']) for r in rows} for rows in (before, after)]
    if clips[0] != clips[1] or not clips[0]:
        raise ValueError('the two runs do not hold the same clips, {} and {}: {}'.format(*map(len, clips), sorted(clips[0] ^ clips[1])[:5]))
    first, second = objects_of(before), objects_of(after)
    if set(first) != set(second):
        raise ValueError('the two runs do not hold the same clips: {}'.format(sorted(set(first) ^ set(second))[:5]))
    times = [[o['tta_s'] for o in each.values() if o['tta_s'] is not None] for each in (first, second)]
    both = [(key, o['tta_s'], second[key]['tta_s']) for key, o in first.items()
            if o['tta_s'] is not None and second[key]['tta_s'] is not None]
    return {'lost': [key for key, o in first.items() if o['shown'] and not second[key]['shown']],
            'won': [key for key, o in first.items() if not o['shown'] and second[key]['shown']],
            'own_lost': [key for key, o in first.items() if o['own'] and not second[key]['own']],
            'own_won': [key for key, o in first.items() if not o['own'] and second[key]['own']],
            'later': [(*key, then, now) for key, then, now in both if now - then > LATER_S],
            'times': times, 'missed': [sum(not o['shown'] for o in each.values()) for each in (first, second)], 'objects': len(first)}


def table(rows):
    """False alerts, old and new count, per pair, category and cause."""
    alerts = [a for r in rows for a in r['alerts']]
    found = events(alerts)
    lines = ['| | false, old count | shadow | reflection | false | events |', '|---|---|---|---|---|---|']

    def line(title, mine, happened):
        count = lambda kind: sum(a['kind'] == kind for a in mine)  # noqa: E731
        lines.append('| {} | {} | {} | {} | {} | {} |'.format(
            title, sum(a['old'] == FALSE_ALARM for a in mine), count('shadow'), count('reflection'), count('false'), len(happened)))
    for model, tracker in PAIRS:
        line('{} · {}'.format(model, tracker), [a for a in alerts if (a['model'], a['tracker']) == (model, tracker)],
             [e for e in found if (model, tracker) in e['pairs']])
    for category in dict.fromkeys(r['video'].split('/')[0] for r in rows):
        line(category, [a for a in alerts if a['video'].startswith(category + '/')], [e for e in found if e['video'].startswith(category + '/')])
    line('**all**', alerts, found)
    objects = [o for r in rows for o in r['objects']]
    lines += ['', 'missed {} of {}'.format(sum(not o['shown'] for o in objects), len(objects)), '',
              '| cause | events | alerts | proofs | videos |', '|---|---|---|---|---|']
    causes = {}
    for event in found:
        causes.setdefault(event['cause'] or '?', []).append(event)
    for cause, mine in sorted(causes.items(), key=lambda item: -len(item[1])):
        reasons = [a['reason'] for e in mine for a in e['alerts']]
        lines.append('| {} | {} | {} | {} | {} |'.format(
            cause, len(mine), len(reasons), ', '.join('{} {}'.format(r, reasons.count(r)) for r in dict.fromkeys(reasons)),
            ', '.join(dict.fromkeys(e['video'] for e in mine))))
    return '\n'.join(lines)


def event_lines(found):
    return ['{} {} {} {} | {} | {}'.format(e['video'], e['frame'], [int(v) for v in e['box']], e['cause'] or '?', ' '.join(
        '{}{}:{}@{}'.format(a['model'][0], a['tracker'][0], a['reason'], a['frame']) for a in e['alerts']), e['alerts'][0]['pixels'])
        for e in found]


def comparison(before, after):
    found = compared(before, after)
    count = lambda rows: (sum(a['kind'] == 'false' for r in rows for a in r['alerts']),  # noqa: E731
                          len(events([a for r in rows for a in r['alerts']])))
    lines = ['{} clips; false alerts {} -> {}, events {} -> {}'.format(len(before), *(v for pair in zip(count(before), count(after)) for v in pair)),
             'missed {} -> {} of {}; lost {}, won {}; own alert lost {}, won {}'.format(
                 *found['missed'], found['objects'], len(found['lost']), len(found['won']), len(found['own_lost']), len(found['own_won']))]
    if all(found['times']):
        lines.append('time to alert, median / p90: {:.2f} / {:.2f} -> {:.2f} / {:.2f} s'.format(
            *(v for times in found['times'] for v in (statistics.median(times), float(np.percentile(times, 90))))))
    for title in ('lost', 'won', 'own_lost', 'own_won', 'later'):
        lines += ['{}: {}'.format(title, ' '.join(str(v) for v in key)) for key in found[title]]
    return '\n'.join(lines)


# -- strips

def strip(event, folder, scale=2):
    """0.5 s before, the alert, the empty scene, the mask with the way of the box; one line per pair."""
    lines = []
    for alert in {(a['model'], a['tracker']): a for a in reversed(event['alerts'])}.values():
        picture = cv2.imread(str(folder / look_name(alert)))
        if picture is None:
            continue
        height, width = picture.shape[0], picture.shape[1] // 4
        picture = cv2.resize(picture, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
        box = [int(v * scale) for v in alert['box']]
        for panel in range(3):
            cv2.rectangle(picture, (box[0] + panel * width * scale, box[1]), (box[2] + panel * width * scale, box[3]), (0, 255, 255), 1)
        for number, (_t, x1, y1, x2, y2) in enumerate(alert['path']):
            share = number / max(1, len(alert['path']) - 1)
            cv2.rectangle(picture, (3 * width * scale + x1 * scale, y1 * scale), (3 * width * scale + x2 * scale, y2 * scale),
                          (int(255 * (1 - share)), 80, int(255 * share)), 1)
        title = np.zeros((16, picture.shape[1], 3), np.uint8)
        cv2.putText(title, '{} {} {} {} frame {} {} t {} way {} sights {:.1f} s {}'.format(
            alert['video'], alert['model'], alert['tracker'], alert['kind'], alert['frame'], alert['reason'], alert['t_stat'],
            len(alert['path']), alert['now'] - alert['path'][0][0] if alert['path'] else 0.0, alert['pixels']), (3, 12), 0, 0.42, (255, 255, 255), 1)
        lines += [title, picture]
        del height
    return np.vstack(lines) if lines else None


def write_strips(name, sets):
    alerts = [a for r in load(name, sets) for a in r['alerts'] if a['old'] == FALSE_ALARM]
    found = events([dict(a, kind='false', was=a['kind']) for a in alerts])
    SHEETS.mkdir(parents=True, exist_ok=True)
    for event in found:
        picture = strip(event, WORK / 'looks' / name)
        if picture is not None:
            cv2.imwrite(str(SHEETS / '{}_{}_{}.png'.format(name, videos.slug(event['video']), event['frame'])), picture)
    return found


def main(argv=None):
    from tools import eval_events
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('what', choices=('run', 'table', 'compare', 'strips'))
    parser.add_argument('names', nargs='+')
    parser.add_argument('--sets', default='work', help='work, check, street')
    parser.add_argument('--videos', default='')
    parser.add_argument('--pairs', default='', help='subsense.simple,gsoc.ocsort; all by default')
    parser.add_argument('--part', default='1/1')
    parser.add_argument('--set', action='append', default=[], metavar='KEY=VALUE')
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sets, chosen = args.sets.split(','), [v for v in args.videos.split(',') if v]
    if args.what == 'table':
        rows = load(args.names[0], sets, chosen)
        print(table(rows), *event_lines(events([a for r in rows for a in r['alerts']])), sep='\n')
    elif args.what == 'compare':
        print(comparison(*(load(name, sets, chosen) for name in args.names)))
    elif args.what == 'strips':
        print(*event_lines(write_strips(args.names[0], sets)), sep='\n')
    else:
        from tools.comparator import collect
        extra = {k: eval_events._parse_override(v) for k, v in (item.split('=', 1) for item in args.set)}
        pairs = [tuple(pair.split('.')) for pair in args.pairs.split(',') if pair] or PAIRS
        cv2.setNumThreads(1)
        tasks = [(STREET_S * STREET_FPS if video == STREET else collect.cost(video, 'gsoc') / 35.0, (video, *pair))
                 for each in sets for video in videos_of(each) if not chosen or video in chosen for pair in pairs]
        with collect.own_folders():
            for task in collect.portion(tasks, args.part):
                path = path_of(args.names[0], *task)
                if path.exists():
                    continue
                begin = time.perf_counter()
                row = run_video(*task, extra=extra, looks=WORK / 'looks' / args.names[0])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(row), encoding='utf-8')
                print(time.strftime('%H:%M'), *task, 'false', row['false'], '{:.0f} s'.format(time.perf_counter() - begin), flush=True)


if __name__ == '__main__':
    main()
