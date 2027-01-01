"""The prepared pictures themselves, plain and changed copies, for networks that learn from the first layer on.

    python -m tools.comparator.pixels wide20 --part 0/3       # empty files first, then 1/3, 2/3, 3/3; a restart goes on

.bench/s20/described/<variant>/<pool>/pixels.bin: now, empty and the candidate's own mask of every copy. The copies are those of
``describe.py`` (same seeds), so its shares per cell belong to them. Brightness is kept in steps of 1/``STEPS`` up to
``REACH`` standard deviations.
"""
import argparse
import json
import time

import numpy as np

from tools.comparator import describe

REACH, STEPS = 6.0, 21.0


def packed(picture):
    return np.round(np.clip(picture, -REACH, REACH) * STEPS + 128).astype(np.uint8)


def unpacked(stored):
    return (stored.astype(np.float32) - 128) / STEPS


def three(sample):
    now, empty, _ago = describe.prepared(sample)
    mask = sample['mask'] > 0
    return np.stack([packed(now), packed(empty), np.where(mask & (sample['box'] > 0) if 'box' in sample else mask, 255, 0).astype(np.uint8)])


def opened(variant, pool, count, copies, mode):
    path, shape = describe.files(variant, pool) / 'pixels.bin', (count, copies, 3, 96, 96)
    if mode != 'r' and (not path.exists() or path.stat().st_size != np.prod(shape, dtype=np.int64)):
        path.parent.mkdir(parents=True, exist_ok=True)
        np.memmap(path, np.uint8, 'w+', shape=shape).flush()
        describe.forget(path.parent, 'pixels_*.json')
    return np.memmap(path, np.uint8, mode, shape=shape)


def run(variant, pool, copies, part):
    how = describe.VARIANTS[variant]
    table, looks = describe.stored(variant, pool)
    out = opened(variant, pool, len(looks), copies, 'r+')
    number, parts = (int(v) for v in part.split('/'))
    if not number:
        return
    done_path = describe.files(variant, pool) / 'pixels_{}_{}_{}.json'.format(len(looks), number, parts)
    done = set(json.loads(done_path.read_text())) if done_path.exists() else set()
    for first in list(range(0, len(looks), describe.BLOCK))[number - 1::parts]:
        if first in done:
            continue
        rows = range(first, min(len(looks), first + describe.BLOCK))
        out[first:first + len(rows)] = [[three(each) for each in describe.copies_of(
            looks[i], describe.layers_of(table, i, looks[i]) if 'wider' in how else None, bool(table['night'][i]), i, copies, how)] for i in rows]
        out.flush()
        done.add(first)
        done_path.write_text(json.dumps(sorted(done)))
    print(time.strftime('%H:%M'), variant, pool, part, 'done', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('variant', choices=sorted(describe.VARIANTS))
    parser.add_argument('--copies', type=int, default=4)
    parser.add_argument('--part', default='1/1')
    parser.add_argument('--pools', default='learn,made_wide')
    options = parser.parse_args()
    for each in options.pools.split(','):
        run(options.variant, each, options.copies + 1, options.part)
