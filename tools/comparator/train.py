"""Learning on five folds; every number comes from videos the network did not see, beside it the number on those it learned from.

    .bench/s20/venv/Scripts/python -m tools.comparator.train e --set grid=12 sharp=2          # one run = 5 folds; goes on after a stop
    ... train e_s1 --seed 1 | train e_p1 --split 1 | train x --folds 0,1 | train e --final | train e --show      # .bench/s20/runs/<name>/

Reads the descriptions of ``describe.py``: the encoder's ``low`` layers are always frozen, ``high`` learns with ``--set tune=true``.
"""
import argparse
import json
import math
import time

import numpy as np
import torch

from tools.comparator import changes, dataset, describe, measure, pixels, videos
from tools.comparator.draw import Drawer
from tools.comparator.network import Encoder, Heads, Stacked, losses

RUNS = videos.WORK / 'runs'
DEFAULTS = {'kind': 'two',                                    # two: one description per picture; stack: one network for both
            'variant': 'plain', 'copies': 4,
            'grid': 12, 'ago': False, 'width': 64, 'drop': .2, 'sharp': 2., 'mask_channel': True, 'mask_weight': True, 'layers': 1,
            'count': 1,                                       # heads, each learning for itself; their mean counts
            'map_weight': 1., 'positive': 4., 'focal': 0., 'objects': 1.,
            'long': 0.,                                       # share of the noise drawn from tracks that live long enough to alert
            'average': 0.,                                    # share of the old weights in a running average, 0: none
            'pool': 'made',                                   # the made samples: made (6 kinds) or made_wide (9 kinds)
            'batch': 128, 'epochs': 20, 'draws': 12000, 'rate': 1e-3, 'decay': 1e-2,
            'made': .25, 'doubt': .15, 'left': .10,           # shares of the batch; ``left`` («somebody left») of its real noise
            'tune': False, 'tune_rate': 1e-4,                 # the encoder's ``high`` learns too
            'night_chance': 1.,                               # how much more often a night video is drawn
            'curve': 5,                                       # the unseen videos are also scored after every so many epochs
            'half': 0}                                        # 1, 2: learn only from the first / second half of the videos
LASTING = 8                                                   # frames: half of the noise is seen once or twice and never alerts
HEAD_KEYS = ('count', 'grid', 'ago', 'width', 'drop', 'sharp', 'mask_channel', 'mask_weight', 'layers')


class Store:
    """Descriptions of one pool, read from the disk."""

    def __init__(self, config, pool):
        with np.load(dataset.folder(pool) / 'table.npz', allow_pickle=False) as data:
            self.table = {name: data[name] for name in data.files}
        self.count = len(self.table['answer'])
        self.ago, self.stack = config['ago'], config.get('kind') == 'stack'
        if self.stack:
            self.pixels = pixels.opened(config['variant'], pool, self.count, config['copies'] + 1, 'r')
        self.files = describe.open_files(config['variant'], pool, self.count, config['copies'] + 1, self.ago, 'r')

    def take(self, rows, copies):
        get = lambda name, *more: torch.from_numpy(self.files[name][(rows, copies, *more)].astype(np.float32))  # noqa: E731
        if self.stack:
            stored = self.pixels[rows, copies]
            out = {'now': torch.from_numpy(pixels.unpacked(stored[:, :1])), 'empty': torch.from_numpy(pixels.unpacked(stored[:, 1:2])),
                   'white': torch.from_numpy(stored[:, 2:3].astype(np.float32) / 255)}
        else:
            fine, coarse = get('fine'), get('coarse')
            out = {'now': [fine[:, 0], coarse[:, 0]], 'empty': [fine[:, 1], coarse[:, 1]]}
        if self.ago:
            out['ago'] = [get('fine_ago'), get('coarse_ago')]
        cells = get('cells') / 255
        out.update(mask=cells[:, :1], object=cells[:, 1:2], unknown=cells[:, 2:3])
        return out


class Network(torch.nn.Module):
    """Head on stored descriptions; with ``tune`` the coarse ones are made anew by a learning copy of ``high``."""

    def __init__(self, config):
        super().__init__()
        self.head = Heads(**{key: config.get(key, DEFAULTS[key]) for key in HEAD_KEYS})
        self.high = Encoder(pretrained=True).high if config['tune'] else None

    def train(self, mode=True):
        super().train(mode)
        if self.high is not None:
            self.high.eval()                     # its batch norm stays as it was
        return self

    def described(self, batch):
        found = {name: batch[name] for name in ('now', 'empty', 'ago') if name in batch}
        if self.high is not None:
            found = {name: [fine, self.high(fine)] for name, (fine, _coarse) in found.items()}
        return found['now'], found['empty'], batch['mask'], found.get('ago')

    def forward(self, batch):
        return self.head(*self.described(batch))

    def each(self, batch):
        """(score, votes) of every head, for learning."""
        return self.head.each(*self.described(batch))


