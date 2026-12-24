"""S12 N2: the Starlink link model (tools/sim/link_model.py) and its trace playback in tools/link_impairment.py."""
import argparse
import os
import tempfile
import time

from tests import WatchdogTestCase

SEGMENTS = [(0.0, 2.0, 100.0, 0.0, 'normal'), (2.0, 1.0, 100.0, 1.0, 'outage_both'),
            (3.0, 1.0, 300.0, 0.0, 'spike'), (4.0, 1.0, 100.0, 1.0, 'outage_no_failsafe'),
            (5.0, 5.0, 100.0, 0.5, 'burst')]


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class TraceScheduleTests(WatchdogTestCase):
    def test_delay_loss_and_cuts_follow_the_trace_and_loop(self):
        from tools.sim.link_model import TraceSchedule
        down, up = TraceSchedule(SEGMENTS, 'down'), TraceSchedule(SEGMENTS, 'up')
        self.assertAlmostEqual(down.delay_at(0.5), 0.05)
        self.assertAlmostEqual(down.delay_at(3.5), 0.15)                 # RTT / 2
        self.assertEqual(down.loss_at(6.0), 0.5)
        self.assertTrue(down.cut_at(2.5) and up.cut_at(2.5))             # both ways
        self.assertTrue(down.cut_at(4.5))
        self.assertFalse(up.cut_at(4.5))                                  # no Radio Failsafe: the uplink held
        self.assertFalse(down.cut_at(1.9))
        self.assertTrue(down.cut_at(12.5))                                # loops every 10 s
        self.assertTrue(down.cut_between(1.5, 2.1))
        self.assertFalse(down.cut_between(0.0, 1.9))
        self.assertTrue(down.cut_between(9.5, 12.2))                      # across the loop


