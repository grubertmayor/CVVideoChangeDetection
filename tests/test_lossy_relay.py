"""S0.5: tools/sim/lossy_relay.py puts delay, jitter and loss between a client and a simulator."""
import threading
import time
import unittest

from tests import WatchdogTestCase
from tests.robot_helpers import Gcs, start_robot
from tools.mavlink_v2 import mavlink
from tools.sim import lossy_relay


def packet(seq, signed=False):
    mav = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
    mav.seq = seq
    data = bytearray(mavlink.MAVLink_heartbeat_message(10, 3, 0, 0, 3, 3).pack(mav))
    if signed:                    # incompat flag + 13 signature bytes (framing only)
        data[2] |= 0x01
        data += bytes(13)
    return bytes(data)


class FramerTest(WatchdogTestCase):
    def test_split_chunks_garbage_and_signed_packets(self):
        a, b, c = packet(1), packet(2, signed=True), packet(3)
        stream = b'\x00\x11' + a + b + b'junk' + c
        framer = lossy_relay.MavlinkFramer()
        out = []
        for i in range(0, len(stream), 7):
            out += framer.feed(stream[i:i + 7])
        self.assertEqual(out, [a, b, c])
        self.assertEqual(framer.skipped, 2 + 4)

    def test_profiles_match_the_netem_ones(self):
        args = lossy_relay.parse_args(['--profile', 'bad'])
        self.assertEqual((args.delay_ms, args.jitter_ms, args.loss), (400.0, 150.0, 0.10))
        args = lossy_relay.parse_args(['--profile', 'mid'])
        self.assertEqual((args.delay_ms, args.jitter_ms, args.loss), (150.0, 50.0, 0.02))


class RelayToTcpRobotTest(WatchdogTestCase):
    relay_args = ()
    first_heartbeat_s = 5

    def setUp(self):
        super().setUp()
        self.robot = start_robot(listen='tcp:127.0.0.1:0')
        self.addCleanup(self.robot.stop)
        args = lossy_relay.parse_args(['--listen', 'udp:127.0.0.1:0', '--target',
                                       'tcp:127.0.0.1:{}'.format(self.robot.port), '--quiet']
                                      + list(self.relay_args))
        self.relay = lossy_relay.LossyRelay(args)
        thread = threading.Thread(target=self.relay.run, daemon=True)
        thread.start()
        self.addCleanup(self.relay.close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.relay.stop)
        self.gcs = Gcs('udpout:127.0.0.1:{}'.format(self.relay.port))
        self.addCleanup(self.gcs.close)
        self.gcs.wait('HEARTBEAT', timeout=self.first_heartbeat_s)


class SendErrorTest(RelayToTcpRobotTest):
    def test_a_failed_send_to_the_client_drops_the_packet_only(self):
        real = self.relay.client_sock
        refused = packet(1)

        class Refusing:
            # The relay thread keeps selecting, receiving and sending unrelated traffic.
            def __getattr__(self, name):
                return getattr(real, name)

            def sendto(self, data, addr):
                if data is refused:
                    raise BlockingIOError('send buffer full')
                return real.sendto(data, addr)

        self.relay.client_sock = Refusing()
        try:
            self.relay._send_client(refused)
        finally:
            self.relay.client_sock = real
        self.assertEqual(self.relay.send_errors, 1)
        t0 = time.perf_counter()
        self.gcs.wait('HEARTBEAT', since=t0, timeout=3)     # still relaying


class CleanRelayTest(RelayToTcpRobotTest):
    def test_commands_and_telemetry_pass(self):
        self.gcs.manual_stream = (0, 0)
        self.assertEqual(self.gcs.arm().result, mavlink.MAV_RESULT_ACCEPTED)
        self.assertAlmostEqual(self.gcs.rate('ATTITUDE', 2.0), 10, delta=2)
        self.assertEqual(self.gcs.measured_loss, 0.0)


