"""tools.opt.stage_search: seeded, resumable stage-1 search on tiny clips."""

import json
import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

from tools import make_eval_clips
from tools.opt.spaces import load_space
from tools.opt.stage1_data import build_procedural
from tools.opt.stage_search import evaluate_batch, finalize, search, select_rows


def tiny_dataset(root):
    specs = {s['name']: s for s in make_eval_clips.build_specs()}
    rows = []
    for split, prefix in (('tune', ''), ('validation', 'val_')):
        for name in ('person_walk_15fps.avi', 'rigid_sway.avi'):
            spec = dict(specs[name], name=prefix + name, frames=60)
            rows.append(build_procedural(split, spec, root))
    labels = Path(root) / 'labels.json'
    labels.write_text(json.dumps(rows), encoding='utf-8')
    return labels


class StageSearchTests(WatchdogTestCase):
    def test_search_writes_top3_with_validation_cost_and_neighbours_and_resumes(self):
        outer = load_space('mog2')['outer']
        dims = {k: outer[k] for k in ('preprocessing_blur_size', 'mog2_var_threshold')}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'data'
            labels = tiny_dataset(root)
            kwargs = dict(workers=1, n_random=4, folder=Path(folder) / 'run', root=root, labels=labels,
                          results=Path(folder) / 'results', dims=dims)
            result = search('mog2', 'day', **kwargs)
            self.assertTrue(1 <= len(result['candidates']) <= 3)
            for candidate in result['candidates']:
                self.assertEqual(set(candidate['params']), set(dims))
                self.assertIsNotNone(candidate['tune'])
                self.assertIsNotNone(candidate['validation'])
                self.assertGreater(candidate['p95_ms'], 0.0)
                self.assertIsNotNone(candidate['worst_neighbour'])
            self.assertIsNotNone(result['defaults']['validation'])
            self.assertEqual(result['defaults']['tune']['required_total'], 1)
            self.assertTrue((Path(folder) / 'results' / 'stage1_mog2_day.json').is_file())
            from tools.opt.stage_report import load_results, report
            text = report(load_results(Path(folder) / 'results'))
            self.assertIn('mog2       day    dflt  tune', text)
            self.assertIn('mog2       day    #1    valid', text)
            self.assertIn('worst one-step neighbour', text)
            trials = (Path(folder) / 'run' / 'trials.jsonl').read_text(encoding='utf-8').splitlines()
            again = search('mog2', 'day', **kwargs)
            self.assertEqual(len((Path(folder) / 'run' / 'trials.jsonl').read_text(
                encoding='utf-8').splitlines()), len(trials))          # resumed: nothing re-run
            self.assertEqual([c['params'] for c in again['candidates']],
                             [c['params'] for c in result['candidates']])

    def test_finalize_takes_the_top3_from_computed_trials_without_new_tune_trials(self):
        outer = load_space('mog2')['outer']
        dims = {k: outer[k] for k in ('preprocessing_blur_size', 'mog2_var_threshold')}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'data'
            labels = tiny_dataset(root)
            run_folder = Path(folder) / 'run'
            from tools.opt.stage_search import Run, defaults_for, sample
            import numpy as np
            run = Run('mog2', 'day', run_folder, root, labels)
            rng = np.random.default_rng(3)
            params = [defaults_for(dims)] + [sample(dims, rng) for _ in range(3)]
            run.evaluate('tune', params, select_rows('tune', 'day', labels), 1, 'random')
            before = (run_folder / 'trials.jsonl').read_text(encoding='utf-8').splitlines()
            result = finalize('mog2', 'day', workers=1, folder=run_folder, root=root, labels=labels,
                              results=Path(folder) / 'results', dims=dims)
            records = [json.loads(line) for line in
                       (run_folder / 'trials.jsonl').read_text(encoding='utf-8').splitlines()]
            self.assertEqual(sum(1 for r in records if r['split'] == 'tune'), len(before))
            self.assertEqual(len(result['candidates']), 3)
            computed = [r['params'] for r in records if r['split'] == 'tune']
            for candidate in result['candidates']:
                self.assertIn(candidate['params'], computed)
                self.assertIsNotNone(candidate['validation'])
                self.assertGreater(candidate['p95_ms'], 0.0)
            self.assertIsNotNone(result['defaults']['validation'])
            self.assertTrue(result['finalized_from_trials'])

    def test_the_process_pool_gives_the_same_scores_as_one_process(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'data'
            labels = tiny_dataset(root)
            rows = select_rows('tune', 'day', labels)
            params = [{'mog2_var_threshold': 16.0}, {'mog2_var_threshold': 32.0}]
            single = evaluate_batch(params, rows, 'mog2', 1, root=root)
            pooled = evaluate_batch(params, rows, 'mog2', 2, root=root)
            self.assertEqual(single, pooled)
            self.assertEqual(len(pooled), 2)


if __name__ == '__main__':
    unittest.main()