class TracePlaybackTests(WatchdogTestCase):
    def test_a_packet_sent_in_a_cut_is_lost_one_sent_before_arrives(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(trace=SEGMENTS, clock=clock, start_time=0.0, seed=1)
        clock.t = 1.95
        self.assertTrue(imp.submit(b'x' * 40))           # sent before the cut: in flight, still arrives
        clock.t = 2.5
        self.assertFalse(imp.submit(b'y' * 40))
        clock.t = 2.2
        self.assertEqual(imp.pop_due(), [b'x' * 40])     # at 1.95 + 0.05 s
        clock.t = 3.5
        imp.submit(b'z')
        clock.t = 3.64
        self.assertEqual(imp.pop_due(), [])
        clock.t = 3.66
        self.assertEqual(imp.pop_due(), [b'z'])          # a spike: RTT 300 ms -> 150 ms one way

    def test_the_tcp_model_resends_after_the_cut(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(trace=SEGMENTS[:3], clock=clock, start_time=0.0, seed=1, reliable=True)
        clock.t = 2.2
        self.assertTrue(imp.submit(b'x'))                # nothing lost: it waits for the link
        self.assertGreater(imp.next_due(), 3.0)


class ProfileTests(WatchdogTestCase):
    def test_every_proxy_takes_the_starlink_profiles_and_field_starlink_is_unchanged(self):
        from tools.link_impairment import PROFILES, add_impairment_arguments, impairment_pair, parse_impairment_args
        self.assertEqual(PROFILES['field-starlink'], dict(
            delay_ms=65.0, jitter_ms=75.0, jitter_tau_s=1.0, in_order=True,
            loss_phases=((0.05, 20.0, 40.0), (0.18, 20.0, 40.0)), outage_every_min=60.0, outage_every_max=120.0,
            outage_min=0.7, outage_max=1.7, spike_every_s=15.0, spike_ms=(100.0, 300.0), spike_len_s=0.5))
        for profile in ('starlink-replay', 'starlink-fit', 'starlink-stress'):
            parser = argparse.ArgumentParser()
            add_impairment_arguments(parser)
            args = parse_impairment_args(parser, ['--profile', profile, '--seed', '4'])
            self.assertTrue(args.trace)
            self.assertEqual(args.trace_seed, 4)
            up, down = impairment_pair(args)
            self.assertTrue(up.active and down.active)

    def test_two_programs_with_one_trace_start_see_the_same_outages(self):
        from tools.link_impairment import impairment_namespace, impairment_pair
        start = time.time()
        first = impairment_pair(impairment_namespace('starlink-stress', trace_start=start))[1]
        time.sleep(0.3)
        second_args = impairment_namespace('starlink-stress', trace_start=start, seed=7)
        second_args.seed = 7 * 1000 + 2                  # an RTSP session's own seed: the trace stays the same
        second = impairment_pair(second_args)[1]
        self.assertAlmostEqual(first._t0, second._t0, delta=0.01)
        now = time.perf_counter()
        for k in range(240):
            t = now + k * 0.5
            self.assertEqual(first.cut(t), second.cut(t))

    def test_the_fit_has_the_measured_long_outages_and_depends_on_the_seed_only(self):
        from tools.sim import link_model
        a, b, c = link_model.fit_trace(1), link_model.fit_trace(1), link_model.fit_trace(2)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertAlmostEqual(sum(s[1] for s in a), link_model.FIT_LENGTH_S, delta=0.01)
        longs = [s[1] for s in a if s[4] == 'outage_both' and s[1] >= link_model.LONG_S]
        self.assertEqual(len(longs), round(link_model.FIT_LENGTH_S / link_model.LONG_EVERY_S))
        self.assertTrue(set(longs) <= set(link_model.LONG_OUTAGES_S))

    def test_the_stress_trace_is_120_s_with_outages_of_1_3_6_14_s(self):
        from tools.sim import link_model
        segments = link_model.stress_trace()
        self.assertAlmostEqual(sum(s[1] for s in segments), 120.0, delta=0.01)
        self.assertEqual([s[1] for s in segments if s[4].startswith('outage') and s[1] >= 0.7], [1.0, 3.0, 6.0, 14.0])
        self.assertIn('high_loss', {s[4] for s in segments})
        self.assertGreater(max(s[2] for s in segments), 300.0)          # a real delay spike
        saved = link_model.read_trace(link_model.TRACES / 'stress_120s.csv')
        self.assertEqual(len(saved), len(segments))
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'stress.csv')
            link_model.write_trace(path, segments)
            self.assertEqual(link_model.read_trace(path), saved)

    def test_replay_through_simulated_mavlink_gives_the_rides_numbers(self):
        from tools.sim import fit_link, link_model
        trace = link_model.load_trace(link_model.REPLAY)
        real = fit_link.silences(link_model._rows_from_trace(trace))
        sim = fit_link.silences(link_model.simulate_record('starlink-replay', 120.0, 1))
        pairs = link_model.match_silences([x for x in real if x[0] < 118.0], sim)
        self.assertEqual(pairs['matched'], pairs['real'])
        self.assertLess(pairs['diff_p50'], 0.1)


class HeavyAndRecoveryTraceTests(WatchdogTestCase):
    """S12 N4: starlink-heavy (the user's «60 % and more») and starlink-recovery (5 outages of each length)."""

    def test_the_heavy_trace_has_bursts_of_30_to_80_percent_and_a_20_s_phase_at_60(self):
        from tools.sim.link_model import load_trace
        segs = load_trace('heavy', 1)
        self.assertAlmostEqual(segs[-1][0] + segs[-1][1], 120.0, places=3)
        heavy = [(t, d, loss) for t, d, _rtt, loss, _e in segs if loss >= 0.3]
        self.assertEqual({loss for _t, _d, loss in heavy} - {0.3, 0.45, 0.6, 0.8}, set())
        self.assertIn((60.0, 20.0, 0.6), [(round(t, 3), round(d, 3), loss) for t, d, loss in heavy])
        bursts = [(t, d) for t, d, _loss in heavy if d < 10]
        self.assertGreaterEqual(len(bursts), 4)
        self.assertTrue(all(1.0 <= d <= 5.0 for _t, d in bursts))
        self.assertTrue(all(0.04 <= loss <= 0.06 for _t, _d, _r, loss, _e in segs if loss < 0.3))
        self.assertFalse([s for s in segs if s[4].startswith('outage')])

    def test_the_recovery_trace_has_5_outages_of_each_length(self):
        from tools.sim.link_model import load_trace
        segs = load_trace('recovery', 1)
        lengths = sorted(round(d) for _t, d, _r, _l, e in segs if e == 'outage_both')
        self.assertEqual(lengths, [1] * 5 + [3] * 5 + [6] * 5 + [14] * 5)
        self.assertNotEqual(load_trace('recovery', 1), load_trace('recovery', 2))

    def test_loss_scale_scales_the_trace_loss_and_keeps_the_cuts(self):
        from tools.link_impairment import LinkImpairment
        trace = [(0.0, 10.0, 100.0, 0.30, 'high_loss'), (10.0, 1.0, 100.0, 1.0, 'outage_both')]
        for scale, expected in ((1.0, 0.30), (1 / 3, 0.10)):
            with self.subTest(scale=scale):
                clock = Clock()
                imp = LinkImpairment(trace=trace, clock=clock, start_time=0.0, seed=3, loss_scale=scale)
                for n in range(5000):
                    clock.t = n * 0.002
                    imp.submit(b'x', clock.t)
                self.assertAlmostEqual(imp.measured_loss, expected, delta=0.02)
                clock.t = 10.5
                self.assertFalse(imp.submit(b'x', clock.t))             # a cut stays a cut

    def test_the_new_profiles_parse(self):
        from tools.link_impairment import add_impairment_arguments, parse_impairment_args
        for profile in ('starlink-heavy', 'starlink-recovery'):
            parser = argparse.ArgumentParser()
            add_impairment_arguments(parser)
            args = parse_impairment_args(parser, ['--profile', profile, '--loss-scale', '0.33'])
            self.assertTrue(args.trace)
            self.assertEqual(args.loss_scale, 0.33)


class NewRideJoinsTheFitTests(WatchdogTestCase):
    """S12 F: a reduced ride written into the traces folder (fit_link --trace) joins starlink-fit by itself."""

    def test_today_the_fit_takes_the_two_rides_of_2026_12_15_and_the_measured_long_outages(self):
        from tools.sim import link_model
        self.assertEqual(link_model.fit_sources(link_model.TRACES), ('ride_2026-12-15b', 'ride_2026-12-15c'))
        lengths, every_s = link_model.long_outages(link_model.TRACES, link_model.FIT_SOURCES)
        self.assertEqual(lengths, link_model.LONG_OUTAGES_S)
        self.assertAlmostEqual(every_s, 2907.0 / 16)

    def test_a_new_ride_adds_its_blocks_and_its_long_outages(self):
        import shutil
        import tempfile
        from pathlib import Path
        from tools.sim import link_model
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        for name in ('ride_2026-12-15b', 'ride_2026-12-15c', 'ride_2026-12-20b'):
            shutil.copy(link_model.TRACES / (name + '.csv'), folder)
        new = folder / 'ride_2027-01-05a.csv'
        new.write_text('t_s,dur_s,rtt_ms,loss,episode\n0,100,80,0.05,\n100,7.5,80,1,outage_both\n'
                       '107.5,92.5,80,0.05,\n', encoding='utf-8')
        sources = link_model.fit_sources(folder)
        self.assertEqual(sources, ('ride_2026-12-15b', 'ride_2026-12-15c', 'ride_2027-01-05a'))
        lengths, every_s = link_model.long_outages(folder, sources)
        self.assertEqual(lengths, link_model.LONG_OUTAGES_S + (7.5,))
        self.assertAlmostEqual(every_s, (2907.0 + 200.0) / 17)