class OneNetwork(torch.nn.Module):
    """``Stacked`` with the calls of ``Network``."""

    def __init__(self, config):
        super().__init__()
        self.net = Stacked(True, config['grid'], config['width'], config['drop'], config['sharp'])

    def forward(self, batch):
        return self.net(torch.cat([batch['now'], batch['empty'], batch['white']], 1))

    def each(self, batch):
        return [self.net(torch.cat([shaken(batch['now']), shaken(batch['empty'], .3), batch['white']], 1))]


def shaken(picture, share=1.):
    """A little other light and noise every time: five stored copies are soon known by heart."""
    count = len(picture)
    gain, more = 1 + share * .15 * torch.randn(count, 1, 1, 1), share * .15 * torch.randn(count, 1, 1, 1)
    return torch.where(picture == 0, picture, picture * gain + more + share * .12 * torch.rand(count, 1, 1, 1) * torch.randn_like(picture))


def mirrored(batch):
    """Half of the samples left to right."""
    turn = torch.rand(len(batch['mask'])) < .5
    for name, value in batch.items():
        value[turn] = value[turn].flip(-1)
    return batch


def built(config):
    return OneNetwork(config) if config.get('kind') == 'stack' else Network(config)


def together(parts):
    out = {}
    for name in parts[0]:
        if isinstance(parts[0][name], list):
            out[name] = [torch.cat([part[name][i] for part in parts]) for i in range(2)]
        else:
            out[name] = torch.cat([part[name] for part in parts])
    return out


class Batches:
    """Half objects, half noise; a part of them made, a part «somebody left»; doubtful looks for the map alone."""

    def __init__(self, config, real, made, learning, rng):
        self.config, self.real, self.made, self.rng = config, real, made, rng
        self.objects, self.noise = (Drawer(real.table, learning, answer) for answer in (1, 0))
        self.lasting = Drawer(real.table, learning, 0, real.table['hits'] >= LASTING)
        self.doubt = Drawer(real.table, learning, -1, dataset.holds_object(real.table) | (real.table['answer'] == -1))
        fits = np.isin(made.table['video'], learning) & (np.isin(made.table['source'], learning) | (made.table['source'] == ''))
        self.made_rows = [np.flatnonzero(fits & (made.table['answer'] == answer)) for answer in (1, 0)]

    def chance(self, drawer):
        return [self.config['night_chance'] if videos.is_night(v) else 1. for v in drawer.videos]

    def copies(self, count):
        return self.rng.integers(0, self.config['copies'] + 1, count)

    def next(self):
        size, c = self.config['batch'], self.config
        made, doubt = int(round(size * c['made'] / 2)), int(round(size * c['doubt']))
        real = (size - 2 * made - doubt) // 2
        left = int(round(real * c['left']))
        parts, answers = [], []
        lasting = int(round((real - left) * c['long']))
        for drawer, count, answer in ((self.objects, real, 1), (self.noise, real - left - lasting, 0), (self.lasting, lasting, 0),
                                      (self.doubt, doubt, -1)):
            if count:
                parts.append(self.real.take(drawer.take(count, self.rng, self.chance(drawer)), self.copies(count)))
                answers += [answer] * count
        if left:
            part = self.real.take(self.objects.take(left, self.rng), self.copies(left))
            part['now'], part['empty'] = part['empty'], part['now']
            if 'ago' in part:
                part['ago'] = part['now']
            part['object'] = torch.zeros_like(part['object'])
            parts.append(part)
            answers += [0] * left
        for rows, answer in zip(self.made_rows, (1, 0)):
            if made:
                parts.append(self.made.take(self.rng.choice(rows, made), self.copies(made)))
                answers += [answer] * made
        return together(parts), torch.tensor(answers)


def scored(network, store, rows, size=512):
    """Scores of the plain copies."""
    network.eval()
    out = []
    with torch.inference_mode():
        for begin in range(0, len(rows), size):
            part = rows[begin:begin + size]
            out.append(network(store.take(part, np.zeros(len(part), int)))[0][:, 0].numpy())
    return np.concatenate(out) if out else np.zeros(0, np.float32)


