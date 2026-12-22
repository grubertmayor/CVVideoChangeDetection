"""Build the optimization datasets (A1, A4-A7) under datasets/.

Steps (each resumable; outputs already present are kept):
  analyze   native GT analysis per CDnet video -> datasets/cache/<video>.json
  cdnet     plain CDnet clips at 320 px, H.264 (decimated per the FPS plan),
            plus the native-rate robustness subset
  sprites   sprite bank from TUNE and VALIDATION videos
  compose   day composites, night IR composites, night negatives
  procedural  A6 slice of tools.make_eval_clips (no corruption/exposure/jitter)
  manifest  datasets/MANIFEST.json and the per-split report

Labels: datasets/clips/labels.json (eval_events-compatible rows with an
extra ``events`` list) and one <clip>.gt.json per CDnet-based clip with
per-frame objects and don't-care zones for alert attribution.

  python -m tools.opt.build_datasets [--steps analyze,cdnet,...]
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import json
import logging
import math
import time
from pathlib import Path

import cv2
import numpy as np

from tools.opt import compose
from tools.opt.cdnet import LazyMasks, Video
from tools.opt.encode import write_h264
from tools.opt.fetch_cdnet import CATEGORIES, DEFAULT_ROOT
from tools.opt.fps_plan import ASSUMED_FPS, duplicate_share, plan
from tools.opt.gt_events import analyze, estimate_fps
from tools.opt.splits import CDNET_SPLITS, SPLIT_SEEDS, is_night, split_of
from tools.opt.sprites import MAX_SPRITES_PER_VIDEO, SPRITE_ROOT, load_bank, save_sprite, sprite_from_event

LOG = logging.getLogger('build_datasets')
DATASETS = Path(DEFAULT_ROOT).parent
CACHE = DATASETS / 'cache'
CLIPS = DATASETS / 'clips'
PROCESSING_SIDE = 320
NATIVE_FPS = ASSUMED_FPS

# Composition mix [ПРИПУЩЕННЯ]
SCENARIOS = (('single', 0.4), ('side_by_side', 0.15), ('crossing', 0.15),
             ('pause', 0.15), ('sequential', 0.15))
OBJECT_MIX = (('person', 0.35), ('car', 0.25), ('truck', 0.1),
              ('bird_passing', 0.15), ('bird_approaching', 0.15))
PERSPECTIVE_SHARE = 0.2
LEAD_SECONDS = 2.0
GAP_SECONDS = (3.0, 6.0)
NIGHT_COMPOSITE_CATEGORIES = ('dynamicBackground', 'badWeather', 'nightVideos')
PROCEDURAL_EXCLUDED = ('jitter', 'exposure', 'ir_switch', 'corrupt')


def all_videos():
    return ['{}/{}'.format(c, v) for c, vs in CATEGORIES.items() for v in vs]


def slug(name):
    return name.replace('/', '_')


def processing_size(shape, side=PROCESSING_SIDE):
    """(width, height) at the app's processing scale, rounded to even."""
    height, width = shape[:2]
    scale = min(1.0, side / max(height, width))
    even = lambda value: max(2, int(round(value * scale / 2.0)) * 2)  # noqa: E731
    return even(width), even(height)


def _json_default(value):
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    raise TypeError(type(value))


def write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.part')
    tmp.write_text(json.dumps(payload, default=_json_default), encoding='utf-8')
    tmp.replace(path)


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


# ------------------------------------------------------------------ analyze

def step_analyze(videos):
    for name in videos:
        out = CACHE / (slug(name) + '.json')
        if out.is_file():
            continue
        started = time.time()
        video = Video(name)
        masks = LazyMasks(video, 1)
        result = analyze(masks, fps=NATIVE_FPS, roi=video.roi,
                         first_frame=video.roi_first, last_frame=video.roi_last, with_dontcare=False)
        payload = {
            'events': result['events'],
            'objects': {str(k): v for k, v in result['objects'].items()},
            'raw_fps_estimate': estimate_fps(result['events']),
            'duplicate_share': duplicate_share(masks, video.roi_first, video.roi_last),
        }
        write_json(out, payload)
        LOG.info('analyze %s: %d events (%.0f s)', name, len(result['events']), time.time() - started)


