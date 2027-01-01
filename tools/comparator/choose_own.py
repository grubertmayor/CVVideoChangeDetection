"""From the user's recordings at most 400 looks, at most 3 of a track, the most different first -> sort/looks.npz.

    python -m tools.comparator.choose_own      # after collect --own; then the user sorts: python -m tools.comparator.sort_window

«Farthest first»: each next look is the least like all those before it, so sorting only the first 100 is already worth most.
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import json
import pickle
from collections import Counter

import cv2
import numpy as np

from tools.comparator import pictures as p
from tools.comparator import videos

LIMIT, PER_TRACK, POOL = 400, 3, 9000
SORT = videos.OUT / 'sort'
PLATES = ((0, 226, 320, 262), (190, 0, 320, 30))        # street, 320 x 262: the program's own plate grows with the losses
SAME_FRAMES, SAME_OVERLAP = 8, 0.5


def on_the_plate(row):
    """The look touches the place where the recording shows the program's own words: a window sill and sky, no road."""
    if not row['video'].startswith('own/street-'):
        return False
    x1, y1, x2, y2 = row['box']
    return any(x1 < right and x2 > left and y1 < bottom and y2 > top for left, top, right, bottom in PLATES)


def the_same(rows, pick):
    """Which looks show what «pick» shows: the same place at the same time, found by another model or level."""
    x1, y1, x2, y2 = rows[pick]['box']
    out = np.zeros(len(rows), bool)
    for i, row in enumerate(rows):
        if row['video'] == rows[pick]['video'] and abs(row['frame'] - rows[pick]['frame']) <= SAME_FRAMES:
            a1, b1, a2, b2 = row['box']
            both = max(0, min(x2, a2) - max(x1, a1)) * max(0, min(y2, b2) - max(y1, b1))
            out[i] = both >= SAME_OVERLAP * ((x2 - x1) * (y2 - y1) + (a2 - a1) * (b2 - b1) - both)
    return out


def signature(now, empty, mask):
    """What a look looks like, small: the picture, the change, the shape."""
    small = [cv2.resize(each, (12, 12), interpolation=cv2.INTER_AREA).astype(np.float32) / 255 for each in (now, empty, mask)]
    return np.concatenate([small[0].ravel() - small[0].mean(), 2 * (small[0] - small[1]).ravel(), 0.7 * small[2].ravel()])


def farthest_first(signatures, tracks, limit=LIMIT, per_track=PER_TRACK, same=None):
    """Order of the chosen ones; same(pick) -> the looks that need no answer of their own any more."""
    used, order = Counter(), []
    distance = np.linalg.norm(signatures - signatures.mean(axis=0), axis=1) + 1e6          # the first: least like the mean
    allowed = np.ones(len(signatures), bool)
    while len(order) < limit and allowed.any():
        pick = int(np.where(allowed, distance, -1).argmax())
        order.append(pick)
        allowed[pick] = False
        if same is not None:
            allowed &= ~same(pick)
        used[tracks[pick]] += 1
        if used[tracks[pick]] >= per_track:
            allowed &= np.array([track != tracks[pick] for track in tracks])
        distance = np.minimum(distance, np.linalg.norm(signatures - signatures[pick], axis=1))
    return order


def main():
    from tools.comparator.collect import RAW, RECORD
    if (SORT / 'answers.json').exists():
        raise SystemExit('answers.json is there: the user has begun, the looks are not chosen anew')
    rng = np.random.default_rng(19)
    rows, records, signatures, words = [], [], [], 0
    files = sorted(RAW.glob('own_*.meta.pkl'))
    for path in files:
        found = pickle.loads(path.read_bytes())['rows']
        stored = np.memmap(path.with_name(path.name.replace('.meta.pkl', '.bin')), RECORD, 'r') if found else ()
        real = [i for i, row in enumerate(found) if row['spread'] and not on_the_plate(row)]
        words += sum(row['spread'] for row in found) - len(real)
        for i in sorted(rng.permutation(real)[:POOL // max(1, len(files))].astype(int).tolist()):
            rows.append(dict(found[i]))
            records.append(np.array(stored[i]))
            signatures.append(signature(stored[i]['now'], stored[i]['empty'], stored[i]['mask']))
    order = farthest_first(np.array(signatures), [row['track'] for row in rows], same=lambda pick: the_same(rows, pick))
    chosen = [rows[i] for i in order]
    SORT.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(SORT / 'looks.npz', rows=np.array(json.dumps(chosen, default=int)),
                        **{name: np.stack([records[i][name] for i in order]) for name in (*p.GRAY, *p.COLOUR)})
    print(words, 'looks dropped: the words of the program itself')
    print(len(rows), 'looks ->', len(chosen), 'of', len({r['track'] for r in chosen}), 'tracks;',
          Counter((r['video'].split('-')[0], r['model'], r['level']) for r in chosen))


if __name__ == '__main__':
    main()
