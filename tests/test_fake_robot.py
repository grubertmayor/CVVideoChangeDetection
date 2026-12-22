"""S0.2: tools/fake_robot.py implements the minimal robot contract (docs/robot_contract.md)."""
import math
import socket
import time
import unittest

from tests import WatchdogTestCase
from robot.settings import LinkSettings
from tests.robot_helpers import Gcs, speed_of, start_robot
from tools.mavlink_v2 import mavlink

MANUAL, HOLD = 0, 1


class FakeRobotCase(WatchdogTestCase):
    robot_args = ()

    def setUp(self):
        super().setUp()
        self.robot = start_robot(*self.robot_args)
        self.addCleanup(self.robot.stop)
        self.gcs = Gcs(LinkSettings('udp_client', '127.0.0.1', self.robot.port))
        self.addCleanup(self.gcs.close)
        self.hb = self.gcs.wait('HEARTBEAT', timeout=3)

    def armed(self):
        hb = self.gcs.latest('HEARTBEAT')
        return bool(hb.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)

    def wait_mode(self, mode, timeout=2.5):
        t0 = time.perf_counter()
        return self.gcs.wait('HEARTBEAT', lambda m: m.custom_mode == mode, timeout=timeout, since=t0)


class ContractTest(FakeRobotCase):
    def test_heartbeat_identity_and_rate(self):
        self.assertEqual(self.hb.type, mavlink.MAV_TYPE_GROUND_ROVER)
        self.assertEqual(self.hb.autopilot, mavlink.MAV_AUTOPILOT_GENERIC)
        self.assertEqual((self.hb.get_srcSystem(), self.hb.get_srcComponent()), (1, 1))
        self.assertEqual(self.hb.custom_mode, MANUAL)
        self.assertFalse(self.armed())
        t0 = time.perf_counter()
        time.sleep(4.2)
        times = [t for t, _m in self.gcs.since(t0, 'HEARTBEAT')]
        self.assertIn(len(times), (4, 5))
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertAlmostEqual(sum(gaps) / len(gaps), 1.0, delta=0.1)

    def test_contract_telemetry(self):
        sys_status = self.gcs.wait('SYS_STATUS', timeout=2.5)
        self.assertGreater(sys_status.voltage_battery, 11000)   # 3S, mV
        self.assertLessEqual(sys_status.voltage_battery, 12700)
        att = self.gcs.wait('ATTITUDE')
        self.assertLess(abs(att.roll), 0.05)
        imu = self.gcs.wait('SCALED_IMU')
        self.assertAlmostEqual(imu.zacc, -1000, delta=60)          # gravity, mG
        self.gcs.wait('LOCAL_POSITION_NED')

    def test_arm_accepted_at_zero_throttle_denied_otherwise(self):
        self.gcs.manual(x=600)
        t0 = time.perf_counter()
        ack = self.gcs.arm()
        self.assertEqual(ack.result, mavlink.MAV_RESULT_DENIED)
        text = self.gcs.wait('STATUSTEXT', since=t0)
        self.assertIn('throttle', text.text.lower())
        self.gcs.manual(x=0)
        ack = self.gcs.arm()
        self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)
        self.gcs.wait('HEARTBEAT', lambda m: m.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED, timeout=2.5)
        self.assertEqual(self.gcs.arm(False).result, mavlink.MAV_RESULT_ACCEPTED)
        self.gcs.wait('HEARTBEAT', lambda m: not m.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED, timeout=2.5)

    def test_nan_param2_does_not_stop_the_robot(self):
        # review (S4.4): MAVLink allows NaN in unused params; the force check must not raise
        self.gcs.manual(x=0)
        ack = self.gcs.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1, float('nan'))
        self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)
        self.assertEqual(self.gcs.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, float('nan')).result,
                         mavlink.MAV_RESULT_ACCEPTED)
        t0 = time.perf_counter()
        self.gcs.wait('HEARTBEAT', timeout=2.5, since=t0)                 # still alive

    def test_unknown_command_is_unsupported(self):
        ack = self.gcs.command(mavlink.MAV_CMD_NAV_TAKEOFF)
        self.assertEqual(ack.result, mavlink.MAV_RESULT_UNSUPPORTED)

    def test_forward_moves_north_and_right_steering_turns_clockwise(self):
        self.gcs.manual()
        self.assertEqual(self.gcs.arm().result, mavlink.MAV_RESULT_ACCEPTED)
        start = self.gcs.wait('LOCAL_POSITION_NED', since=time.perf_counter())
        self.gcs.drive(1.0, x=800)
        moved = self.gcs.wait('LOCAL_POSITION_NED', since=time.perf_counter())
        self.assertGreater(moved.x - start.x, 0.3)       # heading 0 = north = +x
        self.assertLess(abs(moved.y - start.y), 0.05)
        yaw0 = self.gcs.wait('ATTITUDE', since=time.perf_counter()).yaw
        self.gcs.drive(1.0, y=800)                         # +y = right
        yaw1 = self.gcs.wait('ATTITUDE', since=time.perf_counter()).yaw
        turned = math.remainder(yaw1 - yaw0, 2 * math.pi)
        self.assertGreater(turned, 0.3)                    # NED yaw grows clockwise
        self.gcs.drive(1.0, x=-800)
        back = self.gcs.wait('LOCAL_POSITION_NED', since=time.perf_counter())
        self.assertLess(back.vx * math.cos(yaw1) + back.vy * math.sin(yaw1), -0.2)   # reverse

    def test_set_message_interval_changes_rate(self):
        ack = self.gcs.set_interval(mavlink.MAVLINK_MSG_ID_ATTITUDE, 25)
        self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)
        time.sleep(0.3)
        self.assertAlmostEqual(self.gcs.rate('ATTITUDE', 2.0), 25, delta=5)
        self.gcs.command(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, mavlink.MAVLINK_MSG_ID_SYS_STATUS, -1)
        time.sleep(1.2)
        self.assertEqual(self.gcs.rate('SYS_STATUS', 2.0), 0)

    def test_request_data_stream_changes_rate(self):
        self.gcs.send(mavlink.MAVLink_request_data_stream_message(
            1, 1, mavlink.MAV_DATA_STREAM_RAW_SENSORS, 20, 1))
        time.sleep(0.3)
        self.assertAlmostEqual(self.gcs.rate('SCALED_IMU', 2.0), 20, delta=4)

    def test_status_line(self):
        line = self.robot.status_line()
        for field in ('armed', 'mode', 'thr', 'steer', 'speed', 'V=', 'rx', 'tx', 'failsafe'):
            self.assertIn(field, line)


