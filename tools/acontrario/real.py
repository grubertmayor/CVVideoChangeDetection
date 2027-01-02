"""S23: E+ and G on real videos only, one table per type of scene.

Both begin at the first picture of an empty stretch of at least 10 s, each with a model of its own. E+ learns from there until the
first object that has to be caught comes, half a minute at most; then the looks, the limits and the history of the noise stay as they
are. A second run of E+ goes on learning to the end; it serves to find causes and is not the result.

``real_starts.json`` holds the frames (from 0) of the CDnet videos: where the empty stretch begins and where the first object comes,
inside the part that the ground truth looks at; or why the video is out. What is known about the street of the user, when somebody
passed there, stays on this PC (``.bench/s23/street_*.json``).
"""
import itertools
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from tools import eval_events, false_alerts, track_real
from tools.acontrario import clips, evaluate, pipeline, rows, store, truth, work
from tools.acontrario.scene import Seen
from tools.acontrario.truth import Truth

WORK = track_real.ROOT / '.bench' / 's23'
STARTS = Path(__file__).with_name('real_starts.json')
MARKS = Path(__file__).with_name('real_marks.json')
SHEETS = track_real.ROOT / 'screenshots' / 's23'
MOST_S, CHUNK_S = 30, 60
NOTHING = 'немає відео з 10 с порожньої сцени'
TYPES = (
    ('фонтан', ('dynamicBackground/fountain01', 'dynamicBackground/fountain02')),
    ('вода', ('dynamicBackground/boats', 'dynamicBackground/canoe')),
    ('листя, гілки', ('dynamicBackground/overpass', 'dynamicBackground/fall', 'own/street')),
    ('сніг', ('badWeather/blizzard', 'badWeather/skating', 'badWeather/snowFall', 'badWeather/wetSnow')),
    ('тіні', ('shadow/backdoor', 'shadow/bungalows', 'shadow/busStation', 'shadow/copyMachine', 'shadow/cubicle', 'shadow/peopleInShade')),
    ('ніч, фари', ('nightVideos/bridgeEntry', 'nightVideos/busyBoulvard', 'nightVideos/fluidHighway', 'nightVideos/streetCornerAtNight',
                   'nightVideos/tramStation', 'nightVideos/winterStreet')),
    ('камера тремтить', ('cameraJitter/badminton', 'cameraJitter/boulevard', 'cameraJitter/sidewalk', 'cameraJitter/traffic')),
    ('марево', tuple('turbulence/turbulence{}'.format(n) for n in range(4))),
    ('залишені речі, стоянка', tuple('intermittentObjectMotion/' + name for name in (
        'abandonedBox', 'parking', 'sofa', 'streetLight', 'tramstop', 'winterDriveway'))),
    ('звичайні', ('baseline/highway', 'baseline/office', 'baseline/pedestrians', 'baseline/PETS2006')),
)


def starts():
    return clips.read_json(STARTS)


# -- a video from its empty stretch on

@dataclass
class Piece(clips.Clip):
    begin: int = 0                     # the frame of the video (from 0) that is the first one here

    @property
    def folder(self):
        return WORK / 'clips' / self.name


def _later(frames, begin):
    return {str(int(frame) - begin): each for frame, each in frames.items() if int(frame) > begin}


def piece(clip, begin):
    """The clip without its first ``begin`` frames. Objects that came before are still there, but nobody has to find them."""
    old = clip.truth
    events = [dict(e, **{key: e[key] - begin for key in ('first_object_frame', 'motion_start_frame', 'last_frame') if e.get(key)})
              for e in old.row['events'] if e['first_object_frame'] > begin]
    row = dict(old.row, events=events, eval_first=max(1, old.row['eval_first'] - begin), eval_last=old.row['eval_last'] - begin)
    gt = dict(old.gt, objects=_later(old.gt['objects'], begin), dontcare=_later(old.gt['dontcare'], begin))
    pixels = None if old.pixels is None else lambda index: old.pixels(index + begin)
    return Piece(clip.name, clip.fps, clip.night, clip.size, clip.count - begin, lambda: itertools.islice(clip.frames(), begin, None),
                 Truth(row, gt, old.size, pixels), clip.cause, {'video': clip.about.get('video', clip.name)}, begin=begin)