def fps_table():
    raw = {}
    shares = {}
    for name in all_videos():
        cached = read_json(CACHE / (slug(name) + '.json'))
        raw[name] = cached['raw_fps_estimate']
        shares[name] = cached['duplicate_share']
    return plan(raw, shares)


# ------------------------------------------------------------------ cdnet

class ResizedMasks:
    """GT masks of a stepped video at the processing size, read on demand."""

    def __init__(self, video, natives, size):
        self.video, self.natives, self.size = video, natives, size

    def __len__(self):
        return len(self.natives)

    def __getitem__(self, index):
        return cv2.resize(self.video.gt(self.natives[index]), self.size, interpolation=cv2.INTER_NEAREST)


def _resized_frames(video, natives, size):
    for native in natives:
        yield cv2.resize(video.frame(native), size, interpolation=cv2.INTER_AREA)


def _gt_payload(video, natives, size, fps, extra=None):
    roi = cv2.resize(video.roi.astype(np.uint8) * 255, size, interpolation=cv2.INTER_NEAREST) > 127
    masks = ResizedMasks(video, natives, size)
    first = next(k for k, n in enumerate(natives, start=1) if n >= video.roi_first)
    last = max(k for k, n in enumerate(natives, start=1) if n <= video.roi_last)
    result = analyze(masks, fps=fps, roi=roi, first_frame=first, last_frame=last)
    for event in result['events']:
        event['object_id'] = 'c{}'.format(event['object_id'])   # same ids as 'objects'
    payload = {
        'events': result['events'],
        'objects': {str(k): [box[:4] + ['c{}'.format(box[4])] for box in v]
                    for k, v in result['objects'].items()},
        'dontcare': {str(k): v for k, v in result['dontcare'].items()},
        'eval_first': first,
        'eval_last': last,
        'size': list(size),
    }
    payload.update(extra or {})
    return payload, roi


def label_row(clip, payload, fps, split, night, source, extra=None):
    events = sorted(payload['events'], key=lambda e: (e['first_object_frame'], str(e.get('object_id'))))
    first = events[0]['first_object_frame'] if events else payload['eval_first']
    motion = events[0]['motion_start_frame'] if events else None
    row = {
        'clip': clip,
        'first_object_frame': int(first),
        'motion_start_frame': None if motion is None else int(motion),
        'fps': float(fps),
        'negative': not events,
        'kind': source,
        'corrupted_frames': [],
        'events': events,
        'gt': clip.rsplit('.', 1)[0] + '.gt.json',
        'split': split,
        'night': bool(night),
        'source': source,
        'eval_first': payload['eval_first'],
        'eval_last': payload['eval_last'],
    }
    row.update(extra or {})
    return row


def step_cdnet(videos, rows):
    table = fps_table()
    for name in videos:
        video = Video(name)
        entry = table[name]
        size = processing_size(video.shape)
        variants = [('cdnet', entry['step'], entry['fps'])]
        if not entry['outlier']:
            variants.append(('cdnet_native', 1, NATIVE_FPS))
        for folder, step, fps in variants:
            clip = '{}/{}.mp4'.format(folder, slug(name))
            path = CLIPS / clip
            natives = video.stepped(step)
            gt_path = CLIPS / (clip.rsplit('.', 1)[0] + '.gt.json')
            if not path.is_file() or not gt_path.is_file():
                started = time.time()
                payload, roi = _gt_payload(video, natives, size, fps, {'video': name, 'step': step})
                path.parent.mkdir(parents=True, exist_ok=True)
                write_h264(_resized_frames(video, natives, size), path, fps)
                cv2.imwrite(str(path.with_suffix('.roi.png')), roi.astype(np.uint8) * 255)
                write_json(gt_path, payload)
                LOG.info('cdnet %s: %d frames (%.0f s)', clip, len(natives), time.time() - started)
            payload = read_json(gt_path)
            rows.append(label_row(
                clip, payload, fps, split_of(name), is_night(name),
                'cdnet' if folder == 'cdnet' else 'cdnet_native',
                {'video': name, 'step': step, 'fps_assumed': True,
                 'fps_estimate': entry['fps_estimate'], 'fps_outlier': entry['outlier'],
                 'robustness': folder == 'cdnet_native', 'roi': clip.rsplit('.', 1)[0] + '.roi.png'},
            ))


