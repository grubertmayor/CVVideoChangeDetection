"""tools.opt.stage_rule: stage-1 lexicographic rule with tolerances."""

import unittest

from tests import WatchdogTestCase

from tools.opt.stage_rule import BUDGETS, Candidate, budget_for, rank, select_best


def cand(name, req=50, desired=4, large=10.0, coverage=0.8, small=100.0, p95=20.0, total=100, minutes=10.0):
    return Candidate(name, {
        'required_detected': req, 'required_total': total, 'desired_weighted': desired,
        'desired_weighted_max': 20, 'large_per_min': large, 'coverage': coverage,
        'small_per_min': small, 'minutes': minutes,
    }, p95)


class RuleTests(WatchdogTestCase):
    def test_required_detection_decides_beyond_one_object(self):
        self.assertEqual(select_best([cand('a', req=50), cand('b', req=48, desired=10)]).name, 'a')

    def test_one_object_is_a_tie_and_falls_to_desired(self):
        self.assertEqual(select_best([cand('a', req=50, desired=2), cand('b', req=49, desired=6)]).name, 'b')

    def test_one_percent_recall_is_a_tie(self):
        # total 300: 3 objects = 1 %
        best = select_best([cand('a', req=200, total=300, large=9.0), cand('b', req=197, total=300, large=5.0)])
        self.assertEqual(best.name, 'b')

    def test_then_large_noise_coverage_small_noise_and_speed(self):
        self.assertEqual(select_best([cand('a', large=10.0), cand('b', large=8.0)]).name, 'b')
        # large within 1 component over 10 minutes (0.1/min): tie -> coverage
        self.assertEqual(select_best([cand('a', large=10.05, coverage=0.9), cand('b', large=10.0)]).name, 'a')
        self.assertEqual(select_best([cand('a', small=150.0), cand('b', small=100.0)]).name, 'b')
        self.assertEqual(select_best([cand('a', p95=21.0), cand('b', p95=12.0)]).name, 'b')

    def test_a_slower_candidate_wins_only_when_strictly_better_in_detection(self):
        fast = cand('fast', p95=20.0, req=50, large=12.0)
        slow_quiet = cand('slow_quiet', p95=33.0, req=50, large=2.0)
        self.assertEqual(select_best([fast, slow_quiet]).name, 'fast')
        slow_better = cand('slow_better', p95=33.0, req=53)
        self.assertEqual(select_best([fast, slow_quiet, slow_better]).name, 'slow_better')
        slow_desired = cand('slow_desired', p95=33.0, req=50, desired=9)
        self.assertEqual(select_best([fast, slow_desired]).name, 'slow_desired')

    def test_over_40_ms_never_wins_and_unknown_cost_counts_as_fast(self):
        self.assertEqual(select_best([cand('a', req=90, p95=41.0), cand('b', req=10)]).name, 'b')
        self.assertIsNone(select_best([cand('a', p95=45.0)]))
        self.assertEqual(select_best([cand('a', req=60, p95=None), cand('b', req=50)]).name, 'a')

    def test_ties_prefer_the_best_worst_neighbour_then_speed(self):
        steady = cand('steady', p95=22.0)
        steady.worst = cand('n1', large=11.0).summary
        fast_fragile = cand('fragile', p95=12.0)
        fast_fragile.worst = cand('n2', large=40.0).summary
        self.assertEqual(select_best([fast_fragile, steady]).name, 'steady')
        same = cand('same_fast', p95=12.0)
        same.worst = cand('n3', large=11.05).summary          # tie with steady's neighbour -> speed
        self.assertEqual(select_best([steady, same]).name, 'same_fast')
        better = cand('better', req=60, p95=22.0)             # stability never outranks the criteria
        better.worst = cand('n4', req=10).summary
        self.assertEqual(select_best([steady, better]).name, 'better')

    def test_after_stability_a_lower_merge_rate_wins_before_speed(self):
        fast = cand('fast', p95=12.0)
        fast.merge_rate = 0.10
        clean = cand('clean', p95=20.0)
        clean.merge_rate = 0.02
        self.assertEqual(select_best([fast, clean]).name, 'clean')
        near = cand('near', p95=11.0)
        near.merge_rate = 0.025                               # within 1 percentage point -> speed
        self.assertEqual(select_best([clean, near]).name, 'near')
        steady = cand('steady', p95=20.0)
        steady.worst, steady.merge_rate = cand('n1', large=11.0).summary, 0.5
        fragile = cand('fragile', p95=12.0)
        fragile.worst, fragile.merge_rate = cand('n2', large=40.0).summary, 0.0
        self.assertEqual(select_best([fragile, steady]).name, 'steady')   # stability comes first
        unknown = cand('unknown', p95=5.0)
        unknown.merge_rate = float('nan')                    # no blob held an object: never preferred
        for order in ([unknown, clean], [clean, unknown]):
            self.assertEqual(select_best(order).name, 'clean')

    def test_per_algorithm_speed_budgets(self):
        self.assertEqual((budget_for('gsoc').preferred_ms, budget_for('gsoc').hard_ms), (30.0, 40.0))
        self.assertEqual((budget_for('subsense').preferred_ms, budget_for('subsense').hard_ms), (50.0, 50.0))
        subsense = budget_for('subsense')
        # SuBSENSE: no separate target; 45 ms competes on quality alone, 55 ms never wins
        self.assertEqual(select_best([cand('a', p95=45.0, large=5.0), cand('b', p95=31.0)], subsense).name, 'a')
        self.assertIsNone(select_best([cand('a', p95=55.0)], subsense))
        gsoc = budget_for('gsoc')
        # GSOC: 28 ms is inside the 30 ms target; 35 ms wins only when strictly better in detection
        self.assertEqual(select_best([cand('a', p95=28.0, large=5.0), cand('b', p95=12.0)], gsoc).name, 'a')
        self.assertEqual(select_best([cand('a', p95=35.0, large=5.0), cand('b', p95=12.0)], gsoc).name, 'b')
        self.assertIsNone(select_best([cand('a', p95=41.0)], gsoc))
        self.assertEqual([c.name for c in rank([cand('a', p95=45.0, large=5.0), cand('b', p95=31.0)], 2, subsense)],
                         ['a', 'b'])
        self.assertIn('mog2', BUDGETS)

    def test_rank_returns_the_top_k_in_order(self):
        names = [c.name for c in rank([cand('a', req=40), cand('b', req=60), cand('c', req=50),
                                       cand('d', p95=50.0)], 3)]
        self.assertEqual(names, ['b', 'c', 'a'])


if __name__ == '__main__':
    unittest.main()