def cdnet(video):
    """The whole video, old or new, to the last frame with an answer."""
    from unittest import mock
    from tools.comparator import alerts, collect
    from tools.opt import evaluate as scoring
    row, folder = alerts.row_of(video)
    with mock.patch.object(track_real, 'CLIPS', folder):
        gt = scoring.load_gt(row, folder)
    row, (path, _gt) = clips.answered(row, video, gt['step']), collect.clip_of(video)
    size, count = tuple(gt['size']), int(row['eval_last'])
    return clips.Clip(video.replace('/', '_'), float(row['fps']), bool(row['night']), size, count,
                      lambda: itertools.islice(eval_events.iter_frames(path), count),
                      Truth(row, gt, size, false_alerts._truth_of(video, gt)), '', {'video': video})


# -- E+

def learning_ends(first_object, fps):
    """The first frame that is not learned from any more."""
    most = int(round(MOST_S * fps))
    return most if first_object is None else min(most, first_object)


def scores(recorded, setting, until=None):
    """(Seen, factor per sight, seconds it learned). Nothing is learned from the frame ``until`` on; None: it goes on to the end."""
    clip, sights = recorded.clip, recorded.sights
    if until is None:
        seen, _ = store.watch(recorded, setting.scene)
        return seen, rows.live_factor(sights, seen, setting.rule), round(clip.count / clip.fps, 3)
    last = [index for index in store.learned_frames(clip, setting.scene) if index < until][-1]
    learning, frozen = store.watch(recorded, setting.scene, 0, last + 1, (last / clip.fps,))
    scene, chunk = frozen[last / clip.fps], int(CHUNK_S * clip.fps)
    parts = [learning] + [scene.frozen().see(0.0, recorded.batch(first, min(first + chunk, clip.count)))
                          for first in range(last + 1, clip.count, chunk)]
    seen = Seen(*(np.concatenate([getattr(part, name) for part in parts]) for name in ('x', 'rank', 'noise', 'known')))
    then = store.cut(sights, 0, last + 1)
    factor = np.full(len(sights), rows.noise_factor(then, learning, setting.rule, [last / clip.fps])[0])
    factor[:len(then)] = rows.live_factor(then, learning, setting.rule)
    return seen, factor, round(last / clip.fps, 3)


# -- the recordings of the street

def own():
    """{'own/street': {begin, first, fps, count}}; empty where the recording is missing."""
    path = WORK / 'street_starts.json'
    return clips.read_json(path) if path.exists() else {}


def street(video):
    """The 21 minutes by day that S16 to S22 used, with the objects marked by eye in S22."""
    from tools.acontrario import long_video
    about = own()[video]
    marked = clips.street_marks()
    if not marked:
        raise FileNotFoundError('{}: without it nobody would have passed on the street'.format(clips.WORK / 'street_marks.json'))
    fps, count, size = float(about['fps']), about['count'], (long_video.WIDTH, long_video.HEIGHT)
    objects = {number: (each['kind'], {int(f): box for f, box in each['boxes'].items()}) for number, each in marked.items()}
    return clips.Clip(video.replace('/', '_'), fps, False, size, count, lambda: long_video.street(0, count),
                      clips.truth_of_boxes(video, fps, count, size, objects), '', {'video': video})


def chosen():
    """{video: {'begin', 'first', ...}} of everything that is in."""
    return {video: about for video, about in {**starts(), **own()}.items() if 'begin' in about}


def prepared(video):
    """(the piece, its first frame that is not learned from)"""
    about = chosen()[video]
    whole = street(video) if video.startswith('own/') else cdnet(video)
    first = about['first'] and about['first'] - about['begin']
    return piece(whole, about['begin']), learning_ends(first, whole.fps)


# -- one video

def shown(found, alerts, clip):
    """What came of these alerts; frames in the numbers of the whole video, from 1."""
    score, sights = found.score(alerts), found.sights
    at = {(int(f) + 1, int(t)): i for i, (f, t) in enumerate(zip(sights.frame, sights.track))}
    false = [{'video': clip.about['video'], 'frame': frame + clip.begin, 'track': track, 'kind': 'false', 'fps': clip.fps,
              'box': [float(v) for v in sights.box[at[frame, track]]]} for frame, track in score['false']]
    return {'false': false, 'shadow': len(score['shadow']), 'missed': [o['id'] for o in score['objects'] if not o['shown']]}