# ------------------------------------------------------------------ sprites

def step_sprites(videos):
    for name in videos:
        split = split_of(name)
        if is_night(name):
            continue        # night sprites carry headlights
        marker = SPRITE_ROOT / split / ('.done_' + slug(name))
        if marker.is_file():
            continue
        video = Video(name)
        cached = read_json(CACHE / (slug(name) + '.json'))
        objects = {int(k): v for k, v in cached['objects'].items()}
        count = 0
        for event in cached['events']:
            if count >= MAX_SPRITES_PER_VIDEO:
                break
            made = sprite_from_event(event, objects, video.frame, video.gt, video.shape)
            if made is None:
                continue
            frames, meta = made
            meta['video'] = name
            save_sprite(SPRITE_ROOT / split / '{}_{}'.format(slug(name), event['object_id']), frames, meta)
            count += 1
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(count))
        LOG.info('sprites %s: %d', name, count)


# ------------------------------------------------------------------ compose

def _choice(rng, weighted):
    names, weights = zip(*weighted)
    weights = np.array(weights, float)
    return names[int(rng.choice(len(names), p=weights / weights.sum()))]


def _pick_sprite(bank, kind, rng):
    if kind == 'person':
        pool = [s for s in bank if s.kind == 'person']
    else:
        pool = [s for s in bank if s.kind == 'vehicle']
        if kind == 'truck':
            long_ones = [s for s in pool if s.meta['width'] >= 2.0 * s.meta['height']]
            pool = long_ones or pool
    if not pool:
        raise RuntimeError('sprite bank has no {} sprites'.format(kind))
    return pool[int(rng.integers(len(pool)))]


def _make_track(kind, bank, width, height, fps, rng, start, scenario, night, **kwargs):
    if kind.startswith('bird'):
        return compose.bird(kind, width, height, fps, rng, start, scenario, night=night)
    sprite = _pick_sprite(bank, kind, rng)
    if scenario == 'single' and rng.random() < PERSPECTIVE_SHARE and 'perspective' not in kwargs:
        low, high = compose.CLASSES[kind][2]
        a, b = float(rng.uniform(low, (low + high) / 2)), float(rng.uniform((low + high) / 2, high))
        kwargs['perspective'] = (a, b) if rng.random() < 0.5 else (b, a)
        scenario = 'approaching' if kwargs['perspective'][1] > kwargs['perspective'][0] else 'receding'
    return compose.ground_object(kind, sprite, width, height, fps, rng, start, scenario, night=night, **kwargs)


def plan_scenario(bank, width, height, fps, rng, start, night):
    scenario = _choice(rng, SCENARIOS)
    kind = _choice(rng, OBJECT_MIX)
    if scenario == 'single' or (kind.startswith('bird') and scenario == 'pause'):
        return [_make_track(kind, bank, width, height, fps, rng, start, 'single', night)]
    if scenario == 'pause':
        frames = int(rng.uniform(1.0, 3.0) * fps)
        return [_make_track(kind, bank, width, height, fps, rng, start, 'pause', night, pause_frames=frames)]
    if scenario == 'sequential':
        other = _choice(rng, OBJECT_MIX)
        delay = int(round(rng.uniform(0.5, 3.0) * fps))
        return [_make_track(kind, bank, width, height, fps, rng, start, 'sequential', night),
                _make_track(other, bank, width, height, fps, rng, start + delay, 'sequential', night)]
    first = _make_track(kind, bank, width, height, fps, rng, start, scenario, night)
    second_rng_state = rng.integers(1 << 30)
    second = _make_track(kind, bank, width, height, fps, np.random.default_rng(second_rng_state),
                         start, scenario, night,
                         **({} if kind.startswith('bird') else {'size_px': first.sizes[0], 'speed_mps': first.speed_mps}))
    if kind.startswith('bird'):
        return [first, second]
    if scenario == 'side_by_side':
        offset = (first.sizes[0] * rng.uniform(0.8, 1.5))
        (x0, y0), (x1, y1) = first.positions[0], first.positions[-1]
        horizontal = abs(x1 - x0) >= abs(y1 - y0)
        shift = (0, offset) if horizontal else (offset, 0)
        second.positions = [(x + shift[0], y + shift[1]) for x, y in first.positions]
        second.sizes = list(first.sizes)
    else:   # crossing: the same path reversed
        second.positions = list(reversed(first.positions))
        second.sizes = list(reversed(first.sizes))
    # the sprite must face the direction of its new path
    (sx0, _), (sx1, _) = second.positions[0], second.positions[-1]
    grow = second.sizes if len(set(second.sizes)) > 1 else None
    second.images = compose.sprite_images(second.sprite, second.sizes[0], True, (sx1 - sx0) or 1.0,
                                          np.random.default_rng(second_rng_state), grow=grow)
    return [first, second]


