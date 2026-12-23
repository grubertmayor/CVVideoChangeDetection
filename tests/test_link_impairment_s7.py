"""tools/link_impairment.py, S7 N0: loss phases, delay spikes, outages at an interval, a small path MTU, and
the field-starlink / lte-bad / relay-tcp-like profiles."""
from tests import WatchdogTestCase


class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def run(imp, clock, seconds, rate_hz=200, size=None):
    """Submit one item per tick; per-second lists of (submitted ok)."""
    results = []
    t0 = clock.t
    for step in range(int(seconds * rate_hz)):
        clock.t = t0 + step / rate_hz
        results.append((clock.t - t0, imp.submit(step, size=size)))
    return results


class LossPhasesTest(WatchdogTestCase):
    def test_loss_alternates_between_phases_of_the_given_lengths(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(loss_phases=((0.05, 20.0, 40.0), (0.18, 20.0, 40.0)), seed=3, clock=clock)
        results = run(imp, clock, 240)
        schedule = imp.phase_schedule(240.0)
        self.assertGreaterEqual(len(schedule), 6)
        for start, end, loss in schedule:
            self.assertTrue(20.0 <= end - start <= 40.0 or end >= 240.0, (start, end))
            lost = [not ok for t, ok in results if start + 1 <= t < end - 1]
            if len(lost) > 2000:
                self.assertAlmostEqual(sum(lost) / len(lost), loss, delta=0.03, msg=(start, end, loss))
        self.assertEqual([loss for _s, _e, loss in schedule[:4]], [0.05, 0.18, 0.05, 0.18])

    def test_same_seed_same_drops(self):
        from tools.link_impairment import LinkImpairment
        out = []
        for _ in range(2):
            clock = Clock()
            imp = LinkImpairment(loss_phases=((0.05, 20.0, 40.0), (0.18, 20.0, 40.0)), seed=9, clock=clock)
            out.append([ok for _t, ok in run(imp, clock, 30, rate_hz=50)])
        self.assertEqual(out[0], out[1])


class SpikeTest(WatchdogTestCase):
    def test_a_delay_spike_every_period(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(delay_ms=50.0, spike_every_s=15.0, spike_ms=(100.0, 300.0), spike_len_s=0.5,
                             seed=1, clock=clock)
        delays = []
        for step in range(60 * 100):
            clock.t = 100.0 + step / 100.0
            imp.submit(step)
            delays.append((clock.t - 100.0, imp._queue[-1][0] - clock.t if imp._queue else None))
            imp._queue.clear()
        spiky = [t for t, d in delays if d is not None and d > 0.12]
        self.assertTrue(spiky)
        windows = sorted({int(t // 15) for t in spiky})
        self.assertEqual(windows, [0, 1, 2, 3])                     # one spike in every 15 s
        for t, d in delays:
            self.assertLessEqual(d, 0.05 + 0.3 + 1e-9)


class OutageIntervalTest(WatchdogTestCase):
    def test_outages_at_a_uniform_interval(self):
        from tools.link_impairment import interval_outages
        outages = interval_outages(seed=4, every_min_s=60.0, every_max_s=120.0, min_s=0.7, max_s=1.7,
                                   horizon_s=3600.0)
        self.assertGreater(len(outages), 25)
        previous_end = 0.0
        for start, duration in outages:
            self.assertGreaterEqual(start - previous_end, 60.0 - 1e-6)
            self.assertLessEqual(start - previous_end, 120.0 + 1e-6)
            self.assertTrue(0.7 <= duration <= 1.7)
            previous_end = start + duration


class MtuTest(WatchdogTestCase):
    def test_drop_mode_loses_every_packet_above_the_mtu(self):
        from tools.link_impairment import LinkImpairment
        imp = LinkImpairment(mtu_bytes=1280, mtu_mode='drop')
        self.assertTrue(imp.submit(b'x' * 1280))
        self.assertFalse(imp.submit(b'x' * 1281))
        self.assertEqual(imp.mtu_dropped, 1)

    def test_fragment_mode_multiplies_the_loss_chance(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        small = LinkImpairment(loss=0.1, mtu_bytes=500, mtu_mode='fragment', seed=2, clock=clock)
        big = LinkImpairment(loss=0.1, mtu_bytes=500, mtu_mode='fragment', seed=2, clock=clock)
        lost_small = sum(not small.submit(b'x' * 400) for _ in range(20000)) / 20000
        lost_big = sum(not big.submit(b'x' * 1400) for _ in range(20000)) / 20000   # 3 fragments
        self.assertAlmostEqual(lost_small, 0.1, delta=0.01)
        self.assertAlmostEqual(lost_big, 1 - 0.9 ** 3, delta=0.015)

    def test_tcp_model_black_hole_stalls_then_falls_back_to_small_segments(self):
        """A TCP segment above the path MTU never gets through (PMTU black hole) until the sender, after
        MTU_BLACKHOLE_TIMEOUTS retransmission timeouts, sends smaller segments: a long stall at a small RTT."""
        from tools.link_impairment import MTU_BLACKHOLE_TIMEOUTS, LinkImpairment
        clock = Clock()
        imp = LinkImpairment(delay_ms=30.0, reliable=True, mtu_bytes=1280, mtu_mode='drop', clock=clock)
        imp.submit(b'x' * 1460)
        release = imp._queue[0][0] - clock.t
        rto = imp.rto_s
        expected = sum(rto * 2 ** k for k in range(MTU_BLACKHOLE_TIMEOUTS)) + 0.03
        self.assertAlmostEqual(release, expected, delta=0.01)
        self.assertGreater(release, 2.0)
        clock.t += 10.0
        imp.submit(b'x' * 1460)                                      # the sender learnt the smaller size
        self.assertAlmostEqual(imp._queue[-1][0] - clock.t, 0.03, delta=0.005)


class ProfilesTest(WatchdogTestCase):
    def test_s7_profiles_exist_and_build(self):
        from tools.link_impairment import PROFILES, impairment_namespace, impairment_pair
        for name in ('field-starlink', 'lte-bad', 'relay-tcp-like'):
            self.assertIn(name, PROFILES)
            up, down = impairment_pair(impairment_namespace(name))
            self.assertTrue(up.active and down.active, name)
        self.assertEqual(PROFILES['relay-tcp-like'].get('loss', 0.0), 0.0)

    def test_field_starlink_numbers(self):
        """~130 ms RTT (65 ms each way), loss 5 % / 18 % phases of 20-40 s, outages 0.7-1.7 s every 1-2 min,
        100-300 ms spikes every 15 s."""
        from tools.link_impairment import PROFILES
        p = PROFILES['field-starlink']
        self.assertEqual(p['delay_ms'], 65.0)
        self.assertEqual(p['loss_phases'], ((0.05, 20.0, 40.0), (0.18, 20.0, 40.0)))
        self.assertEqual((p['outage_every_min'], p['outage_every_max'], p['outage_min'], p['outage_max']),
                         (60.0, 120.0, 0.7, 1.7))
        self.assertEqual((p['spike_every_s'], p['spike_ms']), (15.0, (100.0, 300.0)))


class ReviewFixesTest(WatchdogTestCase):
    def test_both_directions_share_the_phase_and_spike_schedule(self):
        import argparse
        from tools.link_impairment import IMPAIRMENT_DEFAULTS, PROFILES, impairment_pair
        args = argparse.Namespace(**dict(IMPAIRMENT_DEFAULTS, **PROFILES['field-starlink']))
        up, down = impairment_pair(args)
        self.assertEqual(up._t0, down._t0)
        self.assertEqual(up.phase_schedule(300.0), down.phase_schedule(300.0))
        times = [up._t0 + t / 10 for t in range(600)]
        spikes = [up.spike_extra_s(t) for t in times]
        self.assertTrue(any(spikes))
        self.assertEqual(spikes, [down.spike_extra_s(t) for t in times])

    def test_a_big_segment_during_a_stall_still_meets_the_black_hole(self):
        from tools.link_impairment import LinkImpairment
        link = LinkImpairment(delay_ms=20, reliable=True, mtu_bytes=1280, mtu_mode='drop', seed=1, clock=lambda: 0.0)
        link._stall_until = 5.0                     # an earlier small packet waits for its timeout
        link._reliable_release(1.0, 1400)
        self.assertGreater(link.mtu_dropped, 0)
