"""A learned network -> ONNX, and the check that OpenCV gives the same numbers as PyTorch.

    .bench/s20/venv/Scripts/python -m tools.comparator.export <run> [--count 500]     # fold0..4.onnx beside fold0..4.pt
    python -m tools.comparator.export <run> --check                                   # in the program's environment: cv2.dnn
"""
import argparse
import time

import numpy as np

from tools.comparator import dataset, videos
from tools.comparator import pictures as p

RUNS = videos.WORK / 'runs'


def batch(looks, rows, ago=False):
    """Plain samples as the network gets them: now, empty, mask[, ago]."""
    out = []
    for row in rows:
        record = looks[row]
        now, empty, before = p.normalised(np.array(record['now']), np.array(record['empty']), np.array(record['ago']))
        layers = [now, empty, (np.array(record['mask']) > 0).astype(np.float32)]
        out.append(np.stack(layers + [before] if ago else layers))
    return np.stack(out).astype(np.float32)


def assembled(kept):
    """The whole network from what a run keeps: the learned head and, when it learned, ``high``."""
    from tools.comparator.network import Comparator, Stacked
    from tools.comparator.train import DEFAULTS, HEAD_KEYS
    config, state = kept['config'], kept['state']
    if config.get('kind') == 'stack':
        network = Stacked(False, config['grid'], config['width'], config['drop'], config['sharp'])
        network.load_state_dict({name[4:]: value for name, value in state.items()})
        return network.eval()
    network = Comparator(pretrained=True, **{key: config.get(key, DEFAULTS[key]) for key in HEAD_KEYS})
    network.head.load_state_dict({name[5:]: value for name, value in state.items() if name.startswith('head.')})
    if config['tune']:
        network.encoder.high.load_state_dict({name[5:]: value for name, value in state.items() if name.startswith('high.')})
    return network.eval()


def export(network, path, x):
    import torch
    torch.onnx.export(network, torch.from_numpy(x[:1]), str(path), opset_version=17, dynamo=False,
                      input_names=['x'], output_names=['score', 'votes'])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run')
    parser.add_argument('--count', type=int, default=500)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    folder = RUNS / args.run
    if args.check:
        import cv2
        cv2.setNumThreads(1)
        with np.load(folder / 'export.npz') as data:
            x, stems, scores, votes = data['x'], data['stems'], data['score'], data['votes']
        for stem, score, vote in zip(stems, scores, votes):
            net, costs, worst = cv2.dnn.readNetFromONNX(str(folder / '{}.onnx'.format(stem))), [], 0.0
            for number, sample in enumerate(x):
                begin = time.perf_counter()
                net.setInput(sample[None])
                mine = net.forward(['score', 'votes'])
                costs.append((time.perf_counter() - begin) * 1000)
                worst = max(worst, abs(float(mine[0].ravel()[0]) - float(score[number])), float(np.abs(mine[1][0, 0] - vote[number]).max()))
            print('{}: largest difference {:.2e} over {} samples; {:.2f} ms per look, p95 {:.2f}'.format(
                stem, worst, len(x), np.median(costs), np.percentile(costs, 95)))
        return
    import torch
    _table, looks = dataset.load('learn')
    stems = sorted(path.stem for path in folder.glob('*.pt'))
    rows = np.random.default_rng(500).choice(len(looks), args.count, replace=False)
    kept = [torch.load(folder / (stem + '.pt'), weights_only=False) for stem in stems]
    x = batch(looks, rows, kept[0]['config']['ago'])
    scores, votes = [], []
    for stem, each in zip(stems, kept):
        network = assembled(each)
        with torch.inference_mode():
            score, vote = network(torch.from_numpy(x))
        scores.append(score[:, 0].numpy())
        votes.append(vote[:, 0].numpy())
        export(network, folder / (stem + '.onnx'), x)
    np.savez(folder / 'export.npz', x=x, stems=np.array(stems), score=np.array(scores), votes=np.array(votes))
    print('exported', stems, [round((folder / (stem + '.onnx')).stat().st_size / 1e6, 2) for stem in stems], 'MB')


if __name__ == '__main__':
    main()