def learn(config, real, made, learning, seed, epochs=None, note=print, look=None):
    """``look(network, epoch)`` is called after every ``curve`` epochs."""
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    network = built(config)
    epochs, steps = epochs or config['epochs'], config['draws'] // config['batch']
    groups = [{'params': network.net.parameters() if config['kind'] == 'stack' else network.head.parameters(), 'lr': config['rate']}]
    if config['tune']:
        groups.append({'params': network.high.parameters(), 'lr': config['tune_rate']})
    optimiser = torch.optim.AdamW(groups, weight_decay=config['decay'])
    whole = epochs * steps
    plan = torch.optim.lr_scheduler.LambdaLR(
        optimiser, lambda step: min(1., (step + 1) / (.05 * whole)) * (.02 + .98 * .5 * (1 + math.cos(math.pi * step / whole))))
    batches = Batches(config, real, made, learning, rng)
    learner, mean = network, None
    if config['average']:
        mean = torch.optim.swa_utils.AveragedModel(network, multi_avg_fn=torch.optim.swa_utils.get_ema_multi_avg_fn(config['average']),
                                                   use_buffers=True)
    for epoch in range(epochs):
        network.train()
        sums, begin = np.zeros(2), time.perf_counter()
        for _ in range(steps):
            batch, answer = batches.next()
            if config['kind'] == 'stack':
                batch = mirrored(batch)
            found = [losses(score, votes, answer, batch['object'], batch['unknown'], config['map_weight'], config['positive'],
                            config['focal'], config['objects']) for score, votes in learner.each(batch)]
            parts = [sum(part) for part in zip(*found)]
            optimiser.zero_grad()
            sum(parts).backward()
            optimiser.step()
            plan.step()
            if mean is not None:
                mean.update_parameters(network)
            sums += [float(part.detach()) / len(found) for part in parts]
        if (epoch + 1) % config['curve'] == 0 or epoch == epochs - 1:
            note('  epoch {} loss {:.3f} map {:.3f}, {:.0f} s'.format(epoch + 1, *(sums / steps), time.perf_counter() - begin))
            if look is not None:
                look(network if mean is None else mean.module, epoch + 1)
    return network if mean is None else mean.module


def halved(learning, half):
    """Every other video of each category: do more videos still help?"""
    if not half:
        return learning
    ordered = sorted(learning, key=lambda v: (not videos.is_night(v), v))
    return ordered[half - 1::2]


def judged_rows(found):
    return np.unique(np.concatenate([t['early'] for t in found if t['keep'] or t['noise']]))


def run(name, config, seed=0, split=0, only=None):
    folder = RUNS / name
    folder.mkdir(parents=True, exist_ok=True)
    config_path, mine = folder / 'config.json', dict(config, seed=seed, split=split)
    if any(folder.glob('fold*.npz')):
        before = dict(DEFAULTS, **json.loads(config_path.read_text(encoding='utf-8')))
        changed = [key for key in mine if mine[key] != before.get(key)]
        if changed:
            raise SystemExit('{} is a finished run with another {}: take another name'.format(name, ', '.join(changed)))
    config_path.write_text(json.dumps(mine), encoding='utf-8')
    real, made = Store(config, 'learn'), Store(config, config['pool'])
    found = dataset.tracks(real.table)
    folds = videos.folds(split)
    for number in only if only is not None else range(len(folds)):
        path = folder / 'fold{}.npz'.format(number)
        if path.exists():
            continue
        out = folds[number]
        learning = halved([v for each in folds for v in each if v not in out], config['half'])
        begin = time.perf_counter()
        unseen = np.flatnonzero(np.isin(real.table['video'], out))
        curve = {}
        network = learn(config, real, made, learning, 100 * seed + number, note=lambda line: print(name, number, line, flush=True),
                        look=lambda network, epoch: curve.update({'epoch_{}'.format(epoch): scored(network, real, unseen)}))
        seen = judged_rows([t for t in found if t['video'] in learning])
        fresh = np.flatnonzero(np.isin(made.table['video'], out))
        torch.save({'config': config, 'learned': learning, 'state': network.state_dict()}, folder / 'fold{}.pt'.format(number))
        np.savez_compressed(path, unseen=unseen, unseen_score=scored(network, real, unseen), seen=seen,
                            seen_score=scored(network, real, seen), made=fresh, made_score=scored(network, made, fresh), **curve)
        print(name, 'fold', number, 'done, {:.0f} s'.format(time.perf_counter() - begin), flush=True)
    return summary(name, real.table, made.table, found, folds, split)


