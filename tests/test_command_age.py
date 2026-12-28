"""S6.2 / S6.3: stale and reordered commands, UDP vs TCP on a weak link.

- tools/link_impairment.py `reliable=True`: a model of TCP over the impaired link (a lost packet is resent
  after a fast retransmit or a retransmission timeout that doubles, never dropped; delivery in order);
- tools/sim/lossy_relay.py `--listen tcp:PORT`: the client connects over TCP, with that model;
- tools/sim/command_age.py: what command the robot applies and how old it is.
"""
import threading
import time

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def run(imp, clock, times, size=21):
    released = {}

    def release_until(t):
        while imp.next_due() is not None and imp.next_due() <= t:
            clock.t = imp.next_due()
            for item in imp.pop_due(clock.t):
                released[item] = clock.t

    for i, t in enumerate(times):
        release_until(t)
        clock.t = t
        assert imp.submit(i, size=size)
    release_until(float('inf'))
    return released


class ReliableModelTest(WatchdogTestCase):
    def test_nothing_is_lost_and_order_is_kept(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(delay_ms=100, jitter_ms=50, loss=0.2, reliable=True, seed=2, clock=clock)
        times = [i * 0.04 for i in range(5000)]
        released = run(imp, clock, times)
        self.assertEqual(len(released), 5000)
        order = [released[i] for i in range(5000)]
        self.assertEqual(order, sorted(order))
        self.assertEqual(imp.dropped, 0)
        # lost tries are resent (fewer than 0.2 / 0.8 per packet: during a timeout stall the packets behind
        # the oldest one go with its resend)
        self.assertTrue(0.1 < imp.retransmitted / 5000 <= 0.25, imp.retransmitted)
        late = [released[i] - times[i] for i in range(5000)]
        self.assertGreater(max(late), 0.2 + 0.3)        # a resend costs at least a round trip + dup-ACK time

    def test_an_outage_holds_everything_then_a_burst_after_the_backoff(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(delay_ms=50, outages=[(1.0, 2.0)], reliable=True, min_rto_ms=300, clock=clock)
        times = [i * 0.04 for i in range(100)]                       # 0 .. 3.96 s
        released = run(imp, clock, times)
        during = [i for i, t in enumerate(times) if 1.0 <= t < 3.0]
        # the packet in flight at the cut (sent 0.96): tries 0.96, 1.26, 1.86, 3.06 (RTO 300 ms doubling),
        # arrives 3.11; every packet sent during the outage goes with it (one timer per connection)
        self.assertAlmostEqual(released[during[0] - 1], 3.11, delta=0.005)
        self.assertTrue(all(3.1 <= released[i] <= 3.12 for i in during))   # all held, then one burst
        after = [i for i, t in enumerate(times) if t >= 3.0]
        self.assertGreaterEqual(min(released[i] for i in after), released[during[-1]])   # in order
        self.assertEqual(imp.outage_dropped, 0)


class RelayTcpListenTest(WatchdogTestCase):
    def test_tcp_client_through_the_relay(self):
        from robot.link import LinkState, MavLink
        from robot.mavlink_v2 import mavlink
        from robot.settings import LinkSettings
        from tools.sim import lossy_relay
        robot = start_robot()
        self.addCleanup(robot.stop)
        args = lossy_relay.parse_args(['--listen', 'tcp:127.0.0.1:0', '--target',
                                       'udp:127.0.0.1:{}'.format(robot.port), '--quiet', '--delay-ms', '30',
                                       '--loss', '0.1'])
        relay = lossy_relay.LossyRelay(args)
        self.assertTrue(relay.up.reliable and relay.down.reliable)          # TCP to the client: no drops
        thread = threading.Thread(target=relay.run, daemon=True)
        thread.start()
        self.addCleanup(relay.close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(relay.stop)
        link = MavLink(LinkSettings(transport='tcp_client', host='127.0.0.1', port=relay.port)).start()
        self.addCleanup(link.close)
        deadline = time.perf_counter() + 10
        while link.state != LinkState.CONNECTED and time.perf_counter() < deadline:
            time.sleep(0.05)
        self.assertEqual(link.state, LinkState.CONNECTED)
        ack = link.command(mavlink.MAV_CMD_REQUEST_MESSAGE, mavlink.MAVLINK_MSG_ID_SYS_STATUS)
        self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)
        time.sleep(1.0)
        self.assertEqual(link.status().lost, 0)                              # TCP: resent, never lost


class AnalysisTest(WatchdogTestCase):
    def test_code_round_trip(self):
        from tools.sim import command_age
        for k in (0, 1, 399, 400, 12345):
            y = command_age.code(k)
            self.assertNotEqual(y, 0)
            self.assertEqual(command_age.rc_value(y), 1500 + y // 2)
            self.assertEqual(command_age.code_index(command_age.rc_value(y)), k % command_age.CODES)

    def test_stale_overtake_age_freeze_and_burst(self):
        from tools.sim import command_age
        sent = [(k, k * 0.04) for k in range(200)]                    # k, send time
        # applied: k 0..49 after 0.1 s; then 52 arrives before 50 and 51 (51 overtaken, 50 stale after 52);
        # then a 1.5 s gap; then 60..80 in a burst at once
        applied = [(k * 0.04 + 0.1, k) for k in range(50)]
        applied += [(2.06, 52), (2.08, 50), (2.10, 51), (2.14, 53)]
        applied += [(3.64 + 0.001 * i, k) for i, k in enumerate(range(60, 81))]
        r = command_age.analyse(sent, applied, period_s=0.04)
        self.assertEqual(r['stale_applied'], 2)                       # 50 and 51 after 52
        self.assertAlmostEqual(r['stale_applied_s_max'], 0.04, places=6)   # 51 held 2.10 .. 2.14
        self.assertAlmostEqual(r['freeze_max_s'], 1.5, places=6)      # 2.14 .. 3.64
        self.assertEqual(r['bursts'][0]['packets'], 21)
        self.assertAlmostEqual(r['bursts'][0]['first_age_s'], 3.64 - 60 * 0.04, places=6)
        self.assertAlmostEqual(r['delivery_p50_s'], 0.1, places=6)      # per packet: apply - send
        self.assertAlmostEqual(r['age_p50_s'], 0.12, delta=0.02)        # in effect: grows until the next one
        self.assertGreater(r['age_max_s'], 1.5)                       # the frozen command grows old


class TcpSendNeverQueuesControlTest(WatchdogTestCase):
    """S6.2 (b): on TCP a full socket must not cut a packet in half (measured before the fix: 130845 bytes
    delivered = 6230 packets of 21 bytes + 15 bytes of a broken one) and MANUAL_CONTROL is dropped, never
    queued, while the socket would block; other messages are kept and go out once it drains."""

    def test_full_socket(self):
        import socket
        from robot.link import LinkState, MavLink
        from robot.mavlink_v2 import mavlink
        from robot.settings import LinkSettings
        srv = socket.socket()
        srv.bind(('127.0.0.1', 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        conns = []
        threading.Thread(target=lambda: conns.append(srv.accept()[0]), daemon=True).start()
        link = MavLink(LinkSettings(transport='tcp_client', host='127.0.0.1', port=srv.getsockname()[1],
                                    tcp_stale_reconnect_s=0, tcp_side_connect_s=0))
        link.heartbeat_enabled = False
        link.start()
        self.addCleanup(link.close)
        deadline = time.perf_counter() + 5
        while not conns and time.perf_counter() < deadline:
            time.sleep(0.01)
        peer = conns[0]
        self.addCleanup(peer.close)
        robot = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
        while link.state != LinkState.CONNECTED and time.perf_counter() < deadline:      # S17: no stick before a robot
            peer.sendall(mavlink.MAVLink_heartbeat_message(10, 3, 0, 0, 4, 3).pack(robot))
            robot.seq += 1
            time.sleep(0.1)
        refused = 0
        for i in range(400000):                              # the peer does not read: fill both buffers
            if not link.send(mavlink.MAVLink_manual_control_message(1, 0, i % 1000, 0, 0, 0)):
                refused += 1
                if refused >= 20:
                    break
        self.assertEqual(refused, 20)
        kept = link.send(mavlink.MAVLink_command_long_message(1, 1, 400, 0, 1, 0, 0, 0, 0, 0, 0))
        self.assertTrue(kept)                                 # a command waits for the socket, not dropped
        self.assertEqual(link.status().send_errors, 0)        # a full socket is not an error
        data = bytearray()
        peer.settimeout(1.0)
        end = time.perf_counter() + 10
        parser = mavlink.MAVLink(None)
        parser.robust_parsing = True
        msgs = []
        while time.perf_counter() < end:
            try:
                chunk = peer.recv(1 << 16)
            except socket.timeout:
                break
            if not chunk:
                break
            msgs += parser.parse_buffer(chunk) or []
        kinds = [m.get_type() for m in msgs]
        self.assertNotIn('BAD_DATA', kinds)
        kinds = [k for k in kinds if k != 'TIMESYNC']         # S17: the link's own round trip probe to a chosen robot
        self.assertEqual(kinds[-1], 'COMMAND_LONG')          # delivered after the queued bytes, whole
        self.assertNotEqual(link.state, LinkState.DISCONNECTED)


class StaleLagTest(WatchdogTestCase):
    def test_how_much_older_a_stale_command_is(self):
        from tools.sim import command_age
        sent = [(k, k * 0.04) for k in range(10)]
        applied = [(0.1, 0), (0.14, 1), (0.30, 4), (0.31, 2), (0.35, 5)]       # 2 after 4: 80 ms older
        r = command_age.analyse(sent, applied)
        self.assertEqual(r['stale_applied'], 1)
        self.assertAlmostEqual(r['stale_lag_s_max'], 0.08, places=6)


class FreshOnlyTest(WatchdogTestCase):
    """S6.2 (c): fake_robot --fresh-only rejects a MANUAL_CONTROL whose MAVLink seq is older than the last one
    applied from the same sender (a reordered packet), unless the sender was silent past the control timeout."""

    def test_older_seq_rejected(self):
        from robot.mavlink_v2 import mavlink
        from tools import fake_robot
        robot = fake_robot.FakeRobot(fake_robot.parse_args(['--quiet', '--listen', 'udp:127.0.0.1:0', '--fresh-only']))
        self.addCleanup(robot.transport.close)
        mav = mavlink.MAVLink(None, srcSystem=255, srcComponent=25)

        def msg(seq, y):
            mav.seq = seq
            m = mavlink.MAVLink_manual_control_message(1, 0, y, 0, 0, 0)
            m.pack(mav)
            return m
        robot._handle(msg(10, 100), 1.0)
        robot._handle(msg(12, 300), 1.04)
        robot._handle(msg(11, 200), 1.05)                 # reordered: older than 12
        self.assertEqual(robot.manual_y, 300)
        robot._handle(msg(254, 400), 1.06)                # 254 after 12 is older (wrap): rejected
        self.assertEqual(robot.manual_y, 300)
        robot._handle(msg(13, 500), 1.08)
        self.assertEqual(robot.manual_y, 500)
        robot._handle(msg(2, 600), 1.08 + 0.8)            # silent past the 0.7 s timeout: a restarted sender
        self.assertEqual(robot.manual_y, 600)
        self.assertEqual(robot.stale_rejected, 2)

    def test_off_by_default(self):
        from tools import fake_robot
        self.assertFalse(fake_robot.parse_args([]).fresh_only)


class DecisionDocsTest(WatchdogTestCase):
    def test_decision_documented(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'docs', 'robot_sim.md'), encoding='utf-8') as fh:
            sim = fh.read()
        with open(os.path.join(root, 'docs', 'robot_contract.md'), encoding='utf-8') as fh:
            contract = fh.read()
        self.assertIn('### Stale and reordered MANUAL_CONTROL (S6.2)', sim)
        self.assertIn('python -m tools.sim.command_age', sim)
        self.assertIn('--fresh-only', contract)
        self.assertIn('MAVLink `seq`', contract)


class TransportDocsTest(WatchdogTestCase):
    def test_udp_vs_tcp_documented(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'docs', 'robot_sim.md'), encoding='utf-8') as fh:
            sim = fh.read()
        self.assertIn('### UDP or TCP for control (S6.3)', sim)
        self.assertIn('Recommendation: `udp_client`', sim)
        self.assertIn('no automatic switch', sim)
