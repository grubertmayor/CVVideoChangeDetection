"""tools.opt.fps_plan: constant-step decimation with outlier detection."""

import unittest

from tests import WatchdogTestCase

import numpy as np

from tools.opt.fps_plan import duplicate_share, plan


class PlanTests(WatchdogTestCase):
    def test_calibrated_outliers_stay_native(self):
        raw = {'a': 60.0, 'b': 70.0, 'c': 66.0, 'slow': 21.0, 'none': None, 'dup': 65.0}
        result = plan(raw, {'dup': 0.62, 'a': 0.1})
        # median of known raw = 65 -> factor 30/65
        self.assertEqual(result['a']['step'], 2)
        self.assertEqual(result['a']['fps'], 15.0)
        self.assertTrue(result['a']['fps_assumed'])
        self.assertEqual(result['none']['step'], 2)
        self.assertIsNone(result['none']['fps_estimate'])
        self.assertEqual(result['slow']['step'], 1)
        self.assertEqual(result['slow']['fps'], 10.0)                 # 21 * 30 / 65 = 9.7
        self.assertEqual(result['dup']['step'], 1)
        self.assertEqual(result['dup']['fps'], 30.0)
        self.assertEqual(result['dup']['outlier'], 'duplicated frames')


class DuplicateTests(WatchdogTestCase):
    def test_share_counts_identical_foreground_pairs(self):
        masks = []
        for frame in range(1, 13):
            mask = np.zeros((10, 30), np.uint8)
            mask[2:6, (frame - 1) // 3 * 4:(frame - 1) // 3 * 4 + 3] = 255   # moves every 3rd frame
            masks.append(mask)
        self.assertAlmostEqual(duplicate_share(masks, 1, 12), 8 / 11)
        self.assertEqual(duplicate_share([np.zeros((4, 4), np.uint8)] * 5, 1, 5), 0.0)


if __name__ == '__main__':
    unittest.main()