def _track_end(tracks):
    return max(t.start + len(t.positions) for t in tracks)


def schedule(bank, width, height, fps, rng, first, last, night):
    """Scenario groups one after another within [first, last] (1-based)."""
    tracks = []
    t = first - 1 + int(LEAD_SECONDS * fps)
    while t < last:
        group = plan_scenario(bank, width, height, fps, rng, t, night)
        if _track_end(group) > last - 1:
            break
        tracks.extend(group)
        t = _track_end(group) + int(rng.uniform(*GAP_SECONDS) * fps)
    return tracks


def finish_frames(frames, ir=None, ir_rng=None, noise=None):
    for frame in frames:
        if ir is not None:
            frame = compose.ir_transform(frame, ir_rng, ir)
        if noise is not None:
            frame = noise.draw(frame)
        yield frame


def step_compose(videos, rows):
    banks = {split: load_bank(split) for split in ('tune', 'validation', 'holdout')}
    table = fps_table()
    order = all_videos()
    for name in sorted(videos):
        index = order.index(name)          # fixed per video, independent of --videos
        split = split_of(name)
        bank = banks[split]
        video = Video(name)
        entry = table[name]
        fps, step = entry['fps'], entry['step']
        size = processing_size(video.shape)
        natives = video.stepped(step)
        jobs = []
        if not is_night(name):
            jobs.append(('day', False, None))
        if video.category in NIGHT_COMPOSITE_CATEGORIES:
            jobs.append(('night', True, None))
            jobs.append(('nightneg', True, compose.NightNoise.KINDS[index % 3]))
        for tag, night, noise_kind in jobs:
            clip = 'composite/{}_{}.mp4'.format(tag, slug(name))
            path = CLIPS / clip
            gt_path = CLIPS / (clip.rsplit('.', 1)[0] + '.gt.json')
            seed = SPLIT_SEEDS[split] + index * 10 + len(tag)
            if not path.is_file() or not gt_path.is_file():
                started = time.time()
                rng = np.random.default_rng(seed)
                payload, roi = _gt_payload(video, natives, size, fps, {'video': name, 'step': step, 'seed': seed})
                shape = (size[1], size[0])
                ir = compose.ir_params(shape, rng) if night else None
                ir_rng = np.random.default_rng(int(rng.integers(1 << 30)))
                noise = compose.NightNoise(noise_kind, shape, fps, rng) if noise_kind else None
                tracks = [] if tag == 'nightneg' else schedule(
                    bank, size[0], size[1], fps, rng, payload['eval_first'], payload['eval_last'], night)
                boxes = [dict() for _ in tracks]
                path.parent.mkdir(parents=True, exist_ok=True)
                frames = compose.render_iter(_resized_frames(video, natives, size), tracks, boxes)
                write_h264(finish_frames(frames, ir, ir_rng, noise), path, fps)
                events = []
                for number, (track, track_boxes) in enumerate(zip(tracks, boxes), start=1):
                    event = compose.event_label(track, track_boxes)
                    if event is None:
                        continue
                    event['object_id'] = 's{}'.format(number)
                    events.append(event)
                    for frame, box in track_boxes.items():
                        payload['objects'].setdefault(str(frame), []).insert(0, box + [event['object_id']])
                payload['cdnet_events'] = payload['events']
                payload['events'] = sorted(events, key=lambda e: e['first_object_frame'])
                payload['night_noise'] = noise_kind
                cv2.imwrite(str(path.with_suffix('.roi.png')), roi.astype(np.uint8) * 255)
                write_json(gt_path, payload)
                LOG.info('compose %s: %d events (%.0f s)', clip, len(events), time.time() - started)
            payload = read_json(gt_path)
            rows.append(label_row(
                clip, payload, fps, split, night, 'composite_' + tag,
                {'video': name, 'step': step, 'fps_assumed': True, 'seed': payload.get('seed'),
                 'night_noise': payload.get('night_noise'), 'robustness': False,
                 'roi': clip.rsplit('.', 1)[0] + '.roi.png'},
            ))