def run(video):
    """Everything about one video, kept in results/; what is there already is not done again."""
    path = WORK / 'results' / (video.replace('/', '_') + '.json')
    if path.exists():
        found = clips.read_json(path)
        if found['begin'] != chosen()[video]['begin']:
            raise ValueError('{} is from another beginning of the video: delete it and its folder in clips/'.format(path))
        return found
    clip, until = prepared(video)
    setting, out = work.BEST, {}
    store.masks(clip, setting.colour)
    store.extract(clip, setting.looks, [(setting.colour, setting.smallest)])
    recorded, found = setting.recorded(clip), evaluate.judged(clip, setting)
    for who, end in (('E+', until), ('E+ on', None)):
        seen, factor, seconds = scores(recorded, setting, end)
        evaluate.keep(_file(clip, 'seen', who), seen)
        np.save(_file(clip, 'factor', who), factor)
        out[who] = dict(shown(found, rows.decide(found.sights, seen, setting.rule, factor, ('E',))['E'], clip), learned_s=seconds)
    sights, alerts, _about = pipeline.stored(clip)
    masks = track_real.recorded_masks(clip.folder / 'masks_whole.pkl', 'subsense', pipeline.settings(clip), clip.fps, clip.frames)
    out['G'] = shown(truth.judge(sights, clip.truth, masks.__getitem__), alerts, clip)
    largest = {}
    for frame, boxes in clip.truth.gt['objects'].items():
        for x1, y1, x2, y2, number in boxes:
            if (x2 - x1) * (y2 - y1) > largest.get(number, (0,))[0]:
                largest[number] = (x2 - x1) * (y2 - y1), round(x2 - x1), round(y2 - y1)
    objects = [{'id': name, 'kind': e['kind'], 'first': e['first_object_frame'] + clip.begin, 'last': e['last_frame'] + clip.begin,
                'size': largest.get(name, (0, 0, 0))[1:]} for name, e in found.events]
    about = {'video': video, 'begin': clip.begin, 'fps': clip.fps, 'count': clip.count, 'learned_s': out['E+']['learned_s'], 'objects': objects, 'runs': out}
    clips.write_json(path, about)
    return about


# -- counting

def events(alerts, marks=()):
    """False alerts at one place within a second are one; what the eye found to be no false one is left out."""
    filled = [dict({'model': a['who'], 'tracker': '', 'reason': '', 'cause': ''}, **a) for a in alerts]
    return false_alerts.events([false_alerts.judged(alert, marks) for alert in filled])


def marks():
    """What the eye said: that of S21, and that of this run; about the street only on this PC."""
    street = WORK / 'street_marks.json'
    return clips.read_json(MARKS) + (clips.read_json(street) if street.exists() else []) + false_alerts.marks()


def results(known=None):
    """The finished videos, their false alerts judged by the marks and put together into events."""
    known, out = marks() if known is None else known, []
    for path in sorted((WORK / 'results').glob('*.json')):
        found = clips.read_json(path)
        for who, each in found['runs'].items():
            each['events'] = events([dict(alert, who=who) for alert in each['false']], known)
        out.append(found)
    return out


def _numbers(found):
    return [len(found), sum(len(r['objects']) for r in found),
            *(v for who in ('E+', 'G') for v in (sum(len(r['runs'][who]['events']) for r in found), sum(len(r['runs'][who]['missed']) for r in found)))]


def table(found, types=TYPES):
    lines = ['| тип сцени | відео | об\'єктів | E+ хибних | E+ пропущено | G хибних | G пропущено |', '|---' * 7 + '|']
    for name, videos in types:
        mine = [r for r in found if r['video'] in videos]
        lines.append('| {} | {} |'.format(name, ' | '.join(map(str, _numbers(mine)))) if mine else '| {} | 0 | {} | | | | |'.format(name, NOTHING))
    return '\n'.join([*lines, '| **разом** | {} |'.format(' | '.join(map(str, _numbers(found))))])