def final(name):
    """Step 8: the settings of a finished run, learned from all videos but the exam's -> final.pt."""
    folder = RUNS / name
    config = dict(DEFAULTS, **json.loads((folder / 'config.json').read_text(encoding='utf-8')))
    learning = videos.learning_videos()
    network = learn(config, Store(config, 'learn'), Store(config, config['pool']), learning, 100 * config['seed'] + 99,
                    note=lambda line: print(name, 'final', line, flush=True))
    torch.save({'config': config, 'learned': learning, 'state': network.state_dict()}, folder / 'final.pt')
    print(name, 'learned from', len(learning), 'videos')


def summary(name, table, made, found, folds, split=0):
    """Out of fold over the finished folds, on the learning videos (mean of the folds), made samples of unseen videos."""
    folder = RUNS / name
    files = [np.load(folder / 'fold{}.npz'.format(n)) for n in range(len(folds)) if (folder / 'fold{}.npz'.format(n)).exists()]
    if not files:
        return None
    scores = np.full(len(table['answer']), np.nan, np.float32)
    for each in files:
        scores[each['unseen']] = each['unseen_score']
    finished = ~np.isnan(scores)
    mine = [t for t in found if finished[t['looks'][0]]]
    out = measure.numbers(table, scores, mine, split=split)
    known = []
    for each in files:
        filled = np.full(len(scores), np.nan, np.float32)
        filled[each['seen']] = each['seen_score']
        seen = [dict(t, looks=t['early']) for t in found if (t['keep'] or t['noise']) and not np.isnan(filled[t['early'][0]])]
        known.append(measure.headline(measure.Tracks(table, filled, seen)))
    out['learned'] = np.nanmean(known, 0).tolist()
    fresh = [np.isin(made['source'][each['made']], [*np.unique(table['video'][each['unseen']]), '']) for each in files]
    rows, values = (np.concatenate([each[key][new] for each, new in zip(files, fresh)]) for key in ('made', 'made_score'))
    limit = np.where(made['night'][rows], out['limits'][1], out['limits'][0])
    out['made'] = {kind: float((values >= limit)[made['kind'][rows] == kind].mean()) for kind in np.unique(made['kind']).tolist()}
    out['folds'], out['curve'] = len(files), {}
    for key in sorted((k for k in files[0].files if k.startswith('epoch_')), key=lambda k: int(k[6:])):
        then = np.full(len(scores), np.nan, np.float32)
        for each in files:
            then[each['unseen']] = each[key]
        out['curve'][key[6:]] = round(measure.headline(measure.Tracks(table, then, mine))[0], 3)
    np.savez_compressed(folder / 'scores.npz', scores=scores)
    (folder / 'numbers.json').write_text(json.dumps(out), encoding='utf-8')
    return out


def line(name, out):
    made = ' '.join('{} {:.0%}'.format(kind, share if kind in changes.OBJECT_KINDS else 1 - share) for kind, share in
                    sorted(out['made'].items(), key=lambda item: (item[0] not in changes.OBJECT_KINDS, item[0])))
    return ('{}: unseen {:.1%} (day {:.1%}, night {:.1%}; videos {}; near {:.1%}), learned from {:.1%} (day {:.1%}, night {:.1%}), '
            'folds {}; made, objects kept and noise away: {}; by epoch {}').format(
        name, out['headline'], out['day'], out['night'], out['spread']['both'], out['near'], *out['learned'], out['folds'], made,
        ' '.join('{}:{:.1%}'.format(*item) for item in out['curve'].items()))


def value(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('name')
    parser.add_argument('--set', nargs='*', default=[], metavar='KEY=VALUE')
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--split', type=int, default=0)
    parser.add_argument('--folds', default='')
    parser.add_argument('--threads', type=int, default=1)
    parser.add_argument('--final', action='store_true', help='step 8: the settings of this finished run, from all videos')
    parser.add_argument('--show', action='store_true', help='all numbers of a finished run')
    args = parser.parse_args()
    torch.set_num_threads(args.threads)
    if args.show:
        out = json.loads((RUNS / args.name / 'numbers.json').read_text(encoding='utf-8'))
        print(line(args.name, out))
        print(measure.text(out))
        return
    if args.final:
        final(args.name)
        return
    config = dict(DEFAULTS)
    for item in args.set:
        key, text = item.split('=', 1)
        if key not in DEFAULTS:
            parser.error('unknown setting: ' + key)
        config[key] = value(text)
    out = run(args.name, config, args.seed, args.split, [int(n) for n in args.folds.split(',')] if args.folds else None)
    print(line(args.name, out), flush=True)


if __name__ == '__main__':
    main()
