"""Stage-1 datasets: clips with exact per-frame object masks.

Day   TUNE: composites on dynamicBackground/overpass (trees) and boats
      (water) + the procedural slice (15 FPS movers, negatives).
      VALIDATION: canoe and fountain02 (water) + the VALIDATION procedural copy.
Night TUNE: colour composites on nightVideos/fluidHighway and
      streetCornerAtNight, IR composites on overpass and boats, night
      negatives (IR + insects / headlights / precipitation) on boats,
      fluidHighway and overpass.
      VALIDATION: colour composite on winterStreet, IR composites on canoe and
      fountain02, night negatives on canoe, skating and PETS2006.
HOLDOUT (and fall) stays untouched.  No background is repeated: the real
duration of each background is used.

Composites use the Phase 0 seeds (SPLIT_SEEDS + video index * 10 + len(tag))
and the split's own sprites.  Real objects already in a background are
labelled from CDnet GT (scored when they are GT events); see object_masks.

  python -m tools.opt.stage1_data [--only tune/day,...]
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import logging
import time
from pathlib import Path

import numpy as np

from tools import make_eval_clips
from tools.opt import compose
from tools.opt.build_datasets import (
    DATASETS, PROCEDURAL_CLASS, PROCEDURAL_EXCLUDED, ResizedMasks, _gt_payload, _resized_frames,
    all_videos, finish_frames, fps_table, processing_size, read_json, schedule, slug, write_json,
)
from tools.opt.cdnet import Video
from tools.opt.encode import write_h264
from tools.opt.object_masks import DONTCARE, OTHER, MaskWriter, cdnet_labels
from tools.opt.splits import SPLIT_SEEDS
from tools.opt.sprites import load_bank

LOG = logging.getLogger('stage1_data')
ROOT = DATASETS / 'stage1'
LABELS = ROOT / 'labels.json'

# (split, preset) -> [(tag, CDnet video)]; tag: day | nightcolor | night (IR) | nightneg (IR + noise)
COMPOSITES = {
    ('tune', 'day'): [('day', 'dynamicBackground/overpass'), ('day', 'dynamicBackground/boats')],
    ('validation', 'day'): [('day', 'dynamicBackground/canoe'), ('day', 'dynamicBackground/fountain02')],
    ('tune', 'night'): [
        ('nightcolor', 'nightVideos/fluidHighway'), ('nightcolor', 'nightVideos/streetCornerAtNight'),
        ('night', 'dynamicBackground/overpass'), ('night', 'dynamicBackground/boats'),
        ('nightneg', 'dynamicBackground/boats'), ('nightneg', 'nightVideos/fluidHighway'),
        ('nightneg', 'dynamicBackground/overpass'),
    ],
    ('validation', 'night'): [
        ('nightcolor', 'nightVideos/winterStreet'),
        ('night', 'dynamicBackground/canoe'), ('night', 'dynamicBackground/fountain02'),
        ('nightneg', 'dynamicBackground/canoe'), ('nightneg', 'badWeather/skating'),
        ('nightneg', 'baseline/PETS2006'),
    ],
}
PROCEDURAL_PREFIX = {'tune': '', 'validation': 'val_'}
PRIMARY_FPS = 15.0


def _meta(event, source):
    kind = event.get('kind')
    return {'class': event.get('class') or kind, 'tier': event['tier'], 'kind': kind,
            'first_object_frame': event['first_object_frame'], 'source': source}


def build_composite(split, preset, tag, name):
    index = all_videos().index(name)
    clip = 'composite/{}_{}.mp4'.format(tag, slug(name))
    path = ROOT / clip
    masks_path = ROOT / (clip.rsplit('.', 1)[0] + '.masks.npz')
    info_path = ROOT / (clip.rsplit('.', 1)[0] + '.json')
    if not (path.is_file() and masks_path.is_file() and info_path.is_file()):
        started = time.time()
        video = Video(name)
        entry = fps_table()[name]
        fps, step = entry['fps'], entry['step']
        size = processing_size(video.shape)
        natives = video.stepped(step)
        seed = SPLIT_SEEDS[split] + index * 10 + len(tag)
        rng = np.random.default_rng(seed)
        payload, roi = _gt_payload(video, natives, size, fps, {'video': name, 'step': step, 'seed': seed})
        shape = (size[1], size[0])
        night = tag != 'day'
        ir = compose.ir_params(shape, rng) if tag in ('night', 'nightneg') else None
        ir_rng = np.random.default_rng(int(rng.integers(1 << 30)))
        noise_kind = compose.NightNoise.KINDS[index % 3] if tag == 'nightneg' else None
        noise = compose.NightNoise(noise_kind, shape, fps, rng) if noise_kind else None
        tracks = [] if tag == 'nightneg' else schedule(
            load_bank(split), size[0], size[1], fps, rng, payload['eval_first'], payload['eval_last'], night)
        writer = MaskWriter(shape)
        cdnet_events = {e['object_id']: _meta(e, 'cdnet') for e in payload['events']
                        if e['tier'] != 'other'}
        track_labels = [writer.label('s{}'.format(n), {'class': None, 'tier': None, 'kind': t.kind})
                        for n, t in enumerate(tracks, start=1)]
        gt = ResizedMasks(video, natives, size)

        def sink(frame_number, drawn):
            labels = cdnet_labels(gt[frame_number - 1], roi, payload['objects'].get(str(frame_number), []),
                                  cdnet_events, writer)
            writer.add(frame_number, writer.paint(labels, [(track_labels[n], d) for n, d in drawn]))

        boxes = [dict() for _ in tracks]
        frames = compose.render_iter(_resized_frames(video, natives, size), tracks, boxes, drawn_sink=sink)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_h264(finish_frames(frames, ir, ir_rng, noise), path, fps)
        events = []
        for number, (track, track_boxes) in enumerate(zip(tracks, boxes), start=1):
            event = compose.event_label(track, track_boxes)
            object_id = 's{}'.format(number)
            if event is None:
                writer.discard(object_id)
                continue
            writer.instances[track_labels[number - 1]].update(_meta(event, 'synthetic'))
            events.append(dict(event, object_id=object_id))
        labelled = {meta['id'] for meta in writer.instances.values()}
        for object_id in sorted(set(cdnet_events) - labelled):
            LOG.warning('%s: CDnet event %s matched no GT component box; not scored', clip, object_id)
        writer.save(masks_path, frames=len(natives), fps=fps)
        info = {'clip': clip, 'masks': masks_path.relative_to(ROOT).as_posix(), 'split': split,
                'preset': preset, 'source': 'stage1_' + tag, 'video': name, 'step': step, 'seed': seed,
                'fps': float(fps), 'frames': len(natives), 'eval_first': payload['eval_first'],
                'eval_last': payload['eval_last'], 'night_noise': noise_kind,
                'events': sorted(events, key=lambda e: e['first_object_frame']),
                'cdnet_events': [dict(e) for e in payload['events'] if e['object_id'] in cdnet_events]}
        write_json(info_path, info)
        LOG.info('%s: %d synthetic + %d CDnet events (%.0f s)', clip, len(events), len(cdnet_events),
                 time.time() - started)
    return read_json(info_path)


def procedural_specs(split):
    prefix = PROCEDURAL_PREFIX[split]
    for spec in make_eval_clips.build_specs():
        if any(word in spec['kind'] or word in spec['name'] for word in PROCEDURAL_EXCLUDED):
            continue
        if spec.get('corruptions') or spec['fps'] > PRIMARY_FPS:
            continue
        yield dict(spec, name=prefix + spec['name'])          # the seed follows the name


def build_procedural(split, spec, root=ROOT):
    root = Path(root)
    clip = 'procedural/' + spec['name']
    path = root / clip
    masks_path = root / (clip.rsplit('.', 1)[0] + '.masks.npz')
    info_path = root / (clip.rsplit('.', 1)[0] + '.json')
    if not (path.is_file() and masks_path.is_file() and info_path.is_file()):
        path.parent.mkdir(parents=True, exist_ok=True)
        make_eval_clips.write_clip(spec, path.parent)
        pairs = []
        for _ in make_eval_clips.iter_spec_frames(spec, masks=pairs):
            pass
        width, height = spec['size']
        writer = MaskWriter((height, width))
        meta = {'class': PROCEDURAL_CLASS.get(spec['kind'], 'person'), 'tier': 'required',
                'kind': spec['kind'], 'first_object_frame': spec['first_frame'], 'source': 'procedural'}
        label = None if spec['negative'] else writer.label('p1', meta)
        for number, (objects, dontcare) in enumerate(pairs, start=1):
            labels = np.zeros((height, width), np.uint8)
            labels[dontcare] = DONTCARE
            if label is not None:
                labels[objects] = label
            writer.add(number, labels)
        writer.save(masks_path, frames=spec['frames'], fps=spec['fps'])
        info = {'clip': clip, 'masks': masks_path.relative_to(root).as_posix(), 'split': split,
                'preset': 'day', 'source': 'procedural', 'fps': float(spec['fps']), 'frames': spec['frames'],
                'eval_first': 1, 'eval_last': spec['frames'], 'kind': spec['kind'],
                'events': [] if spec['negative'] else [dict(meta, object_id='p1')]}
        write_json(info_path, info)
    return read_json(info_path)


def build(only=None):
    rows = []
    for (split, preset), jobs in COMPOSITES.items():
        if only and '{}/{}'.format(split, preset) not in only:
            continue
        for tag, name in jobs:
            rows.append(build_composite(split, preset, tag, name))
        if preset == 'day':
            rows.extend(build_procedural(split, spec) for spec in procedural_specs(split))
    if not only:
        write_json(LABELS, rows)
    return rows


def minutes(rows):
    """Evaluated minutes per split/preset (frames from eval_first)."""
    out = {}
    for row in rows:
        key = '{}/{}'.format(row['split'], row['preset'])
        out[key] = out.get(key, 0.0) + (row['eval_last'] - row['eval_first'] + 1) / row['fps'] / 60.0
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--only', default='', help='comma-separated split/preset keys (no labels.json written)')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    rows = build(set(filter(None, args.only.split(','))))
    for key, value in sorted(minutes(rows).items()):
        print('{:<18} {:6.1f} min'.format(key, value))


if __name__ == '__main__':
    main()
