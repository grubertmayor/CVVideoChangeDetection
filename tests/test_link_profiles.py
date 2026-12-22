"""S6.1: what a weak mobile link does, in tools/link_impairment.py (seeded, reproducible).

Bursty loss (Gilbert-Elliott), random outages, reordering, a bandwidth cap with a queue (bufferbloat),
a competing "video" stream that fills the cap, slowly varying in-order delay, and the lte_weak / video_full
profiles. Every statistic is checked over many packets with a fixed seed, within a tolerance.
"""
import argparse
import statistics

from tests import WatchdogTestCase


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def drive(imp, clock, n, period_s, size=40):
    """Submit n packets every period_s, polling at every release time (exact release times); return
    ([(index, submit time, release time or None)], dropped indices)."""
    released, submitted_at, dropped = {}, {}, set()

    def release_until(t):
        while imp.next_due() is not None and imp.next_due() <= t:
            clock.t = imp.next_due()
            for item in imp.pop_due(clock.t):
                released[item] = clock.t

    for i in range(n):
        t = 100.0 + i * period_s
        release_until(t)
        clock.t = t
        submitted_at[i] = t
        if not imp.submit(i, size=size):
            dropped.add(i)
    release_until(float('inf'))
    return [(i, submitted_at[i], released.get(i)) for i in range(n)], dropped


def loss_runs(dropped, n):
    runs, run = [], 0
    for i in range(n):
        if i in dropped:
            run += 1
        elif run:
            runs.append(run)
            run = 0
    if run:
        runs.append(run)
    return runs


