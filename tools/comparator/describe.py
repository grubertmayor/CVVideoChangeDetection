"""What the frozen encoder says about every look, its plain copy and its changed copies, once and for all runs of round 1.

    .bench/s20/venv/Scripts/python -m tools.comparator.describe plain --part 0/3       # empty files first, then 1/3, 2/3, 3/3
    ... describe <variant> --copies 4 --with ago        # half precision, .bench/s20/described/<variant>/; a restart goes on

A variant is another way of preparing the pictures (``VARIANTS``). ``wider``: how many times the longer side of the box a look
shows, out of the wide looks; what lies beyond the picture then counts for nothing.
"""
import argparse
import json
import time

import numpy as np

from tools.comparator import changes, dataset, videos
from tools.comparator import pictures as p

ROOT = videos.WORK / 'described'
BLOCK = 256
VARIANTS = {'plain': {}, 'wide15': {'wider': 1.5}, 'wide20': {'wider': 2.0}, 'wide25': {'wider': 2.5}, 'wide30': {'wider': 3.0},
            'plain8': {}, 'wide208': {'wider': 2.0}}            # the same with 8 changed copies: --copies 8


def files(variant, pool):
    return ROOT / variant / pool


def forget(folder, marks):
    """Files made anew are empty: nothing of them is done."""
    for path in folder.glob(marks):
        path.unlink()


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
            forget(folder, 'done_*_ago.json' if name.endswith('ago') else 'done_*.json')
        out[name] = np.memmap(path, kind, mode, shape=shape)
    return out


def cells(sample):
    """Share of mask, of object and of unknown per cell of 8x8 px, 0..255. The mask is the candidate's own: inside its box."""
    truth, mask = sample['truth'], sample['mask'] > 0
    layers = (mask & (sample['box'] > 0) if 'box' in sample else mask, truth == p.MOVING, (truth == p.OUTSIDE) | (truth == p.UNKNOWN))
    return np.stack([np.round(each.reshape(12, 8, 12, 8).mean((1, 3)) * 255) for each in layers]).astype(np.uint8)


def prepared(sample):
    """(now, empty, ago) for the network."""
    return p.normalised(sample['now'], sample['empty'], sample['ago'], on=sample.get('on'))


def layers_of(table, row, record):
    """(where a wide look lies on the picture, where its box is); a made look has no box but its mask."""
    place, shape = (tuple(int(v) for v in table[name][row]) for name in ('square', 'picture'))
    if 'box' in table:
        return p.inside(place, shape), p.own_box(place, tuple(int(v) for v in table['box'][row]), shape)
    ys, xs = np.nonzero(record['mask'])
    box = np.zeros_like(record['mask'])
    box[ys.min():ys.max() + 1, xs.min():xs.max() + 1] = 255
    return p.inside(place, shape), box


def copies_of(record, layers, night, seed, copies, variant):
    """The plain sample and its changed copies; the same seed gives the same copies. ``layers``: of a wide look."""
    if 'wider' in variant:
        sample = {name: np.array(p.middle(record[name], variant['wider'], name in ('mask', 'truth'))) for name in changes.NAMES}
        for name, layer in zip(('on', 'box'), layers):
            sample[name] = np.array(p.middle(layer, variant['wider'], True))
    else:
        sample = {name: np.array(record[name]) for name in changes.NAMES}
    return [sample] + [changes.changed(sample, np.random.default_rng((seed, copy)), night) for copy in range(1, copies)]


def network_input(record, layers, variant):
    """The plain copy of a stored look as the network gets it."""
    sample = copies_of(record, layers, False, 0, 1, variant)[0]
    return p.looked(sample['now'], sample['empty'], sample['mask'], sample.get('on'), sample.get('box'))


def stored(variant, pool):
    """(table, pictures) that a variant is made from."""
    return dataset.load_wide(pool) if 'wider' in VARIANTS[variant] else dataset.load(pool)


def inputs(variant, table, looks, rows):
    """Plain samples of stored looks as the network gets them."""
    how = VARIANTS[variant]
    return np.stack([network_input(looks[i], layers_of(table, i, looks[i]) if 'wider' in how else None, how) for i in rows])


def only_cells(variant, pool, copies, part):
    """The shares per cell once more, without asking the encoder."""
    table, looks = dataset.load_wide(pool)
    out = open_files(variant, pool, len(looks), copies, False, 'r+')['cells']
    number, parts = (int(v) for v in part.split('/'))
    for first in list(range(0, len(looks), BLOCK))[number - 1::parts]:
        rows = range(first, min(len(looks), first + BLOCK))
        out[first:first + len(rows)] = [[cells(each) for each in copies_of(looks[i], layers_of(table, i, looks[i]), bool(table['night'][i]),
                                                                           i, copies, VARIANTS[variant])] for i in rows]
    out.flush()
    print(time.strftime('%H:%M'), pool, part, 'cells done', flush=True)


def run(variant, pool, copies, ago, part):
    how = VARIANTS[variant]
    table, looks = stored(variant, pool)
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
        samples = [each for i in rows for each in copies_of(looks[i], layers_of(table, i, looks[i]) if 'wider' in how else None,
                                                            bool(table['night'][i]), i, copies, how)]
        ready = [prepared(each) for each in samples]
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
    parser.add_argument('--pools', default='', help='learn,made; learn,made_wide for the wide variants')
    parser.add_argument('--cells', action='store_true', help='only the shares per cell, for finished descriptions')
    options = parser.parse_args()
    usual = 'learn,made_wide' if 'wider' in VARIANTS[options.variant] else 'learn,made'
    for each in (options.pools or usual).split(','):
        if options.cells:
            only_cells(options.variant, each, options.copies + 1, options.part)
        else:
            run(options.variant, each, options.copies + 1, options.more == 'ago', options.part)