class LossyRelayTest(RelayToTcpRobotTest):
    relay_args = ('--loss', '0.2', '--seed', '3')
    first_heartbeat_s = 15          # one a second, and this seed loses the first ones: it came after 3.0-5.0 s

    def test_loss_both_ways(self):
        self.gcs.command_retry(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, mavlink.MAVLINK_MSG_ID_ATTITUDE, 20000,
                               timeout=0.5, attempts=8)
        before = self.robot.rx_counts.get('MANUAL_CONTROL', 0)
        for _i in range(500):
            self.gcs.manual()
            time.sleep(0.005)
        time.sleep(0.3)
        received = self.robot.rx_counts.get('MANUAL_CONTROL', 0) - before
        self.assertAlmostEqual(1 - received / 500, 0.2, delta=0.05)
        self.assertAlmostEqual(self.gcs.measured_loss, 0.2, delta=0.05)


class DelayedRelayTest(RelayToTcpRobotTest):
    relay_args = ('--delay-ms', '120', '--jitter-ms', '20')

    def test_round_trip_is_twice_the_delay(self):
        ack, dt, _n = self.gcs.command_retry(mavlink.MAV_CMD_REQUEST_MESSAGE, mavlink.MAVLINK_MSG_ID_SYS_STATUS)
        self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)
        self.assertAlmostEqual(dt, 0.24, delta=0.06)


class SmokeOnSlowLinkTest(WatchdogTestCase):
    def test_mapping_and_drive_survive_a_bad_link(self):
        # a probe's effect arrives one round trip late; it must not spill into the next probe
        from tools import sim_smoke
        robot = start_robot('--delay-ms', '400', '--jitter-ms', '150', '--loss', '0.1', '--seed', '5')
        self.addCleanup(robot.stop)
        lines = []
        args = sim_smoke.parse_args(['udpout:127.0.0.1:{}'.format(robot.port), '--seconds', '1',
                                     '--probe-seconds', '0.6', '--step-seconds', '0.6',
                                     '--ack-timeout', '2', '--arm-retry', '0.3', '--skip-control-loss'])
        result = sim_smoke.Smoke(args, out=lines.append).run()
        mapping = result['mapping']
        report = '\n'.join(lines)
        self.assertEqual((mapping['throttle'], mapping['forward_sign']), ('x', 1), report)
        self.assertEqual((mapping['steering'], mapping['right_sign']), ('y', 1), report)
        self.assertTrue(result['drive_ok'])
        self.assertAlmostEqual(result['downlink_loss'], 0.1, delta=0.05)

    def test_a_failsafe_during_the_test_is_reported_as_such(self):
        from tools import sim_smoke
        # the robot switches to HOLD by itself 0.3 s after the ARM, during the first probe (S5: a link loss
        # no longer changes the mode, so this test option stands in for such a failsafe)
        robot = start_robot('--hold-after-arm', '0.3')
        self.addCleanup(robot.stop)
        lines = []
        code = sim_smoke.main(['udpout:127.0.0.1:{}'.format(robot.port), '--seconds', '1',
                               '--probe-seconds', '0.5', '--arm-retry', '0.3'], out=lines.append)
        self.assertEqual(code, sim_smoke.EXIT_NO_MOTION)
        self.assertIn('the vehicle left manual control during the test: mode HOLD', '\n'.join(lines))
        self.assertIn('Test: HOLD 0.3 s after ARM', '\n'.join(lines))


class WeakLinkDocumentTest(WatchdogTestCase):
    def test_weak_link_and_tailscale_documented(self):
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'docs', 'robot_sim.md')
        with open(path, encoding='utf-8') as fh:
            text = fh.read()
        for needle in ('## Weak link', 'python -m tools.sim.lossy_relay', 'netem', 'Clumsy',
                       '| ArduPilot bad |', 'tailscale ping', 'DERP', 'tcp:100.x.y.z:5762'):
            self.assertIn(needle, text)


if __name__ == '__main__':
    unittest.main()