# ------------------------------------------------------------------ procedural

PROCEDURAL_CLASS = {
    'person_walker': 'person', 'silhouette_walker': 'person', 'small_mover': 'person',
    'vehicle': 'vehicle', 'vehicle_shape': 'vehicle', 'still_then_slow': 'person',
    'fast_mover': 'person',
}


def step_procedural(rows):
    from tools import make_eval_clips

    base = [spec for spec in make_eval_clips.build_specs()
            if not any(word in spec['kind'] or word in spec['name'] for word in PROCEDURAL_EXCLUDED)
            and not spec.get('corruptions')]
    for split, prefix in (('tune', ''), ('validation', 'val_'), ('holdout', 'hold_')):
        for spec in base:
            spec = dict(spec, name=prefix + spec['name'])     # the seed follows the name
            clip = 'procedural/' + spec['name']
            path = CLIPS / clip
            if not path.is_file():
                make_eval_clips.write_clip(spec, path.parent)
            events = [] if spec['negative'] else [{
                'first_object_frame': spec['first_frame'],
                'motion_start_frame': spec['motion_start_frame'],
                'last_frame': spec['frames'],
                'kind': spec['kind'],
                'class': PROCEDURAL_CLASS.get(spec['kind'], 'person'),
                'tier': 'required',
                'fps': spec['fps'],
                'source': 'procedural',
            }]
            rows.append({
                'clip': clip,
                'first_object_frame': spec['first_frame'],
                'motion_start_frame': spec['motion_start_frame'],
                'fps': spec['fps'],
                'negative': spec['negative'],
                'kind': spec['kind'],
                'corrupted_frames': [],
                'events': events,
                'gt': None,
                'split': split,
                'night': False,
                'source': 'procedural',
                'eval_first': 1,
                'eval_last': spec['frames'],
                'fps_assumed': False,
                'robustness': spec['fps'] > 15.0,
            })


# ------------------------------------------------------------------ main

STEPS = ('analyze', 'cdnet', 'sprites', 'compose', 'procedural', 'manifest')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--steps', default=','.join(STEPS))
    parser.add_argument('--videos', default='', help='comma-separated subset (category/video)')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    steps = [s.strip() for s in args.steps.split(',') if s.strip()]
    unknown = set(steps) - set(STEPS)
    if unknown:
        parser.error('unknown steps: {}'.format(sorted(unknown)))
    videos = [v for v in args.videos.split(',') if v] or all_videos()
    rows = []
    if 'analyze' in steps:
        step_analyze(all_videos())
    if 'cdnet' in steps:
        step_cdnet(videos, rows)
    if 'sprites' in steps:
        step_sprites(videos)
    if 'compose' in steps:
        step_compose(videos, rows)
    if 'procedural' in steps:
        step_procedural(rows)
    if rows:
        labels = CLIPS / 'labels.json'
        existing = read_json(labels) if labels.is_file() else []
        produced = {row['clip'] for row in rows}
        merged = [row for row in existing if row['clip'] not in produced] + rows
        write_json(labels, sorted(merged, key=lambda row: row['clip']))
    if 'manifest' in steps:
        from tools.opt.manifest import write_manifest
        write_manifest(CLIPS / 'labels.json', DATASETS / 'MANIFEST.json', fps_table())


if __name__ == '__main__':
    main()