class FailsafeTest(FakeRobotCase):
    """S5: link loss = motors neutral only; the robot stays armed in its mode and obeys again at once."""

    def drive_armed(self):
        self.gcs.manual()
        self.assertEqual(self.gcs.arm().result, mavlink.MAV_RESULT_ACCEPTED)
        self.gcs.set_interval(mavlink.MAVLINK_MSG_ID_LOCAL_POSITION_NED, 50)
        self.gcs.drive(0.8, x=1000)
        self.assertGreater(speed_of(self.gcs.latest('LOCAL_POSITION_NED')), 0.5)

    def test_control_timeout_stops_and_stays_armed_in_manual(self):
        self.drive_armed()
        last_sent = time.perf_counter()
        stopped = self.gcs.wait('LOCAL_POSITION_NED', lambda m: speed_of(m) < 0.02, timeout=3, since=last_sent)
        stop_time = [t for t, m in self.gcs.since(last_sent, 'LOCAL_POSITION_NED') if m is stopped][0]
        self.assertLessEqual(stop_time - last_sent, 0.7 + 0.2)
        self.assertGreater(stop_time - last_sent, 0.5)    # it is the timeout, not something earlier
        # the rest of a 2 s loss: motors zero, armed, MANUAL
        while time.perf_counter() - last_sent < 2.0:
            self.assertEqual((self.robot.throttle_out, self.robot.steer_out), (0.0, 0.0))
            time.sleep(0.02)
        self.assertTrue(self.armed())
        self.assertEqual(self.robot.mode, MANUAL)
        self.assertEqual(self.gcs.latest('HEARTBEAT').custom_mode, MANUAL)
        self.assertEqual(self.gcs.latest('HEARTBEAT').system_status, mavlink.MAV_STATE_CRITICAL)
        texts = [m.text for _t, m in self.gcs.since(last_sent, 'STATUSTEXT')]
        self.assertEqual(texts, ['Control timeout: motors neutral'])          # once per loss
        # the stick held forward when control comes back: it drives at once
        t0 = time.perf_counter()
        self.gcs.drive(0.6, x=1000)
        self.gcs.wait('LOCAL_POSITION_NED', lambda m: speed_of(m) > 0.3, timeout=1, since=t0)   # raises if not
        self.assertEqual(self.robot.mode, MANUAL)
        self.assertIsNone(self.robot.failsafe)
        self.gcs.wait('HEARTBEAT', lambda m: m.system_status == mavlink.MAV_STATE_ACTIVE, timeout=2, since=t0)
        # a second loss: its own message
        t1 = time.perf_counter()
        self.gcs.wait('STATUSTEXT', lambda m: m.text == 'Control timeout: motors neutral', timeout=2, since=t1)

    def test_gcs_heartbeat_loss_changes_nothing(self):
        self.drive_armed()
        self.gcs.heartbeat_enabled = False
        t0 = time.perf_counter()
        self.gcs.drive(4.5, x=1000)
        self.assertEqual(self.gcs.since(t0, 'STATUSTEXT'), [])
        self.assertEqual(self.gcs.latest('HEARTBEAT').custom_mode, MANUAL)
        self.assertTrue(self.armed())
        self.assertGreater(speed_of(self.gcs.latest('LOCAL_POSITION_NED')), 0.5)


