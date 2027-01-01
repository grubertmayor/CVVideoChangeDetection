"""The raw runs of collect.py -> one table and one file of pictures, for learning and, apart from it, for the exam.

    python -m tools.comparator.dataset learn       # datasets/comparator/learn/{table.npz, looks.bin, colour.bin}
    python -m tools.comparator.dataset learn wide  # after ``collect --wide``: .../learn/wide.bin, the same looks in the same order
    python -m tools.comparator.dataset exam        # only in step 8: datasets/comparator/exam/...

Learning code opens the folder ``learn`` alone, so an exam video cannot slip into a batch.
"""
import json
import pickle
import sys

import numpy as np

from tools.comparator import pictures as p
from tools.comparator import videos

GRAY = np.dtype([(name, np.uint8, (p.SIZE, p.SIZE)) for name in (*p.GRAY, 'truth')])
COLOUR = np.dtype([(name, np.uint8, (p.SIZE, p.SIZE, 3)) for name in p.COLOUR])
RAW_RECORD = np.dtype(GRAY.descr + COLOUR.descr)
WIDE = np.dtype([(name, np.uint8, (p.WIDE_SIZE, p.WIDE_SIZE)) for name in (*p.GRAY, 'truth')])
COLUMNS = ('video', 'model', 'level', 'night', 'track', 'frame', 'sight', 'early', 'spread', 'answer', 'object_share',
           'mask_on_object', 'unknown_share', 'unknown_far_share', 'shadow_share', 'whole', 'whole_share', 'share', 'mask_px',
           'difference', 'correlation', 'correlation_box', 'hits', 'born', 'last', 'alerted', 'alert_after', 'object')
KEPT_OBJECT, KEPT_WHOLE = 0.05, 0.5              # a doubtful look holds an object: its share of the box, how much of it is inside
EARLY_SIGHTS = (0, 2, 4)                         # the looks that decide in the program: the 1st, 3rd and 5th sight


def folder(part):
    return videos.OUT / part


def write(part, chosen):
    raw = videos.OUT / 'raw'
    out = folder(part)
    out.mkdir(parents=True, exist_ok=True)
    rows, missing = [], []
    with open(out / 'looks.part', 'wb') as looks, open(out / 'colour.part', 'wb') as colour:
        for video in chosen:
            for model in videos.MODELS:
                for level in videos.LEVELS:
                    name = '{}__{}__{}'.format(videos.slug(video), model, level)
                    meta = raw / (name + '.meta.pkl')
                    if not meta.exists():
                        missing.append(name)
                        continue
                    mine = pickle.loads(meta.read_bytes())['rows']
                    if not mine:
                        continue
                    stored = np.memmap(raw / (name + '.bin'), RAW_RECORD, 'r')
                    if len(stored) != len(mine):
                        raise ValueError('{}: {} pictures, {} rows'.format(name, len(stored), len(mine)))
                    for begin in range(0, len(mine), 512):
                        block = np.array(stored[begin:begin + 512])
                        for names, sink, kind in ((GRAY.names, looks, GRAY), (COLOUR.names, colour, COLOUR)):
                            part_of = np.zeros(len(block), kind)
                            for each in names:
                                part_of[each] = block[each]
                            part_of.tofile(sink)
                    rows += mine
    table = {}
    for name in COLUMNS:
        values = [row.get(name) for row in rows]
        if name == 'alert_after':
            values = [np.nan if v is None else v for v in values]
        table[name] = np.array(values, dtype=str) if isinstance(values[0], str) else np.array(values)
    table['box'] = np.array([row['box'] for row in rows], np.int32)
    table['square'] = np.array([row['square'] for row in rows], np.int32)
    part_file = out / 'table.part'
    with open(part_file, 'wb') as handle:
        np.savez_compressed(handle, **table)
    part_file.replace(out / 'table.npz')
    (out / 'looks.part').replace(out / 'looks.bin')
    (out / 'colour.part').replace(out / 'colour.bin')
    return table, missing


def load(part):
    """(table, pictures as a memory map)."""
    with np.load(folder(part) / 'table.npz', allow_pickle=False) as data:
        table = {name: data[name] for name in data.files}
    return table, np.memmap(folder(part) / 'looks.bin', GRAY, 'r')


