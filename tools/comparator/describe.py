"""What the frozen encoder says about every look, its plain copy and its changed copies, once and for all runs of round 1.

    .bench/s20/venv/Scripts/python -m tools.comparator.describe plain --part 0/3       # empty files first, then 1/3, 2/3, 3/3
    ... describe <variant> --copies 4 --with ago        # half precision, .bench/s20/described/<variant>/; a restart goes on

A variant is another way of preparing the pictures (``VARIANTS``).
"""
import argparse
import json
import time

import numpy as np

from tools.comparator import changes, dataset, videos
from tools.comparator import pictures as p

ROOT = videos.WORK / 'described'
BLOCK = 256
VARIANTS = {'plain': {}}


def files(variant, pool):
    return ROOT / variant / pool


def open_files(variant, pool, count, copies, ago, mode):
    folder = files(variant, pool)
    folder.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, shape, kind in (('fine', (count, copies, 2, 24, 12, 12), np.float16), ('coarse', (count, copies, 2, 48, 6, 6), np.float16),
                              ('cells', (count, copies, 3, 12, 12), np.uint8), ('fine_ago', (count, copies, 24, 12, 12), np.float16),
                              ('coarse_ago', (count, copies, 48, 6, 6), np.float16)):
        path = folder / (name + '.bin')
        if name.endswith('ago') and not (ago if mode != 'r' else path.exists()):
            continue
        if mode != 'r' and (not path.exists() or path.stat().st_size != np.prod(shape, dtype=np.int64) * np.dtype(kind).itemsize):
            np.memmap(path, kind, 'w+', shape=shape).flush()
        out[name] = np.memmap(path, kind, mode, shape=shape)
    return out


def cells(sample):
    """Share of mask, of object and of unknown per cell of 8x8 px, 0..255."""
    truth = sample['truth']
    layers = (sample['mask'] > 0, truth == p.MOVING, (truth == p.OUTSIDE) | (truth == p.UNKNOWN))
    return np.stack([np.round(each.reshape(12, 8, 12, 8).mean((1, 3)) * 255) for each in layers]).astype(np.uint8)


def prepared(sample, variant='plain'):
    """(now, empty, ago) for the network."""
    return p.normalised(sample['now'], sample['empty'], sample['ago'])


def copies_of(record, night, seed, copies, variant='plain'):
    """The plain sample and its changed copies; the same seed gives the same copies."""
    sample = {name: np.array(record[name]) for name in changes.NAMES}
    options = VARIANTS[variant].get('changes', {})
    return [sample] + [changes.changed(sample, np.random.default_rng((seed, copy)), night, **options) for copy in range(1, copies)]


def run(variant, pool, copies, ago, part):
    table, looks = dataset.load(pool)
    count = len(looks)
    out = open_files(variant, pool, count, copies, ago, 'r+')
    number, parts = (int(v) for v in part.split('/'))
    if not number:
        return
    import torch
    from tools.comparator.network import Encoder
    torch.set_num_threads(1)
    encoder = Encoder(pretrained=True).eval()
    done_path = files(variant, pool) / 'done_{}_looks_{}_{}{}.json'.format(count, number, parts, '_ago' if ago else '')
    done = set(json.loads(done_path.read_text())) if done_path.exists() else set()
    begin, blocks = time.perf_counter(), list(range(0, count, BLOCK))[number - 1::parts]
    for turn, first in enumerate(blocks):
        if first in done:
            continue
        rows = range(first, min(count, first + BLOCK))
        samples = [each for i in rows for each in copies_of(looks[i], bool(table['night'][i]), i, copies, variant)]
        ready = [prepared(each, variant) for each in samples]
        shape = (len(rows), copies)
        for place in range(3 if ago else 2):
            batch = torch.from_numpy(np.stack([each[place] for each in ready])[:, None])
            with torch.inference_mode():
                fine, coarse = encoder(batch)
            fine, coarse = fine.half().numpy().reshape(*shape, 24, 12, 12), coarse.half().numpy().reshape(*shape, 48, 6, 6)
            if place < 2:
                out['fine'][first:first + len(rows), :, place], out['coarse'][first:first + len(rows), :, place] = fine, coarse
            else:
                out['fine_ago'][first:first + len(rows)], out['coarse_ago'][first:first + len(rows)] = fine, coarse
        out['cells'][first:first + len(rows)] = np.stack([cells(each) for each in samples]).reshape(*shape, 3, 12, 12)
        done.add(first)
        if turn % 20 == 19 or first == blocks[-1]:
            for each in out.values():
                each.flush()
            done_path.write_text(json.dumps(sorted(done)))
            print(time.strftime('%H:%M'), pool, part, len(done), 'of', len(blocks), 'blocks, {:.0f} s'.format(time.perf_counter() - begin), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('variant', choices=sorted(VARIANTS))
    parser.add_argument('--copies', type=int, default=4, help='changed copies beside the plain one')
    parser.add_argument('--with', dest='more', default='', help='ago: also the picture 0.3 s ago')
    parser.add_argument('--part', default='1/1')
    parser.add_argument('--pools', default='learn,made')
    options = parser.parse_args()
    for each in options.pools.split(','):
        run(options.variant, each, options.copies + 1, options.more == 'ago', options.part)
