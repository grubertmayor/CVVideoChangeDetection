"""tools.opt.search: resumable seeded search; replayed trials equal direct runs."""

import json
import tempfile
import unittest
from pathlib import Path

from tests import WatchdogTestCase

import numpy as np

from params import default_settings
from tools.eval_events import configure_determinism
from tools.opt.encode import write_h264
from tools.opt.evaluate import run_clip, score_clip
from tools.opt.search import Budget, load_masks, read_results, run_search, save_masks
from tools.opt.spaces import load_space


def write_clips(folder):
    rows = []
    for number in range(2):
        frames = []
        for index in range(90):
            frame = np.full((120, 160, 3), 100, np.uint8)
            if index >= 40:
                x = 2 * (index - 40) + 10 * number
                frame[50:80, x:x + 12] = 20
            frames.append(frame)
        clip = 'c{}.mp4'.format(number)
        write_h264(frames, Path(folder) / clip, 15.0)
        rows.append({
            'clip': clip, 'source': 'procedural', 'night': False, 'fps': 15.0, 'negative': False,
            'first_object_frame': 41, 'motion_start_frame': 41, 'eval_first': 1, 'eval_last': 90,
            'split': 'tune', 'gt': None,
            'events': [{'tier': 'required', 'class': 'person', 'kind': 'person_walker',
                        'first_object_frame': 41, 'motion_start_frame': 41}],
        })
    return rows


class SearchTests(WatchdogTestCase):
    def setUp(self):
        configure_determinism(True)
        self.addCleanup(configure_determinism, False)

    def test_masks_round_trip(self):
        masks = [np.arange(12, dtype=np.uint8).reshape(3, 4), None]
        with tempfile.TemporaryDirectory() as folder:
            save_masks(Path(folder) / 'm.pkl', masks)
            loaded = load_masks(Path(folder) / 'm.pkl')
        self.assertTrue(np.array_equal(loaded[0], masks[0]))
        self.assertIsNone(loaded[1])

    def test_each_pool_process_gets_its_own_subsense_config_directory(self):
        import os
        from unittest import mock
        from tools.opt.search import _init_worker
        import cv2
        threads = cv2.getNumThreads()
        try:
            with mock.patch.dict(os.environ, {}, clear=False):
                _init_worker(True)
                folder = os.environ['FRAMEGUARD_APP_DATA_DIR']
                self.assertIn(str(os.getpid()), folder)
                self.assertTrue(Path(folder).is_dir())
        finally:
            from tools.eval_events import configure_determinism
            configure_determinism(False)
            cv2.setNumThreads(threads)

    def test_budget_is_seeded(self):
        dims = load_space('mog2')['outer']
        a = Budget(dims, 10, 7, {k: 0 for k in dims})
        b = Budget(dims, 10, 7, {k: 0 for k in dims})
        self.assertEqual(a.params(3, None, set()), b.params(3, None, set()))
        self.assertEqual(a.params(0, None, set()), {k: 0 for k in dims})

    def test_search_is_resumable_and_replay_matches_direct(self):
        with tempfile.TemporaryDirectory() as folder:
            rows = write_clips(folder)
            out = Path(folder) / 'run'
            run_search(rows, folder, 'mog2', 'simple', out, n_outer=2, n_inner=3, seed=1)
            first = read_results(out / 'results.jsonl')
            self.assertEqual(len(first), 6)
            run_search(rows, folder, 'mog2', 'simple', out, n_outer=2, n_inner=3, seed=1)
            lines = (out / 'results.jsonl').read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 6)                        # nothing recomputed
            self.assertFalse((out / 'masks').exists() and any((out / 'masks').iterdir()))
            # replayed trial (outer 1, inner 2) == a direct run with the same settings
            record = first[(1, 2)]
            space = load_space('mog2')
            settings = dict(default_settings(), **space['fixed'], tracker_type='simple',
                            **record['outer_params'], **record['inner_params'])
            direct = [score_clip(row, None, run_clip(row, folder, 'mog2', 'simple', settings)) for row in rows]
            detected = sum(e['detected'] for s in direct for e in s['events'])
            self.assertEqual(record['summary']['required_total'] - record['summary']['required_misses'], detected)
            self.assertEqual(json.loads(json.dumps(record['outer_params'])), record['outer_params'])


class RobustnessTests(WatchdogTestCase):
    def setUp(self):
        configure_determinism(True)
        self.addCleanup(configure_determinism, False)

    def test_one_step_neighbours_and_worst_case(self):
        from tools.opt.robustness import check, report
        space = load_space('mog2')
        defaults = default_settings()
        outer = {k: defaults[k] for k in space['outer']}
        inner_dims = dict(space['inner'], **space['inner_tracker']['simple'])
        inner = {k: defaults[k] for k in inner_dims}
        inner['min_area_px'] = 10            # inside the space (4-60); the app default 80 is outside it
        with tempfile.TemporaryDirectory() as folder:
            rows = write_clips(folder)
            result = check(rows, folder, 'mog2', 'simple', outer, inner, Path(folder) / 'rb',
                           outer_keys={'mog2_history'}, inner_keys={'min_area_px', 'tracker_confirm_n'})
        keys = sorted((r['key'], r['value']) for r in result['neighbours'])
        self.assertEqual(keys, [('min_area_px', 8), ('min_area_px', 12), ('mog2_history', 400),
                                ('mog2_history', 600), ('tracker_confirm_n', 2), ('tracker_confirm_n', 4)])
        self.assertIn(result['worst'], result['neighbours'])
        self.assertIn('min_area_px = 8', report(result))


if __name__ == '__main__':
    unittest.main()
