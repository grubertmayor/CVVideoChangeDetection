"""S12 N3: tools/sim/link_bench.py: the numbers of one cell from the frame timeline, the command events and the
trace's outages (no bench processes here)."""
from tests import WatchdogTestCase


class LinkBenchNumbersTests(WatchdogTestCase):
    def test_outages_come_from_the_trace_on_the_wall_clock_and_loop(self):
        from tools.sim import link_bench, link_model
        start = 1000.0
        down = link_bench.outage_windows('starlink-stress', 1, start, start, start + 240.0)
        lengths = [round(b - a) for a, b in down if b - a >= 0.7]
        self.assertEqual(lengths, [1, 3, 6, 14, 1, 3, 6, 14])          # the 120-s trace twice
        self.assertAlmostEqual(down[0][0], start + 10.0, delta=0.01)
        self.assertEqual(link_bench.outage_windows('lte-bad', 1, start, start, start + 60.0), [])
        self.assertTrue(set(link_model.OUTAGES))

    def test_video_recovery_is_the_first_new_clean_frame_after_the_link_is_back(self):
        from tools.sim import link_bench
        outages = [(10.0, 13.0)]
        frames = [(9.9, 150.0, 0),            # before
                  (13.2, 3400.0, 0),          # shown after, but taken at 9.8 s: an old frame, not a recovery
                  (13.5, 300.0, 1),           # new but damaged
                  (13.8, 200.0, 0)]           # taken at 13.6 s: the recovery
        rec = link_bench.video_recovery(frames, outages)
        self.assertEqual(rec, {'3': [0.8]})

    def test_a_reopen_far_from_any_outage_is_needless(self):
        from tools.sim import link_bench
        outages = [(10.0, 13.0)]
        self.assertEqual(link_bench.needless([12.0, 16.0, 40.0], outages), 1)

    def test_control_recovery_connected_and_false_lost(self):
        from tools.sim import link_bench
        up = down = [(10.0, 16.0)]
        events = {'applied': [9.9, 16.3, 16.34], 'states': [(12.5, 'DEGRADED'), (13.0, 'LOST'), (16.4, 'CONNECTED'),
                                                             (30.0, 'LOST'), (30.5, 'CONNECTED')]}
        rec, connected, false_lost = link_bench.control_numbers(events, up, down)
        self.assertEqual(rec, {'6': [0.3]})
        self.assertEqual(connected, {'6': [0.4]})
        self.assertEqual(false_lost, 1)                     # LOST at 30 s without 3 s of cut

    def test_summary_and_table_row(self):
        from tools.sim import link_bench
        cell = {'label': 'weak · starlink-stress · pyav-udp', 'seconds': 120.0}
        video = {'frames': {'delay_p50_ms': 180.0, 'delay_p95_ms': 400.0, 'frozen_s': 20.0, 'longest_freeze_s': 14.5,
                            'smeared': 3, 'frames': 1500}, 'reopens': 2}
        timeline = {'frames': [(13.8, 200.0, 0)], 'reopens': [12.0]}
        control = {'age_p50_s': 0.07, 'age_p95_s': 0.2, 'freeze_max_s': 3.1, 'traffic_up_bytes_per_s': 1000.0,
                   'traffic_down_bytes_per_s': 2000.0,
                   'events': {'applied': [16.3], 'states': [(16.4, 'CONNECTED')], 'connects': 1}}
        row = link_bench.summarise(cell, video, timeline, control, {'udp down bytes': 4_500_000, '_seconds': 120},
                                   [(10.0, 13.0)], [(10.0, 13.0)], True)
        self.assertEqual(row['video_recovery']['3']['p50'], 0.8)
        self.assertEqual(row['video_needless_reopens'], 0)
        self.assertEqual(row['command_age_p95_ms'], 200.0)
        self.assertEqual(row['video_down_kbps'], 300.0)
        self.assertEqual(row['control_up_bps'], 8.0)
        text = link_bench.table([row])
        self.assertIn('180/400', text)
        self.assertIn('0.8', text)

    def test_every_trace_profile_is_a_trace_link_and_recovery_shows_median_and_worst(self):
        from tools.sim import link_bench
        for link in ('starlink-heavy', 'starlink-recovery', 'starlink-stress'):
            self.assertIn(link, link_bench.TRACE_LINKS)
        start = 0.0
        down = link_bench.outage_windows('starlink-recovery', 1, start, start, start + 520.0)
        self.assertEqual(len([1 for a, b in down if b - a >= 0.7]), 20)
        row = {'label': 'x', 'video_recovery': {'1': {'n': 5, 'p50': 0.6, 'p95': 2.0, 'max': 2.4}}}
        self.assertIn('0.6 (2.4)', link_bench.table([row]))

    def test_the_video_loss_scale_goes_to_the_video_proxy_only(self):
        from tools.sim import link_bench
        args = link_bench.parse_args(['--video-loss-scale', '0.33'])
        self.assertEqual(args.video_loss_scale, 0.33)
        self.assertEqual(link_bench.video_impair_args(args, ['--profile', 'starlink-fit']),
                         ['--profile', 'starlink-fit', '--loss-scale', '0.33'])
        self.assertEqual(link_bench.video_impair_args(link_bench.parse_args([]), ['--profile', 'starlink-fit']),
                         ['--profile', 'starlink-fit'])


class PortGuardTests(WatchdogTestCase):
    def test_a_taken_proxy_port_is_found(self):
        import socket
        from tools.sim import link_bench
        held = socket.socket()
        held.bind(('127.0.0.1', 0))
        held.listen(1)
        self.addCleanup(held.close)
        self.assertFalse(link_bench.port_free(held.getsockname()[1], wait_s=0.2))
        free = socket.socket()
        free.bind(('127.0.0.1', 0))
        port = free.getsockname()[1]
        free.close()
        self.assertTrue(link_bench.port_free(port, wait_s=0.2))