class LongLossTest(WatchdogTestCase):
    """A 60 s loss on the robot's model clock (no network, no real waiting)."""

    def test_sixty_seconds_without_control(self):
        from tools import fake_robot
        robot = fake_robot.FakeRobot(fake_robot.parse_args(['--quiet', '--listen', 'udp:127.0.0.1:0']))
        self.addCleanup(robot.transport.close)
        sent = []
        robot._send = lambda msg: sent.append(msg)
        dt = 1.0 / fake_robot.TICK_HZ
        now = time.perf_counter() + 1.0                         # model clock, after t_boot

        def manual(x):
            robot._handle(mavlink.MAVLink_manual_control_message(1, x, 0, 0, 0, 0), now)

        manual(0)
        self.assertEqual(robot._arm(True, now), mavlink.MAV_RESULT_ACCEPTED)
        for _ in range(100):                                     # 2 s at full throttle
            manual(1000)
            robot._step(dt, now)
            now += dt
        self.assertGreater(robot.speed, 0.9)
        for i in range(60 * fake_robot.TICK_HZ):                 # 60 s, nothing arrives
            robot._step(dt, now)
            now += dt
            if i > 0.7 * fake_robot.TICK_HZ + 1:
                self.assertEqual((robot.throttle_out, robot.steer_out), (0.0, 0.0))
        texts = [m.text for m in sent if m.get_type() == 'STATUSTEXT']
        self.assertEqual(texts, ['Armed', 'Control timeout: motors neutral'])
        self.assertTrue(robot.armed)
        self.assertEqual(robot.mode, fake_robot.MODE_MANUAL)
        self.assertEqual(robot.speed, 0.0)
        for _ in range(25):                                      # control again, stick held: 0.5 s
            manual(1000)
            robot._step(dt, now)
            now += dt
        self.assertEqual(robot.throttle_out, 1.0)
        self.assertGreater(robot.speed, 0.9)


