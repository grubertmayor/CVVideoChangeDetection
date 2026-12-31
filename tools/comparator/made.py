"""A pool of made samples on real empty crops of the learning videos.

    python -m tools.comparator.made few 16000     # after ``dataset learn``: datasets/comparator/made/ from the 96 px looks
    python -m tools.comparator.made more 24000    # after ``dataset wide``: .../made_wide/ from the wide ones, all kinds

Half objects (people and cars of the sprite bank, free shapes filled with a piece of another video, long plain shapes, pieces of
large things), half noise with the same shapes and edges (shadow, light, the background shifted, ripples, soft light). A sample
names every video it is made of, so a fold never learns from a piece of its own test videos.
"""
import sys

import numpy as np

from tools.comparator import changes, dataset, videos
from tools.comparator.draw import Drawer

FEW = ((('sprite', .35), ('shape', .40), ('plain', .25)), (('shadow', .35), ('light', .30), ('shift', .35)))
MORE = ((('sprite', .25), ('shape', .30), ('plain', .20), ('part', .25)),
        (('shadow', .22), ('light', .18), ('shift', .20), ('ripple', .25), ('glow', .15)))
LEAST_MASK = 40                                  # px of the 96 x 96 look
SPRITE_SHAPE = .5                                # of the noise has the outline of a person or a car


def sprites():
    """[(video, pictures)] of the bank, only from learning videos."""
    from tools.opt.sprites import load_bank
    allowed = set(videos.learning_videos())
    bank = [(s.meta['video'], s) for split in ('tune', 'validation') for s in load_bank(split)]
    return [(video, s) for video, s in bank if video in allowed]


def build(count, table, looks, bank, rng, offered=MORE):
    """(table, pictures). ``offered``: kinds of objects and of noise with their shares."""
    objects, noise = offered
    everywhere = Drawer(table, videos.learning_videos(), (1, 0, -1))
    grounds, pieces = everywhere.take(count, rng), everywhere.take(count * 2, rng)
    by_video = {}
    for number, (video, _sprite) in enumerate(bank):
        by_video.setdefault(video, []).append(number)
    names, rows = sorted(by_video), []
    pictures = np.zeros(count, looks.dtype)
    for number in range(count):
        kinds = objects if number % 2 else noise
        kind = str(rng.choice([k for k, _ in kinds], p=np.array([s for _, s in kinds]) / sum(s for _, s in kinds)))
        ground, source, sprite, foreign = int(grounds[number]), '', None, None
        if kind == 'sprite' or (number % 2 == 0 and rng.random() < SPRITE_SHAPE):
            source = names[int(rng.integers(len(names)))]
            frames = bank[int(rng.choice(by_video[source]))][1].frames
            sprite = frames[int(rng.integers(len(frames)))]
        elif kind in ('shape', 'part'):
            piece = next((int(i) for i in pieces[number::count] if table['video'][i] != table['video'][ground]), None)
            if piece is None:
                kind = 'plain'
            else:
                source, foreign = str(table['video'][piece]), np.array(looks[piece]['now'])
        for _ in range(20):                      # at the edge of the picture little of the shape may be left: draw it again
            made = changes.made(kind, np.array(looks[ground]['empty']), int(table['square'][ground][2]), rng, sprite, foreign,
                                night=bool(table['night'][ground]))
            if (made['mask'] > 0).sum() >= LEAST_MASK:
                break
        for name, picture in made.items():
            pictures[name][number] = picture
        rows.append((str(table['video'][ground]), source, kind, number % 2, bool(table['night'][ground]), ground))
    out = {name: np.array([row[i] for row in rows]) for i, name in enumerate(('video', 'source', 'kind', 'answer', 'night', 'ground'))}
    for name in ('square', 'picture'):
        if name in table:
            out[name] = table[name][out['ground']]
    return out, pictures


def main(which, count):
    table, looks = dataset.load('learn') if which == 'few' else dataset.load_wide('learn')
    found, pictures = build(count, table, looks, sprites(), np.random.default_rng(2020), FEW if which == 'few' else MORE)
    folder = dataset.folder('made' if which == 'few' else 'made_wide')
    folder.mkdir(parents=True, exist_ok=True)
    pictures.tofile(folder / ('looks.bin' if which == 'few' else 'wide.bin'))
    np.savez_compressed(folder / 'table.npz', **found)
    kinds, counts = np.unique(found['kind'], return_counts=True)
    print(count, 'made samples:', dict(zip(kinds.tolist(), counts.tolist())))


if __name__ == '__main__':
    main(sys.argv[1], int(sys.argv[2]))
