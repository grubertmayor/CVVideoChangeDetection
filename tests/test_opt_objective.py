"""tools.opt.objective: lexicographic selection rule and its scalar score."""

import random
import unittest

from tests import WatchdogTestCase

from tools.opt.objective import Metrics, scalar_score, select_best, selection_key


def m(p95=25.0, misses=0, desired=0, fa_real=0.0, fa_synth=0.0, tta_p90=1000.0, name=''):
    return Metrics(
        name=name, p95_ms=p95, required_misses=misses, desired_weighted=desired,
        fa_per_hour_real=fa_real, fa_per_hour_synthetic=fa_synth, tta_p90_ms=tta_p90,
    )


class RuleTests(WatchdogTestCase):
    def check(self, winner, loser):
        self.assertIs(select_best([loser, winner]), winner)
        self.assertIs(select_best([winner, loser]), winner)
        self.assertGreater(scalar_score(winner), scalar_score(loser))

    def test_33ms_with_fewer_false_alarms_loses_to_28ms(self):
        self.check(m(p95=28, fa_real=12.0, name='28'), m(p95=33, fa_real=1.0, name='33'))

    def test_33ms_catching_one_more_approaching_bird_wins(self):
        # bird approaching weighs 2
        self.check(m(p95=33, desired=7, fa_real=9.0), m(p95=28, desired=5, fa_real=0.0))

    def test_faster_alerts_alone_never_justify_exceeding_30ms(self):
        self.check(m(p95=29.9, tta_p90=5000), m(p95=30.1, tta_p90=100))

    def test_40ms_is_an_absolute_cap(self):
        self.check(m(p95=39.9, misses=3), m(p95=40.1, misses=0, desired=9))
        self.assertIsNone(select_best([m(p95=41)]))

    def test_required_misses_come_before_desired_detections(self):
        self.check(m(misses=0, desired=0), m(misses=1, desired=10))
        self.check(m(p95=35, misses=0), m(p95=20, misses=1))  # minimal misses if none reach 0

    def test_real_background_false_alarms_before_synthetic_then_tta(self):
        self.check(m(fa_real=1, fa_synth=50), m(fa_real=2, fa_synth=0))
        self.check(m(fa_real=1, fa_synth=1, tta_p90=900), m(fa_real=1, fa_synth=1, tta_p90=950))

    def test_undefined_metrics_rank_worst_and_never_crash(self):
        nan, inf = float('nan'), float('inf')
        self.check(m(tta_p90=5000.0), m(tta_p90=nan))
        self.check(m(fa_real=50.0), m(fa_real=nan))
        self.assertIsNone(select_best([m(p95=inf), m(p95=nan)]))
        self.assertLess(scalar_score(m(p95=inf)), scalar_score(m(p95=41)))
        self.assertLess(scalar_score(m(p95=nan)), scalar_score(m(p95=41)))

    def test_scalar_score_preserves_the_rule_order(self):
        rng = random.Random(7)
        pool = [
            m(
                p95=rng.choice([20, 29, 30, 31, 39, 41]),
                misses=rng.randint(0, 3),
                desired=rng.randint(0, 6),
                fa_real=rng.choice([0.0, 0.5, 3.0, 12.0]),
                fa_synth=rng.choice([0.0, 2.0, 7.5]),
                tta_p90=rng.choice([400.0, 800.0, 1600.0]),
            )
            for _ in range(300)
        ]
        by_key = sorted(pool, key=selection_key)
        by_score = sorted(pool, key=scalar_score, reverse=True)
        self.assertEqual([selection_key(c) for c in by_key], [selection_key(c) for c in by_score])


if __name__ == '__main__':
    unittest.main()