class StaleSticksTest(WatchdogTestCase):
    """After a loss the old stick values must not come back without a new MANUAL_CONTROL (review S5.2)."""

    def loss_after_full_throttle(self):
        from tools import fake_robot
        robot = fake_robot.FakeRobot(fake_robot.parse_args(['--quiet', '--listen', 'udp:127.0.0.1:0']))
        self.addCleanup(robot.transport.close)
        robot._send = lambda msg: None
        self.dt, self.now = 1.0 / fake_robot.TICK_HZ, time.perf_counter() + 1.0
        robot._handle(mavlink.MAVLink_manual_control_message(1, 0, 0, 0, 0, 0), self.now)
        self.assertEqual(robot._arm(True, self.now), mavlink.MAV_RESULT_ACCEPTED)
        robot._handle(mavlink.MAVLink_manual_control_message(1, 1000, 300, 0, 0, 0), self.now)
        self.run_for(robot, 2.0)                                 # 1 s driving, then the timeout
        self.assertEqual(robot.failsafe, fake_robot.CONTROL_TIMEOUT_TEXT)
        return robot

    def run_for(self, robot, seconds, record=None):
        for _ in range(int(seconds / self.dt)):
            robot._step(self.dt, self.now)
            self.now += self.dt
            if record is not None:
                record.append((robot.throttle_out, robot.steer_out))

    def test_disarm_and_arm_during_the_loss_stay_neutral(self):
        robot = self.loss_after_full_throttle()
        self.assertEqual(robot._arm(False, self.now), mavlink.MAV_RESULT_ACCEPTED)
        self.assertEqual(robot._arm(True, self.now), mavlink.MAV_RESULT_ACCEPTED)
        outputs = []
        self.run_for(robot, 1.0, outputs)
        self.assertEqual(set(outputs), {(0.0, 0.0)})

    def test_mode_change_during_the_loss_stays_neutral(self):
        robot = self.loss_after_full_throttle()
        self.assertEqual(robot._set_mode(0, self.now), mavlink.MAV_RESULT_ACCEPTED)
        outputs = []
        self.run_for(robot, 1.0, outputs)
        self.assertEqual(set(outputs), {(0.0, 0.0)})


class HoldAfterArmTest(FakeRobotCase):
    """--hold-after-arm S: a test option for "the autopilot changed the mode by itself" (a failsafe of an
    autopilot set up differently, another GCS), now that link loss changes no mode."""
    robot_args = ('--hold-after-arm', '0.3')

    def test_switches_to_hold_once_after_each_arm(self):
        self.gcs.manual()
        t0 = time.perf_counter()
        self.assertEqual(self.gcs.arm().result, mavlink.MAV_RESULT_ACCEPTED)
        text = self.gcs.wait('STATUSTEXT', lambda m: m.text.startswith('Test: HOLD'), timeout=2, since=t0)
        self.assertEqual(text.text, 'Test: HOLD 0.3 s after ARM')
        self.wait_mode(HOLD)
        self.assertTrue(self.armed())
        self.assertEqual(self.gcs.set_mode(MANUAL).result, mavlink.MAV_RESULT_ACCEPTED)
        time.sleep(0.6)
        self.assertEqual(self.robot.mode, MANUAL)                # once per ARM


