"""S12 N4: TCP with congestion control over a modelled link (tools/sim/tcp_model.py).

The old TCP model (link_impairment `reliable`) has no congestion window: it carried 20 Mbit/s at 10 % loss. TcpFlow
carries about what a real TCP does (Mathis: 1.22 x MSS / (RTT x sqrt(loss))), keeps a limited send buffer with back
pressure, and a connect whose SYN is lost in a cut is repeated after 1, 3, 7 and 15 s."""
import math

from tests import WatchdogTestCase

RTT_S = 0.130


def mathis_kbps(loss, mss, rtt_s=RTT_S):
    return 1.22 * mss * 8 / (rtt_s * math.sqrt(loss)) / 1000.0


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def bulk_kbps(loss, seconds=150.0, seed=1, warmup_s=10.0):
    """An always-full sender for `seconds` of model time; kbit/s delivered after the warm-up."""
    from tools.link_impairment import LinkImpairment
    from tools.sim.tcp_model import MSS, TcpFlow
    clock = Clock()
    fwd = LinkImpairment(delay_ms=RTT_S * 500, loss=loss, seed=seed, clock=clock, start_time=0.0)
    rev = LinkImpairment(delay_ms=RTT_S * 500, loss=loss, seed=seed + 100, clock=clock, start_time=0.0)
    flow = TcpFlow(fwd, rev, clock=clock)
    delivered = 0
    step = 0.002
    while clock.t < seconds:
        while flow.room() >= MSS:
            flow.submit(b'x' * MSS, clock.t)
        for item in flow.pop_due(clock.t):
            if clock.t >= warmup_s:
                delivered += len(item)
        clock.t += step
    return delivered * 8 / (seconds - warmup_s) / 1000.0, flow


class BulkThroughputTests(WatchdogTestCase):
    def test_bulk_transfer_follows_the_loss_formula(self):
        from tools.sim.tcp_model import MSS
        for loss in (0.02, 0.05, 0.10, 0.18):
            with self.subTest(loss=loss):
                kbps, flow = bulk_kbps(loss)
                expected = mathis_kbps(loss, MSS)
                self.assertLess(abs(kbps / expected - 1.0), 0.35,
                                '{:.0f} kbit/s vs {:.0f} by the formula'.format(kbps, expected))
                self.assertGreater(flow.retransmitted, 0)

    def test_a_clean_link_is_not_limited_by_loss(self):
        kbps, flow = bulk_kbps(0.0, seconds=20.0, warmup_s=5.0)
        self.assertGreater(kbps, 3000.0)                  # the send buffer per RTT: 64 kB / 130 ms ~ 4 Mbit/s
        self.assertEqual(flow.retransmitted, 0)