class GilbertElliottTest(WatchdogTestCase):
    def test_mean_loss_and_burst_length(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        # good state: no loss; bad state: every packet lost, 8 packets long on average, 5 % of packets in it
        imp = LinkImpairment(loss=0.0, burst_loss=1.0, burst_len=8, burst_share=0.05, seed=7, clock=clock)
        n = 40000
        _rows, dropped = drive(imp, clock, n, 0.04)
        self.assertAlmostEqual(len(dropped) / n, 0.05, delta=0.01)
        runs = loss_runs(dropped, n)
        self.assertAlmostEqual(statistics.mean(runs), 8.0, delta=1.0)
        self.assertGreater(max(runs), 25)                                # geometric: long bursts happen

    def test_loss_in_both_states(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(loss=0.01, burst_loss=0.5, burst_len=10, burst_share=0.1, seed=3, clock=clock)
        n = 40000
        _rows, dropped = drive(imp, clock, n, 0.04)
        self.assertAlmostEqual(len(dropped) / n, 0.9 * 0.01 + 0.1 * 0.5, delta=0.01)

    def test_same_seed_same_drops(self):
        from tools.link_impairment import LinkImpairment
        a, b = Clock(), Clock()
        kw = dict(loss=0.02, burst_loss=0.7, burst_len=5, burst_share=0.05, seed=11)
        self.assertEqual(drive(LinkImpairment(clock=a, **kw), a, 3000, 0.04)[1],
                         drive(LinkImpairment(clock=b, **kw), b, 3000, 0.04)[1])

    def test_bad_values_refused(self):
        from tools.link_impairment import LinkImpairment
        for kw in (dict(burst_loss=1.5, burst_len=5, burst_share=0.1), dict(burst_loss=0.5, burst_len=0.5,
                   burst_share=0.1), dict(burst_loss=0.5, burst_len=5, burst_share=1.0)):
            with self.assertRaises(ValueError, msg=kw):
                LinkImpairment(**kw)


class RandomOutagesTest(WatchdogTestCase):
    def test_interval_and_duration(self):
        from tools.link_impairment import random_outages
        outages = random_outages(seed=5, every_s=60.0, min_s=1.0, max_s=5.0, horizon_s=60000.0)
        starts = [s for s, _d in outages]
        gaps = [b - (a + d) for (a, d), b in zip(outages, starts[1:])]
        self.assertAlmostEqual(statistics.mean(gaps), 60.0, delta=6.0)
        self.assertTrue(all(1.0 <= d <= 5.0 for _s, d in outages))
        self.assertAlmostEqual(statistics.mean(d for _s, d in outages), 3.0, delta=0.2)
        self.assertTrue(all(g > 0 for g in gaps))                       # never overlapping
        self.assertEqual(outages, random_outages(seed=5, every_s=60.0, min_s=1.0, max_s=5.0, horizon_s=60000.0))

    def test_both_directions_share_the_schedule(self):
        from tools.link_impairment import add_impairment_arguments, impairment_pair
        parser = argparse.ArgumentParser()
        add_impairment_arguments(parser)
        args = parser.parse_args(['--outage-every', '30', '--outage', '7:1'])
        up, down = impairment_pair(args)
        self.assertEqual(up.outages, down.outages)
        self.assertIn((7.0, 1.0), up.outages)
        self.assertGreater(len(up.outages), 10)


class ReorderTest(WatchdogTestCase):
    def test_a_held_packet_is_overtaken(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(delay_ms=50, reorder_p=0.05, reorder_ms=200, seed=9, clock=clock)
        n = 20000
        rows, _dropped = drive(imp, clock, n, 0.04)
        delays = {i: r - s for i, s, r in rows}
        held = [i for i, d in delays.items() if d > 0.2]
        self.assertAlmostEqual(len(held) / n, 0.05, delta=0.01)
        self.assertTrue(all(abs(delays[i] - 0.25) < 1e-9 for i in held))
        overtaken = sum(1 for i in range(n - 1) if any(rows[j][2] < rows[i][2] for j in range(i + 1, min(n, i + 10))))
        self.assertAlmostEqual(overtaken / n, 0.05, delta=0.01)


class BandwidthCapTest(WatchdogTestCase):
    def test_under_the_cap_nothing_waits(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(rate_kbps=100, queue_ms=200, clock=clock)
        rows, dropped = drive(imp, clock, 1000, 0.04, size=100)        # 20 kbit/s offered
        self.assertFalse(dropped)
        self.assertLess(max(r - s for _i, s, r in rows), 0.009)       # serialisation 8 ms only

    def test_over_the_cap_the_queue_fills_then_drops(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(rate_kbps=100, queue_ms=300, clock=clock)
        rows, dropped = drive(imp, clock, 2000, 0.01, size=250)        # 200 kbit/s offered: twice the cap
        delays = [r - s for _i, s, r in rows if r is not None]
        self.assertAlmostEqual(len(dropped) / 2000, 0.5, delta=0.03)
        self.assertLessEqual(max(delays), 0.300 + 0.020 + 1e-9)        # queue limit + one packet
        self.assertGreater(statistics.median(delays[200:]), 0.25)       # bufferbloat: delayed before dropped
        sent_bits = 250 * 8 * (2000 - len(dropped))
        span = max(r for _i, _s, r in rows if r is not None) - 100.0
        self.assertAlmostEqual(sent_bits / span / 1000, 100, delta=5)  # throughput = the cap

    def test_competing_stream_loads_the_cap(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        quiet = LinkImpairment(rate_kbps=2000, queue_ms=500, clock=clock)
        rows_q, _ = drive(quiet, clock, 1500, 0.04, size=60)
        clock = Clock()
        loaded = LinkImpairment(rate_kbps=2000, queue_ms=500, competing_kbps=1800, competing_fps=25, clock=clock)
        rows_l, dropped = drive(loaded, clock, 1500, 0.04, size=60)
        d_quiet = sorted(r - s for _i, s, r in rows_q)
        d_loaded = sorted(r - s for _i, s, r in rows_l if r is not None)
        self.assertLess(d_quiet[-1], 0.001)
        # a 9 kB "video frame" every 40 ms takes 36 ms of a 2 Mbit/s link: our packets wait behind it
        self.assertGreater(d_loaded[int(0.95 * len(d_loaded))], 0.020)
        self.assertGreater(loaded.competing_bytes, 0.9 * 1800 * 1000 / 8 * 60)
        self.assertFalse(dropped)                                       # 1.8 of 2 Mbit/s: no overflow yet


class SlowDelayTest(WatchdogTestCase):
    def test_in_order_slowly_varying_delay(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(delay_ms=375, jitter_ms=225, jitter_tau_s=1.0, in_order=True, seed=4, clock=clock)
        rows, _dropped = drive(imp, clock, 15000, 0.04)
        releases = [r for _i, _s, r in rows]
        self.assertEqual(releases, sorted(releases))                    # never reordered
        delays = [r - s for _i, s, r in rows]
        self.assertGreaterEqual(min(delays), 0.150 - 1e-9)
        self.assertLessEqual(max(delays), 0.600 + 0.040 + 1e-9)          # in order: at most one spacing late
        self.assertGreater(statistics.pstdev(delays), 0.06)              # it does vary over 150..600
        lag1 = statistics.correlation(delays[:-1], delays[1:])
        self.assertGreater(lag1, 0.9)                                    # slowly: neighbours alike


class ProfilesTest(WatchdogTestCase):
    def test_old_profiles_unchanged_and_new_ones_present(self):
        from tools.link_impairment import PROFILES
        self.assertEqual({k: PROFILES['mid'][k] for k in ('delay_ms', 'jitter_ms', 'loss')},
                         {'delay_ms': 150.0, 'jitter_ms': 50.0, 'loss': 0.02})
        self.assertEqual({k: PROFILES['bad'][k] for k in ('delay_ms', 'jitter_ms', 'loss')},
                         {'delay_ms': 400.0, 'jitter_ms': 150.0, 'loss': 0.10})
        lte = PROFILES['lte_weak']
        self.assertEqual((lte['delay_ms'] - lte['jitter_ms'], lte['delay_ms'] + lte['jitter_ms']), (150.0, 600.0))
        self.assertGreater(lte['burst_loss'], 0)
        self.assertEqual(lte['outage_every'], 60.0)
        video = PROFILES['video_full']
        self.assertEqual((video['rate_kbps'], video['competing_kbps']), (2000.0, 1800.0))

    def test_profile_option_on_relay_and_fake_robot(self):
        from tools import fake_robot
        from tools.sim import lossy_relay
        for parse in (lossy_relay.parse_args, fake_robot.parse_args):
            args = parse(['--profile', 'video_full'])
            self.assertEqual((args.rate_kbps, args.competing_kbps), (2000.0, 1800.0))
            args = parse(['--profile', 'lte_weak', '--seed', '2'])
            self.assertEqual(args.outage_every, 60.0)

    def test_pair_applies_the_cap_both_ways_and_the_video_downlink_only(self):
        from tools.link_impairment import add_impairment_arguments, impairment_pair, parse_impairment_args
        parser = argparse.ArgumentParser()
        add_impairment_arguments(parser)
        args = parse_impairment_args(parser, ['--profile', 'video_full', '--queue-ms', '300'])
        self.assertEqual(args.queue_ms, 300.0)                         # an explicit option wins over the profile
        up, down = impairment_pair(args)
        self.assertEqual((up.rate_kbps, down.rate_kbps), (2000.0, 2000.0))
        self.assertEqual((up.competing_kbps, down.competing_kbps), (0.0, 1800.0))

    def test_documented(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'docs', 'robot_sim.md'), encoding='utf-8') as fh:
            text = fh.read()
        for needle in ('lte_weak', 'video_full', 'Gilbert', '--burst-len', '--outage-every', '--reorder-p',
                       '--rate-kbps', '--queue-ms', '--competing-kbps', '--jitter-tau-s', '--in-order'):
            self.assertIn(needle, text)