class TransportTest(WatchdogTestCase):
    def check_link(self, gcs):
        self.addCleanup(gcs.close)
        hb = gcs.wait('HEARTBEAT', timeout=3)
        self.assertEqual(hb.type, mavlink.MAV_TYPE_GROUND_ROVER)
        gcs.manual()
        self.assertEqual(gcs.arm().result, mavlink.MAV_RESULT_ACCEPTED)

    def test_tcp_listen(self):
        robot = start_robot(listen='tcp:127.0.0.1:0')
        self.addCleanup(robot.stop)
        self.check_link(Gcs('tcp:127.0.0.1:{}'.format(robot.port)))

    def test_udp_listen(self):
        robot = start_robot()
        self.addCleanup(robot.stop)
        self.check_link(Gcs(LinkSettings('udp_client', '127.0.0.1', robot.port)))

    def test_udp_push(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        gcs = Gcs('udpin:127.0.0.1:{}'.format(port))
        robot = start_robot('--push', 'udp:127.0.0.1:{}'.format(port), listen=None)
        self.addCleanup(robot.stop)
        self.check_link(gcs)

    def test_udpout_does_not_bind_the_destination_port(self):
        # pymavlink binds udpout to 0.0.0.0:<destination port> on Windows; the robot on that
        # port then receives its own replies (see tools.mavlink_v2.mavlink_connection)
        from tools.mavlink_v2 import mavlink_connection
        conn = mavlink_connection('udpout:127.0.0.1:14599')
        self.addCleanup(conn.close)
        self.assertNotEqual(conn.port.getsockname()[1], 14599)

    def test_listen_and_push_are_exclusive(self):
        from tools import fake_robot
        with self.assertRaises(SystemExit):
            fake_robot.parse_args(['--listen', 'udp:1', '--push', 'udp:127.0.0.1:2'])


class ImpairedLinkTest(FakeRobotCase):
    robot_args = ('--loss', '0.2', '--seed', '7')

    def retry(self, call, attempts=6):
        """A lost command or ACK is sent again, as a GCS would."""
        for _attempt in range(attempts):
            try:
                return call(timeout=0.5)
            except AssertionError:
                continue
        self.fail('no COMMAND_ACK after {} attempts'.format(attempts))

    def test_commands_get_through_and_loss_is_measured(self):
        # enough downlink messages for the loss estimate: ~120 msg/s
        for msg_id in (mavlink.MAVLINK_MSG_ID_ATTITUDE, mavlink.MAVLINK_MSG_ID_SCALED_IMU):
            self.retry(lambda timeout: self.gcs.set_interval(msg_id, 50, timeout=timeout))
        self.gcs.manual_stream = (0, 0)       # neutral control at 25 Hz while ARM is retried
        self.assertEqual(self.retry(self.gcs.arm).result, mavlink.MAV_RESULT_ACCEPTED)
        self.gcs.manual_stream = None
        time.sleep(0.1)
        before = self.robot.rx_counts.get('MANUAL_CONTROL', 0)
        sent = 600
        for _i in range(sent):
            self.gcs.manual(x=600)
            time.sleep(0.004)
        time.sleep(0.2)
        received = self.robot.rx_counts.get('MANUAL_CONTROL', 0) - before
        self.assertAlmostEqual(1 - received / sent, 0.2, delta=0.05)
        self.assertGreater(speed_of(self.gcs.latest('LOCAL_POSITION_NED')), 0.2)
        down = self.gcs.seq_lost / (self.gcs.seq_lost + self.gcs.seq_received)
        self.assertAlmostEqual(down, 0.2, delta=0.05)


class PrearmTest(FakeRobotCase):
    robot_args = ('--prearm-seconds', '1.5')

    def test_arm_denied_until_prearm_time_passed(self):
        self.gcs.manual_stream = (0, 0)
        t0 = time.perf_counter()
        self.assertEqual(self.gcs.arm().result, mavlink.MAV_RESULT_DENIED)
        self.assertTrue(self.gcs.wait('STATUSTEXT', since=t0).text.startswith('PreArm: initialising'))
        time.sleep(max(0.0, 1.6 - (time.perf_counter() - self.robot.t_boot)))
        self.assertEqual(self.gcs.arm().result, mavlink.MAV_RESULT_ACCEPTED)


class JitteredLinkTest(FakeRobotCase):
    robot_args = ('--delay-ms', '40', '--jitter-ms', '30')

    def test_reordered_packets_are_not_counted_lost(self):
        self.gcs.set_interval(mavlink.MAVLINK_MSG_ID_ATTITUDE, 50)   # the 50 Hz tick is the limit
        time.sleep(2.0)
        self.assertGreater(self.gcs.seq_received, 100)
        self.assertLess(self.gcs.measured_loss, 0.01)


class DelayedLinkTest(FakeRobotCase):
    robot_args = ('--delay-ms', '150')

    def test_round_trip_is_twice_the_delay(self):
        t0 = time.perf_counter()
        self.gcs.command(mavlink.MAV_CMD_REQUEST_MESSAGE, mavlink.MAVLINK_MSG_ID_SYS_STATUS)
        self.assertAlmostEqual(time.perf_counter() - t0, 0.3, delta=0.08)


if __name__ == '__main__':
    unittest.main()
