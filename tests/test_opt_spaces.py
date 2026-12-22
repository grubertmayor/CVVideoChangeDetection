"""tools.opt.spaces: search spaces, sampling and one-step neighbours."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from params import default_settings
from tools.opt.spaces import FIXED, build_space, defaults_for, load_space, neighbours, sample, validate


class SpaceTests(WatchdogTestCase):
    def test_spaces_are_valid_and_match_the_committed_json(self):
        for algorithm in ('subsense', 'gsoc', 'mog2'):
            space = build_space(algorithm)
            self.assertEqual(validate(space), [])
            self.assertEqual(load_space(algorithm)['outer'], space['outer'])
            for key in FIXED:
                self.assertNotIn(key, space['outer'])
                self.assertNotIn(key, space['inner'])

    def test_defaults_lie_inside_every_space(self):
        defaults = default_settings()
        for algorithm in ('subsense', 'gsoc', 'mog2'):
            space = build_space(algorithm)
            parts = [space['outer'], space['inner']] + list(space['inner_tracker'].values())
            for dims in parts:
                for key, dim in dims.items():
                    value = defaults[key]
                    if dim['type'] == 'choice':
                        self.assertIn(value, dim['values'], key)
                    else:
                        self.assertTrue(dim['low'] <= value <= dim['high'], key)

    def test_sampling_is_seeded_and_in_bounds(self):
        dims = build_space('gsoc')['outer']
        a = sample(dims, np.random.default_rng(5))
        self.assertEqual(a, sample(dims, np.random.default_rng(5)))
        for key, dim in dims.items():
            if dim['type'] != 'choice':
                self.assertTrue(dim['low'] <= a[key] <= dim['high'], key)

    def test_neighbours_move_one_key_one_step(self):
        dims = build_space('subsense')['outer']
        base = defaults_for(dims)
        found = neighbours(base, dims)
        for candidate in found:
            changed = [key for key in dims if candidate[key] != base[key]]
            self.assertEqual(len(changed), 1)
        lbsp = sorted(c['subsense_rel_lbsp_threshold'] for c in found
                      if c['subsense_rel_lbsp_threshold'] != base['subsense_rel_lbsp_threshold'])
        self.assertEqual(lbsp, [0.283, 0.383])


if __name__ == '__main__':
    unittest.main()