def write_wide(part):
    """The looks with their surroundings in the order of the table, and how large the pictures were they come from."""
    raw, (table, _looks) = videos.OUT / 'raw', load(part)
    sizes, count = [], 0
    with open(folder(part) / 'wide.part', 'wb') as out:
        for video in dict.fromkeys(table['video'].tolist()):
            for model in videos.MODELS:
                for level in videos.LEVELS:
                    name, rows = '{}__{}__{}'.format(videos.slug(video), model, level), 0
                    mine = (table['video'] == video) & (table['model'] == model) & (table['level'] == level)
                    if not mine.any():
                        continue
                    stored = np.memmap(raw / (name + '.wide.bin'), WIDE, 'r')
                    if len(stored) != mine.sum() or np.flatnonzero(mine)[0] != count:
                        raise ValueError('{}: {} wide looks, {} rows'.format(name, len(stored), int(mine.sum())))
                    for begin in range(0, len(stored), 256):
                        np.array(stored[begin:begin + 256]).tofile(out)
                    rows = len(stored)
                    sizes += [pickle.loads((raw / (name + '.meta.pkl')).read_bytes())['shape']] * rows
                    count += rows
    np.save(folder(part) / 'picture.npy', np.array(sizes, np.int32))
    (folder(part) / 'wide.part').replace(folder(part) / 'wide.bin')
    return count


def load_wide(part):
    """(table with ``picture``: height and width of the frame, wide pictures as a memory map)."""
    with np.load(folder(part) / 'table.npz', allow_pickle=False) as data:
        table = {name: data[name] for name in data.files}
    if 'picture' not in table:
        table['picture'] = np.load(folder(part) / 'picture.npy')
    return table, np.memmap(folder(part) / 'wide.bin', WIDE, 'r')


def holds_object(table):
    """Looks that must not be voted down: an object, or a doubtful box with a (nearly) whole object in it."""
    return (table['answer'] == p.OBJECT) | ((table['answer'] == p.DOUBT) & (table['object_share'] >= KEPT_OBJECT)
                                             & (table['whole'] >= KEPT_WHOLE))


def tracks(table):
    """One entry per track: {'name', 'video', 'night', 'model', 'level', 'height', 'early', 'looks', 'keep', 'keep_all', 'noise'}.

    ``early``: places of the looks 1, 3, 5; ``keep``: at least one of them holds an object and none is plain noise;
    ``keep_all``: the same over the whole life; ``noise``: every look of the whole life is noise. The rest is mixed: counted,
    judged by nobody."""
    order = np.lexsort((table['sight'], table['track']))
    names = table['track'][order]
    begins = np.flatnonzero(np.r_[True, names[1:] != names[:-1]])
    held, answer, out = holds_object(table), table['answer'], []
    for begin, end in zip(begins, np.r_[begins[1:], len(order)]):
        looks = order[begin:end]
        early = looks[np.isin(table['sight'][looks], EARLY_SIGHTS)]
        first = looks[0]
        boxes = table['box'][early]
        out.append({'name': str(names[begin]), 'video': str(table['video'][first]), 'night': bool(table['night'][first]),
                    'model': str(table['model'][first]), 'level': str(table['level'][first]),
                    'height': float(np.median(boxes[:, 3] - boxes[:, 1])), 'hits': int(table['hits'][first]),
                    'share': float(table['share'][early].max()), 'alerted': bool(table['alerted'][first]),
                    'early': early, 'looks': looks,
                    'keep': bool(held[early].any() and not (answer[early] == p.NOISE).any()),
                    'keep_all': bool(held[looks].any() and not (answer[looks] == p.NOISE).any()),
                    'noise': bool((answer[looks] == p.NOISE).all())})
    return out


def summary(table):
    """Table of the report: day / night, object / noise / doubtful: looks, tracks, videos."""
    found = tracks(table)
    lines = ['| part | looks object / noise / doubtful | tracks to keep / noise / mixed | videos |', '|---|---|---|---|']
    for night in (False, True):
        mine = table['night'] == night
        each = [t for t in found if t['night'] == night]
        lines.append('| {} | {} / {} / {} | {} / {} / {} | {} |'.format(
            'night' if night else 'day', *(int((mine & (table['answer'] == a)).sum()) for a in (1, 0, -1)),
            sum(t['keep'] for t in each), sum(t['noise'] for t in each), sum(not t['keep'] and not t['noise'] for t in each),
            len(set(table['video'][mine]))))
    for video in dict.fromkeys(table['video'].tolist()):
        each = [t for t in found if t['video'] == video]
        lines.append('| {} | {} looks | {} / {} / {} | |'.format(
            video, int((table['video'] == video).sum()), sum(t['keep'] for t in each), sum(t['noise'] for t in each),
            sum(not t['keep'] and not t['noise'] for t in each)))
    return '\n'.join(lines)


def main(part, wide=False):
    if wide:
        print(write_wide(part), 'wide looks')
        return
    chosen = {'learn': videos.learning_videos, 'exam': videos.exam_videos}[part]()
    table, missing = write(part, chosen)
    print(len(table['answer']), 'looks; not collected:', missing or 'none')
    print(summary(table))
    (folder(part) / 'videos.json').write_text(json.dumps(chosen), encoding='utf-8')


if __name__ == '__main__':
    main(sys.argv[1], 'wide' in sys.argv[2:])