def line(found):
    return '{:36s} learned {:5.1f} s | '.format(found['video'], found['learned_s']) + ' | '.join('{}: false {}, shadow {}, missed {} of {}'.format(
        who, len(each['false']), each['shadow'], len(each['missed']), len(found['objects'])) for who, each in found['runs'].items())


def report():
    """The table per type, the sum of the run that goes on learning, and the table per video. What is not finished is named first."""
    found, known = results(), marks()
    missing, new = sorted(set(chosen()) - {r['video'] for r in found}), len(unjudged(found, known))
    warnings = ['NOT FINISHED: ' + ', '.join(missing)] * bool(missing) + ['NOT JUDGED BY EYE: {}'.format(new)] * bool(new)
    on = [r['runs']['E+ on'] for r in found]
    lines = [*warnings, table(found), '', 'E+ goes on learning: false {}, missed {}'.format(sum(len(r['events']) for r in on), sum(len(r['missed']) for r in on)), '',
             table(found, [(r['video'], (r['video'],)) for r in found])]
    return '\n'.join([*lines, '', *('{} learned {:.1f} s from {:.1f} s on'.format(r['video'], r['learned_s'], r['begin'] / r['fps']) for r in found)])


# -- for the eye

def unjudged(found, known):
    """Events out of all runs together that no mark says anything about, in an order that tells nothing."""
    alerts = [alert for r in found for each in r['runs'].values() for alert in each['false']]
    happened = events([dict(a, who='') for a in alerts if false_alerts.judged(a, known) is a])
    return [happened[i] for i in np.random.default_rng(23).permutation(len(happened))]


def _whole(video):
    return street(video) if video.startswith('own/') else cdnet(video)


