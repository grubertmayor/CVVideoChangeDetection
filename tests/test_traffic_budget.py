"""S6.5: traffic budget and weak-link options: the relay counts bytes; command_age runs at another control rate,
without TIMESYNC, with our telemetry streams, and measures the telemetry staleness."""
from tests import WatchdogTestCase


class OptionsTest(WatchdogTestCase):
    def test_command_age_options(self):
        from tools.sim import command_age
        a = command_age.parse_args(['--rate-hz', '15', '--timesync-s', '0', '--telemetry', '--attitude-hz', '5'])
        self.assertEqual((a.rate_hz, a.timesync_s, a.telemetry, a.attitude_hz), (15.0, 0.0, True, 5.0))
        a = command_age.parse_args([])
        self.assertEqual((a.rate_hz, a.timesync_s, a.telemetry, a.attitude_hz), (25.0, 2.0, False, 10.0))

    def test_telemetry_staleness(self):
        from tools.sim import command_age
        # ATTITUDE every 100 ms (boot clock); arrivals 50 ms after, one 400 ms late, then a 1 s gap
        samples = [(10.0 + i * 0.1 + 0.05, 1000 + i * 100) for i in range(20)]
        samples[5] = (10.0 + 0.5 + 0.45, 1500)
        samples = samples[:15] + [(10.0 + 2.5 + 0.05, 3500)]
        r = command_age.telemetry_staleness(samples)
        self.assertAlmostEqual(r['telemetry_delay_max_s'], 0.4, places=6)       # above the best (50 ms)
        self.assertAlmostEqual(r['telemetry_delay_p50_s'], 0.0, places=6)
        self.assertAlmostEqual(r['telemetry_gap_max_s'], 2.55 - 1.45, places=6)

    def test_relay_counts_bytes(self):
        import threading
        import time
        from tests.robot_helpers import Gcs, start_robot
        from tools.sim import lossy_relay
        robot = start_robot()
        self.addCleanup(robot.stop)
        relay = lossy_relay.LossyRelay(lossy_relay.parse_args(
            ['--listen', 'udp:127.0.0.1:0', '--target', 'udp:127.0.0.1:{}'.format(robot.port), '--quiet']))
        thread = threading.Thread(target=relay.run, daemon=True)
        thread.start()
        self.addCleanup(relay.close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(relay.stop)
        gcs = Gcs('udpout:127.0.0.1:{}'.format(relay.port))
        self.addCleanup(gcs.close)
        gcs.wait('HEARTBEAT', timeout=5)
        for _ in range(10):
            gcs.manual()
        time.sleep(0.3)
        self.assertGreaterEqual(relay.stats['up_bytes'], 10 * 21)
        self.assertGreater(relay.stats['down_bytes'], 0)


class BudgetDocsTest(WatchdogTestCase):
    def test_documented(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'docs', 'robot_sim.md'), encoding='utf-8') as fh:
            sim = fh.read()
        self.assertIn('### Traffic budget on a weak link (S6.5)', sim)
        self.assertIn('no `weak_link_preset`', sim)
        self.assertIn('DSCP', sim)