class BackPressureTests(WatchdogTestCase):
    def test_a_stream_too_big_fills_the_send_buffer_and_stays_bounded(self):
        from tools.link_impairment import LinkImpairment
        from tools.sim.tcp_model import SNDBUF, TcpFlow
        clock = Clock()
        fwd = LinkImpairment(delay_ms=65, loss=0.10, seed=3, clock=clock, start_time=0.0)
        rev = LinkImpairment(delay_ms=65, loss=0.10, seed=4, clock=clock, start_time=0.0)
        flow = TcpFlow(fwd, rev, clock=clock)
        refused = offered = 0
        ages = []
        sent_at = {}
        n = 0
        while clock.t < 60.0:                              # 1.2 Mbit/s offered in 1200-byte packets
            if flow.room() >= 1200:
                sent_at[n] = clock.t
                flow.submit(n.to_bytes(4, 'big') + b'v' * 1196, clock.t)
                n += 1
            else:
                refused += 1                               # the camera's side drops it
            offered += 1
            for item in flow.pop_due(clock.t):
                ages.append(clock.t - sent_at[int.from_bytes(item[:4], 'big')])
            clock.t += 0.008
        self.assertGreater(refused / offered, 0.4)
        self.assertLess(flow.room(), 1200 * 4)              # full most of the time
        # a full 64 kB buffer at ~330 kbit/s is ~1.6 s old; never the minutes of an unlimited queue
        self.assertLess(max(ages[len(ages) // 2:]), SNDBUF * 8 / 200e3 + 3.0)

    def test_delivery_is_in_order_and_complete_after_an_outage(self):
        from tools.link_impairment import LinkImpairment
        from tools.sim.tcp_model import TcpFlow
        clock = Clock()
        cut = [(5.0, 6.0)]
        fwd = LinkImpairment(delay_ms=65, loss=0.05, seed=5, clock=clock, start_time=0.0, outages=cut)
        rev = LinkImpairment(delay_ms=65, loss=0.05, seed=6, clock=clock, start_time=0.0, outages=cut)
        flow = TcpFlow(fwd, rev, clock=clock)
        got, first_after = [], None
        for n in range(20 * 50):                           # 50 small messages a second for 20 s
            clock.t = n / 50.0
            flow.submit(n.to_bytes(4, 'big') + b'm' * 30, clock.t)
            for item in flow.pop_due(clock.t):
                got.append(int.from_bytes(item[:4], 'big'))
                if first_after is None and clock.t > 11.0:
                    first_after = clock.t
        while clock.t < 60.0 and len(got) < 1000:
            clock.t += 0.01
            got += [int.from_bytes(x[:4], 'big') for x in flow.pop_due(clock.t)]
        self.assertEqual(got, list(range(1000)))
        self.assertGreater(flow.timeouts, 2)               # the resend timer doubled during the cut
        self.assertIsNotNone(first_after)
        self.assertGreater(first_after - 11.0, 0.2)        # an old connection resumes late, after its next timer


class ConnectTests(WatchdogTestCase):
    def test_a_syn_lost_in_a_cut_is_repeated_after_1_3_7_15_s(self):
        from tools.link_impairment import LinkImpairment
        from tools.sim.tcp_model import connect_delay
        for cut_s, ok_after in ((0.5, 1.0), (2.0, 3.0), (5.0, 7.0), (10.0, 15.0)):
            with self.subTest(cut_s=cut_s):
                up = LinkImpairment(delay_ms=60, outages=[(0.0, cut_s)], start_time=0.0, clock=lambda: 0.0)
                down = LinkImpairment(delay_ms=60, outages=[(0.0, cut_s)], start_time=0.0, clock=lambda: 0.0)
                delay = connect_delay(up, down, 0.0)
                self.assertAlmostEqual(delay, ok_after + 0.120, delta=0.01)

    def test_a_long_cut_gives_up(self):
        from tools.link_impairment import LinkImpairment
        from tools.sim.tcp_model import CONNECT_GIVE_UP_S, connect_delay
        up = LinkImpairment(delay_ms=60, outages=[(0.0, 40.0)], start_time=0.0, clock=lambda: 0.0)
        down = LinkImpairment(delay_ms=60, outages=[(0.0, 40.0)], start_time=0.0, clock=lambda: 0.0)
        self.assertIsNone(connect_delay(up, down, 0.0))
        self.assertEqual(CONNECT_GIVE_UP_S, 31.0)

    def test_a_clean_link_connects_in_one_round_trip(self):
        from tools.link_impairment import LinkImpairment
        from tools.sim.tcp_model import connect_delay
        up = LinkImpairment(delay_ms=60, start_time=0.0, clock=lambda: 0.0)
        down = LinkImpairment(delay_ms=60, start_time=0.0, clock=lambda: 0.0)
        self.assertAlmostEqual(connect_delay(up, down, 0.0), 0.120, delta=0.001)


class ProfilesTests(WatchdogTestCase):
    def test_only_the_new_starlink_profiles_get_the_congestion_model(self):
        from tools.link_impairment import LinkImpairment, impairment_namespace, impairment_pair
        from tools.sim.tcp_model import TcpFlow
        for profile in ('starlink-replay', 'starlink-fit', 'starlink-stress'):
            up, down = impairment_pair(impairment_namespace(profile, reliable=True))
            self.assertIsInstance(up, TcpFlow, profile)
            self.assertIsInstance(down, TcpFlow, profile)
        for profile in ('field-starlink', 'lte-bad', 'relay-tcp-like', None):
            up, down = impairment_pair(impairment_namespace(profile, reliable=True))
            self.assertIsInstance(down, LinkImpairment, profile)
            self.assertTrue(down.reliable)
        up, down = impairment_pair(impairment_namespace('starlink-replay'))
        self.assertIsInstance(down, LinkImpairment)                  # datagrams: unchanged


class RelayConnectTests(WatchdogTestCase):
    def test_a_connect_in_a_cut_waits_for_the_syn_try_after_it(self):
        """lossy_relay, a Starlink profile: the link is cut for the first 4 s; the PC's SYN tries at 0, 1 and 3 s are
        lost, the one at 7 s would get through (Windows loopback cannot hold a real SYN: the relay holds the accepted
        connection). The program's own reconnect after 5 s of silence may win; either way not before the cut ends."""
        import os
        import tempfile
        import threading
        import time
        from robot.link import LinkState, MavLink
        from robot.settings import LinkSettings
        from tests.robot_helpers import start_robot
        from tools.sim import lossy_relay
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'cut.csv')
        with open(path, 'w', encoding='utf-8', newline='') as f:
            f.write('t_s,dur_s,rtt_ms,loss,episode\n0.000,4.000,,1.000,outage_both\n4.000,600.000,120,0.000,normal\n')
        robot = start_robot()
        self.addCleanup(robot.stop)
        args = lossy_relay.parse_args(['--listen', 'tcp:127.0.0.1:0', '--target', 'udp:127.0.0.1:{}'.format(robot.port),
                                       '--quiet', '--profile', 'starlink-replay', '--trace', path,
                                       '--trace-start', str(time.time())])
        relay = lossy_relay.LossyRelay(args)
        thread = threading.Thread(target=relay.run, daemon=True)
        thread.start()
        self.addCleanup(relay.close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(relay.stop)
        t0 = time.perf_counter()
        link = MavLink(LinkSettings(transport='tcp_client', host='127.0.0.1', port=relay.port)).start()
        self.addCleanup(link.close)
        while link.state != LinkState.CONNECTED and time.perf_counter() - t0 < 15:
            time.sleep(0.02)
        took = time.perf_counter() - t0
        self.assertEqual(link.state, LinkState.CONNECTED)
        self.assertGreater(took, 4.0)
        self.assertLess(took, 9.5)
        self.assertGreaterEqual(relay.stats['slow_connects'], 1)
