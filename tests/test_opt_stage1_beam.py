"""tools.opt.stage1_beam: beam members, edge flags, mask recording."""

import json
import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import numpy as np

from tests.test_opt_stage_search import tiny_dataset
from tests.test_opt_stages import moving_frames
from tools.eval_events import configure_determinism
from tools.opt import stage1_beam
from tools.opt.search import load_masks
from tools.opt.spaces import defaults_for
from tools.opt.stage_search import evaluate_batch, params_key, select_rows
from tools.opt.stages import STAGE1, mask_frames, stage_settings


def summary(required, total=100):
    return {'required_detected': required, 'required_total': total}


class BeamRuleTests(WatchdogTestCase):
    def test_edge_flags_mark_values_one_step_from_leaving_the_range(self):
        dims = {'blur': {'type': 'choice', 'values': [0, 3, 5, 7]},
                'hits': {'type': 'int', 'low': 8, 'high': 64, 'step': 8},
                'alpha': {'type': 'float', 'low': 0.003, 'high': 0.03, 'step': 1.5, 'log': True},
                'ratio': {'type': 'float', 'low': 0.2, 'high': 0.5, 'step': 0.05}}
        self.assertEqual(stage1_beam.edge_keys({'blur': 7, 'hits': 8, 'alpha': 0.025, 'ratio': 0.333}, dims),
                         {'blur': 'high', 'hits': 'low', 'alpha': 'high'})
        self.assertEqual(stage1_beam.edge_keys({'blur': 3, 'hits': 32, 'alpha': 0.004, 'ratio': 0.6}, dims),
                         {'alpha': 'low', 'ratio': 'outside'})

    def test_a_member_is_dropped_only_beyond_the_required_tolerance_on_both_splits(self):
        tune = {'a': summary(50), 'b': summary(49), 'c': summary(47), 'd': summary(40)}
        validation = {'a': summary(30), 'b': summary(28), 'c': summary(31), 'd': summary(25)}
        dropped = stage1_beam.drop_members(tune, validation)
        self.assertEqual(set(dropped), {'d'})        # c trails on TUNE but leads on VALIDATION; b trails on both
        self.assertIn('TUNE', dropped['d'])
        self.assertIn('VALIDATION', dropped['d'])
        self.assertEqual(stage1_beam.drop_members({'a': summary(300, 300), 'b': summary(297, 300)},
                                                  {'a': summary(10), 'b': summary(5)}), {})

    def test_subsense_blur_does_not_change_the_masks_so_blur_only_members_merge(self):
        configure_determinism(True)
        masks = {}
        for blur in (0, 7):
            settings = stage_settings(STAGE1, 'subsense', {'preprocessing_blur_size': blur})
            masks[blur] = [m for _, m, _ in mask_frames(moving_frames(40), 'subsense', settings)]
        self.assertTrue(all((a is None and b is None) or np.array_equal(a, b) for a, b in zip(masks[0], masks[7])))
        with tempfile.TemporaryDirectory() as folder:
            dims = STAGE1.searched('subsense')
            defaults = defaults_for(dims)
            logical = dict(defaults, **stage1_beam.LOGICAL['subsense'])
            write_stage1(folder, 'subsense', defaults, dict(logical, preprocessing_blur_size=7))
            merged = []
            names = [n for n, _ in stage1_beam.initial_members('subsense', 'day', folder, merged)]
            self.assertEqual(names, ['defaults', 'search'])
            self.assertEqual([(m['name'], m['into']) for m in merged], [('logical', 'search')])


def write_stage1(folder, algorithm, defaults, best, tune=None, validation=None):
    tune, validation = tune or {}, validation or {}
    result = {'stage': 'stage1', 'algorithm': algorithm, 'preset': 'day', 'defaults': {'params': defaults, 'tune': tune.get('d'), 'validation': validation.get('d')},
              'candidates': [{'params': best, 'tune': tune.get('b'), 'validation': validation.get('b')}]}
    Path(folder).mkdir(parents=True, exist_ok=True)
    (Path(folder) / 'stage1_{}_day.json'.format(algorithm)).write_text(json.dumps(result), encoding='utf-8')


class BeamRecordingTests(WatchdogTestCase):
    def test_record_writes_masks_and_metrics_matching_the_search_evaluation(self):
        configure_determinism(True)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'data'
            labels = tiny_dataset(root)
            dims = STAGE1.searched('gsoc')
            defaults = defaults_for(dims)
            best = dict(defaults, gsoc_alpha=0.02, preprocessing_blur_size=0)
            scores = {}
            for split in ('tune', 'validation'):
                out = evaluate_batch([defaults, best], select_rows(split, 'day', labels), 'gsoc', 1, root=root)
                scores[split] = {'d': out[params_key(defaults)], 'b': out[params_key(best)]}
            results = Path(folder) / 'results'
            write_stage1(results, 'gsoc', defaults, best, scores['tune'], scores['validation'])
            beam = stage1_beam.Beam('gsoc', 'day', Path(folder) / 'beam', root, labels, results)
            out = beam.record(workers=1)
            self.assertEqual([m['name'] for m in out['members']], ['defaults', 'search', 'logical'])
            for member in out['members']:
                self.assertIsNotNone(member['tune'])
                self.assertIsNotNone(member['validation'])
                self.assertGreater(member['recorded_tune']['bytes'], 0)
                self.assertTrue(member['kept'])
            self.assertTrue(out['members'][0]['matches_stage1'])
            self.assertTrue(out['members'][1]['matches_stage1'])
            row = select_rows('tune', 'day', labels)[0]
            masks = load_masks(stage1_beam.mask_path(beam.folder, 'search', 'tune', row))
            self.assertEqual(len(masks), row['frames'])
            lines = len(beam.clips_path.read_text(encoding='utf-8').splitlines())
            stage1_beam.Beam('gsoc', 'day', beam.folder, root, labels, results).record(workers=1)
            self.assertEqual(len(beam.clips_path.read_text(encoding='utf-8').splitlines()), lines)  # resumed
            self.assertTrue(beam.result_file.is_file())


if __name__ == '__main__':
    unittest.main()