def _panel(picture, box, title):
    """The whole picture, and the place of the box four times as large."""
    whole, (x1, y1, x2, y2) = cv2.resize(picture, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC), (int(round(v)) for v in box)
    cv2.rectangle(whole, (2 * x1 - 3, 2 * y1 - 3), (2 * x2 + 3, 2 * y2 + 3), (0, 255, 255), 1)
    cv2.putText(whole, title, (4, 14), 0, .45, (0, 255, 255), 1)
    middle, high, wide = ((x1 + x2) // 2, (y1 + y2) // 2), picture.shape[0], picture.shape[1]
    left, top = max(0, min(wide - 160, middle[0] - 80)), max(0, min(high - 100, middle[1] - 50))
    near = cv2.resize(picture[top:top + 100, left:left + 160], (whole.shape[1], whole.shape[1] * 100 // 160), interpolation=cv2.INTER_CUBIC)
    scale = whole.shape[1] / 160
    cv2.rectangle(near, (int((x1 - left) * scale) - 2, int((y1 - top) * scale) - 2), (int((x2 - left) * scale) + 2, int((y2 - top) * scale) + 2), (0, 255, 255), 1)
    return np.vstack([whole, near])


def pictures(happened, folder):
    """A file per event: one second before, the alert, one second later. ``happened``: {name of the file: event}."""
    folder.mkdir(parents=True, exist_ok=True)
    for video in {event['video'] for event in happened.values()}:
        clip, mine = _whole(video), {name: event for name, event in happened.items() if event['video'] == video}
        step = int(clip.fps)
        wanted = {f for event in mine.values() for f in (event['frame'] - step, event['frame'], event['frame'] + step)}
        kept = {number: frame.copy() for number, frame in enumerate(itertools.islice(clip.frames(), max(wanted)), start=1) if number in wanted}
        for name, event in mine.items():
            at = [(f, kept[f]) for f in (event['frame'] - step, event['frame'], event['frame'] + step) if f in kept]
            box = event['alerts'][0]['box']
            cv2.imwrite(str(folder / name), np.hstack([_panel(frame, box, '{} {:.1f} s'.format(video, (f - 1) / clip.fps)) for f, frame in at]))


def looks():
    happened = {'{:03d}.png'.format(n): event for n, event in enumerate(unjudged(results(), marks()), start=1)}
    pictures(happened, SHEETS / 'judge')
    clips.write_json(WORK / 'looks.json', {name: {k: e[k] for k in ('video', 'frame', 'box')} | {'last': e['alerts'][-1]['frame']} for name, e in happened.items()})
    return '{} pictures in {}'.format(len(happened), SHEETS / 'judge')


def keep_pictures():
    """Of every false alert that stays one, sorted by who gave it."""
    count = 0
    for who in ('E+', 'G'):
        happened = {'{}_{:.1f}s_x{:.0f}_{}.png'.format(r['video'].replace('/', '_'), (e['frame'] - 1) / r['fps'], e['box'][0], e['cause'].replace(' ', '_')): e
                    for r in results() for e in r['runs'][who]['events']}
        pictures(happened, SHEETS / who)
        count += len(happened)
    return '{} pictures in {}'.format(count, SHEETS)


# -- why

def there_too(event, alerts, own_tracks=False):
    """Does another run alert at this place within a second, or on one of the same tracks? ``own_tracks``: its numbers are other ones."""
    tracks = {alert['track'] for alert in event['alerts']}
    if not own_tracks and any(alert['track'] in tracks for alert in alerts):
        return True
    both = [dict(a, model=who, tracker='', reason='', cause='') for who, some in (('mine', event['alerts']), ('other', alerts)) for a in some]
    return any(len(together['pairs']) > 1 for together in false_alerts.events(both))


def _file(clip, kind, who):
    return clip.folder / '{}_{}.{}'.format(kind, who.replace(' ', '_'), 'npz' if kind == 'seen' else 'npy')


def _object(video, about, fps):
    return '{} {} {} {}x{} px {:.1f}-{:.1f} s'.format(video, about['id'], about['kind'], *about['size'], (about['first'] - 1) / fps, about['last'] / fps)


def ours(found):
    """Text: what our program did wrong on a video, and whether E+ did it too."""
    runs, video, fps = found['runs'], found['video'], found['fps']
    return ['G false {} {:.1f} s «{}» | E+: {}'.format(video, (event['frame'] - 1) / fps, event['cause'], 'alerts too' if there_too(
                event, runs['E+']['false'], own_tracks=True) else 'no alert') for event in runs['G']['events']] + [
            'G missed {} | E+: {}'.format(_object(video, about, fps), 'misses it too' if about['id'] in runs['E+']['missed'] else 'shows it')
            for about in found['objects'] if about['id'] in runs['G']['missed']]


def why():
    """Text: for every false alert of E+ what it knew, and whether the run that goes on learning alerts there too; for every object it
    missed the first step that lost it, and who shows it. Then the same of our program, without the steps."""
    lines, setting, everything = [], work.BEST, results()
    for r in everything:
        mine, runs = r['runs']['E+'], r['runs']
        if not mine['events'] and not mine['missed']:
            continue
        clip, _until = prepared(r['video'])
        if not _file(clip, 'seen', 'E+').exists():
            raise FileNotFoundError('{}: the records are deleted, delete results/ of this video too and run it again'.format(clip.folder))
        found, rule, masks = evaluate.judged(clip, setting), setting.rule, store.masks(clip, setting.colour)
        seen, factor = ({who: read(_file(clip, kind, who)) for who in ('E+', 'E+ on')} for kind, read in (('seen', evaluate.kept), ('factor', np.load)))
        for event in mine['events']:
            alert = event['alerts'][0]
            knew = {who: evaluate.evidence(found.sights, seen[who], rule, factor[who], alert['track'], alert['frame'] - 1 - clip.begin) for who in seen}
            lines.append('E+ false {} {:.1f} s, learned {:.1f} s, «{}» | goes on learning: {} | G: {} | {}'.format(
                r['video'], (event['frame'] - 1) / clip.fps, r['learned_s'], event['cause'],
                *('alerts too' if there_too(event, runs[who]['false'], who == 'G') else 'no alert' for who in ('E+ on', 'G')), knew))
        for about in (o for o in r['objects'] if o['id'] in mine['missed']):
            lines.append('E+ missed {}: {} | {}'.format(
                _object(r['video'], about, clip.fps),
                evaluate.why_missed(about['id'], found.sights, seen['E+'], found, masks.__getitem__, rule, factor['E+'], 'E'),
                ', '.join('{} {}'.format(who, 'misses it too' if about['id'] in runs[who]['missed'] else 'shows it') for who in ('E+ on', 'G'))))
    return '\n'.join([*lines, *(line for r in everything for line in ours(r))])
