"""The most confident mistakes of a run as one picture: now | empty | mask | votes | truth.

    .bench/s20/venv/Scripts/python -m tools.comparator.sheets <run> [--count 30] [--per-video 4]    # screenshots/s20/<run>_*.png

Every look is judged by the network of the fold that did not learn from its video.
"""
import argparse

import cv2
import numpy as np
import torch

from tools.comparator import dataset, measure, train, videos

CELL = 96


def networks(run, count=5):
    """{video: network that did not see it}"""
    out = {}
    for number in range(count):
        path = train.RUNS / run / 'fold{}.pt'.format(number)
        if not path.exists():
            continue
        kept = torch.load(path, weights_only=False)
        network = train.built(dict(train.DEFAULTS, **kept['config']))
        network.load_state_dict(kept['state'])
        network.eval()
        out.update({video: network for video in videos.learning_videos() if video not in kept['learned']})
    return out, kept['config']


def votes(network, store, row):
    with torch.inference_mode():
        return network(store.take(np.array([row]), np.zeros(1, int)))[1][0, 0].numpy()


def coloured(map_):
    """Votes -8..8: blue no, black in between, red yes."""
    big = cv2.resize(np.clip(map_ / 6, -1, 1), (CELL, CELL), interpolation=cv2.INTER_NEAREST)
    return np.stack([np.clip(-big, 0, 1) * 255, np.zeros_like(big), np.clip(big, 0, 1) * 255], 2).astype(np.uint8)


def tile(record, map_, title, colour=(255, 255, 255)):
    three = lambda picture: cv2.cvtColor(picture, cv2.COLOR_GRAY2BGR)  # noqa: E731
    parts = [three(np.array(record[name])) for name in ('now', 'empty', 'mask')] + [coloured(map_), three(np.array(record['truth']))]
    line = np.zeros((14, 5 * CELL, 3), np.uint8)
    cv2.putText(line, title, (2, 11), cv2.FONT_HERSHEY_SIMPLEX, .36, colour, 1, cv2.LINE_AA)
    return np.vstack([line, np.hstack(parts)])


def grid(tiles, across=3):
    blank = np.zeros_like(tiles[0])
    tiles = tiles + [blank] * (-len(tiles) % across)
    gap = np.full((tiles[0].shape[0], 6, 3), 90, np.uint8)
    lines = []
    for begin in range(0, len(tiles), across):
        line = tiles[begin:begin + across]
        lines.append(np.hstack([part for each in line for part in (each, gap)]))
    return np.vstack(lines)


def pick(order, tracks, count, per_video):
    """The first ``count`` of the order, one per object and moment, at most ``per_video`` of a video."""
    taken, seen, used = [], set(), {}
    for number in order:
        track = tracks[number]
        key = (track['video'], track['key'])
        if key in seen or used.get(track['video'], 0) >= per_video:
            continue
        seen.add(key)
        used[track['video']] = used.get(track['video'], 0) + 1
        taken.append(number)
        if len(taken) == count:
            break
    return taken


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run')
    parser.add_argument('--count', type=int, default=30)
    parser.add_argument('--per-video', type=int, default=4)
    args = parser.parse_args()
    table, looks = dataset.load('learn')
    with np.load(train.RUNS / args.run / 'scores.npz') as data:
        scores = data['scores']
    found = [t for t in dataset.tracks(table) if not np.isnan(scores[t['looks'][0]])]
    for t in found:                              # the same place at the same time is one mistake, whatever model saw it
        x1, y1, x2, y2 = table['box'][t['early'][0]]
        t['key'] = (int(table['frame'][t['early'][0]]) // 60, int(x1 + x2) // 80, int(y1 + y2) // 80)
    judged = measure.Tracks(table, scores, found)
    limits = judged.limits()
    by_video, config = networks(args.run)
    store = train.Store(config, 'learn')
    out = videos.ROOT / 'screenshots' / 's20'
    out.mkdir(parents=True, exist_ok=True)
    for name, mask, order in (('noise_taken_for_object', judged.noise, np.argsort(-judged.early)),
                              ('object_taken_for_noise', judged.keep, np.argsort(judged.early))):
        chosen, tiles = pick([i for i in order if mask[i]], found, args.count, args.per_video), []
        for number in chosen:
            t = found[number]
            row = t['early'][np.argsort(scores[t['early']])[len(t['early']) // 2]]
            title = '{} {} {:.1f} (limit {:.1f}) h {:.0f} {} {}'.format(
                t['video'].split('/')[1], t['name'].split('/')[-1][-14:], judged.early[number], limits[t['night']], t['height'],
                t['model'], t['level'])
            tiles.append(tile(looks[row], votes(by_video[t['video']], store, row), title))
        path = out / '{}_{}.png'.format(args.run, name)
        cv2.imwrite(str(path), grid(tiles))
        print(path.name, len(tiles))


if __name__ == '__main__':
    main()
