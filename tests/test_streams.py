"""S2.3: robot.streams asks the vehicle for exactly the telemetry we use (fake_robot over UDP)."""
import threading
import time
import unittest

from tests.test_robot_link import LinkCase, wait_for


class StreamsCase(LinkCase):
    def setup_streams(self, *robot_args, port=None, **settings):
        from robot.link import LinkState
        from robot.settings import TelemetrySettings
        from robot.streams import Streams
        from robot.telemetry import Telemetry
        listen = 'udp:127.0.0.1:{}'.format(port or 0)
        robot = self.robot(*robot_args, listen=listen)
        link, rec = self.open_link('udp_client', '127.0.0.1', robot.port)
        tel = Telemetry(link, TelemetrySettings(**settings))
        self.addCleanup(tel.close)
        streams = Streams(link, tel)
        self.reports = []
        self.reports_lock = threading.Lock()

        def add(report):
            with self.reports_lock:
                self.reports.append(report)
        streams.subscribe('report', add)
        streams.start()
        self.addCleanup(streams.close)
        self.wait_state(link, LinkState.CONNECTED)
        return robot, link, tel, streams

    def checked(self, reason, timeout=8.0, count=1):
        def find():
            with self.reports_lock:
                done = [r for r in self.reports if r.reason.split('+')[0] == reason and r.checked]
            return done[count - 1] if len(done) >= count else None
        report = wait_for(find, timeout, step=0.05)
        self.assertIsNotNone(report, 'no checked {!r} report in {} s: {}'.format(reason, timeout, self.reports))
        return report

    def assertRate(self, report, name, hz):
        self.assertAlmostEqual(report.measured[name], hz, delta=0.2 * hz + 0.5, msg=report)


class RequestTest(StreamsCase):
    def test_requested_rates_are_reached_with_set_message_interval(self):
        _robot, _link, tel, _streams = self.setup_streams(rate_attitude_hz=4.0)
        report = self.checked('connected')
        self.assertEqual(report.method, 'SET_MESSAGE_INTERVAL')
        self.assertEqual(report.results['HIGHRES_IMU'], 'DENIED')     # fake_robot --imu scaled has no HIGHRES_IMU
        self.assertEqual(report.imu_message, 'SCALED_IMU')
        self.assertEqual(report.requested, {'SYS_STATUS': 1.0, 'BATTERY_STATUS': 1.0, 'ATTITUDE': 4.0,
                                            'VFR_HUD': 2.0, 'SCALED_IMU': 5.0,
                                            'SERVO_OUTPUT_RAW': 5.0})            # S7 C4: the motor outputs
        for name, hz in report.requested.items():
            self.assertRate(report, name, hz)
        self.assertEqual(report.problems, [])
        self.assertTrue(wait_for(lambda: tel.snapshot().ground_speed.known, 1))     # VFR_HUD now arrives

    def test_fallback_to_request_data_stream(self):
        self.setup_streams('--reject-message-interval')
        report = self.checked('connected')
        self.assertEqual(report.method, 'REQUEST_DATA_STREAM')
        self.assertIn('UNSUPPORTED', report.fallback_reason)
        self.assertEqual(report.imu_message, 'SCALED_IMU')
        for name in ('SYS_STATUS', 'BATTERY_STATUS', 'ATTITUDE', 'VFR_HUD', 'SCALED_IMU'):
            self.assertRate(report, name, report.requested[name])
        self.assertEqual(report.problems, [])

    def test_missing_message_is_reported_once(self):
        self.setup_streams('--no-battery-status')
        report = self.checked('connected')
        self.assertEqual(report.results['BATTERY_STATUS'], 'DENIED')
        self.assertEqual(len(report.problems), 1, report.problems)
        self.assertIn('BATTERY_STATUS', report.problems[0])
        time.sleep(1.0)
        with self.reports_lock:
            self.assertEqual(sum(1 for r in self.reports if r.checked), 1)


class ReviewFixesTest(StreamsCase):
    def test_published_reports_are_independent_copies(self):
        self.setup_streams(trim_streams=True)
        first = wait_for(lambda: self.reports[0] if self.reports else None, 5)
        before = (dict(first.requested), dict(first.measured), list(first.problems), list(first.trimmed))
        self.checked('connected')
        self.assertEqual((first.requested, first.measured, first.problems, first.trimmed), before)

    def test_no_imu_message_accepted_is_a_problem(self):
        # SET_MESSAGE_INTERVAL works, but every IMU message is DENIED (the robot has none we ask for)
        from robot import streams as streams_module
        self.addCleanup(setattr, streams_module, 'IMU_PRIORITY', streams_module.IMU_PRIORITY)
        streams_module.IMU_PRIORITY = ('HIGHRES_IMU', 'RAW_IMU')        # fake_robot --imu scaled has neither
        report_ = self.setup_streams() and self.checked('connected')
        self.assertIsNone(report_.imu_message)
        self.assertTrue(any(p.startswith('IMU:') for p in report_.problems), report_.problems)

    def test_rate_window_zero_is_not_the_default(self):
        _robot, _link, tel, _streams = self.setup_streams()
        self.checked('connected')
        self.assertEqual(tel.rate('ATTITUDE', window=0), 0.0)


class ReRequestTest(StreamsCase):
    def test_after_an_autopilot_reboot(self):
        _robot, _link, tel, _streams = self.setup_streams('--reboot-at', '5')
        self.checked('connected')
        report = self.checked('reboot', timeout=12)              # the reboot forgot VFR_HUD and BATTERY_STATUS
        self.assertEqual(tel.snapshot().reboots, 1)
        self.assertRate(report, 'VFR_HUD', 2.0)
        self.assertRate(report, 'BATTERY_STATUS', 1.0)

    def test_after_lost_and_connected_again(self):
        from robot.link import LinkState
        robot, link, _tel, _streams = self.setup_streams()
        self.checked('connected')
        port = robot.port
        robot.stop()
        self.wait_state(link, LinkState.LOST, timeout=5)
        self.robot(listen='udp:127.0.0.1:{}'.format(port))       # a new robot: default rates
        report = self.checked('reconnected', timeout=10)
        self.assertRate(report, 'VFR_HUD', 2.0)
        time.sleep(3.5)                       # the new robot's boot clock restarted: no second request for it
        with self.reports_lock:
            self.assertEqual([r.reason.split('+')[0] for r in self.reports if r.checked], ['connected', 'reconnected'])
        self.assertEqual(report.problems, [])


class LightReconnectTest(StreamsCase):
    def test_rates_that_held_are_not_asked_again(self):
        # S7 C3: the autopilot keeps its message intervals over a link outage (only a reboot forgets them); on a
        # weak link every SET_MESSAGE_INTERVAL is a command with retries. After LOST -> CONNECTED only streams whose
        # measured rate dropped are asked again (2026-12-15: two full requests within 5 s of each reconnect).
        from robot.link import LinkState
        from robot.mavlink_v2 import mavlink
        _robot, link, _tel, streams = self.setup_streams()
        self.checked('connected')
        calls = []
        original = link.command

        def spy(cmd, *params, **kw):
            if cmd == mavlink.MAV_CMD_SET_MESSAGE_INTERVAL:
                calls.append(int(params[0]))
            return original(cmd, *params, **kw)
        link.command = spy
        streams._on_state(LinkState.LOST, LinkState.CONNECTED, None)
        report = self.checked('reconnected', timeout=10)
        asked = {mavlink.MAVLINK_MSG_ID_SYS_STATUS, mavlink.MAVLINK_MSG_ID_BATTERY_STATUS,
                 mavlink.MAVLINK_MSG_ID_ATTITUDE, mavlink.MAVLINK_MSG_ID_VFR_HUD}
        self.assertEqual([c for c in calls if c in asked], [])
        self.assertEqual(report.problems, [])
        self.assertRate(report, 'VFR_HUD', 2.0)
        self.assertEqual(report.method, 'SET_MESSAGE_INTERVAL')


class TrimTest(StreamsCase):
    def test_trim_turns_off_unused_streams_only(self):
        _robot, _link, tel, _streams = self.setup_streams(trim_streams=True)
        report = self.checked('connected')
        self.assertIn('LOCAL_POSITION_NED (ACCEPTED)', report.trimmed)
        self.assertEqual(report.problems, [])
        for name, hz in report.requested.items():
            self.assertRate(report, name, hz)
        time.sleep(1.0)                                          # the last ones in flight
        self.assertEqual(tel.rate('LOCAL_POSITION_NED', window=1.5), 0.0)

    def test_trim_with_request_data_stream(self):
        _robot, _link, tel, _streams = self.setup_streams('--reject-message-interval', trim_streams=True)
        report = self.checked('connected')
        self.assertIn('MAV_DATA_STREAM_POSITION', report.trimmed)
        self.assertEqual(report.problems, [])
        time.sleep(1.0)                                          # the last ones in flight
        self.assertEqual(tel.rate('LOCAL_POSITION_NED', window=1.5), 0.0)

    def test_trim_is_on_by_default(self):
        # user decision after S2 (our rx 1616 -> 1030 B/s on SITL, the other GCS unaffected)
        from robot.settings import TelemetrySettings
        self.assertTrue(TelemetrySettings().trim_streams)
        _robot, _link, tel, _streams = self.setup_streams()
        report = self.checked('connected')
        self.assertIn('LOCAL_POSITION_NED (ACCEPTED)', report.trimmed)
        time.sleep(1.0)                                          # the last ones in flight
        self.assertEqual(tel.rate('LOCAL_POSITION_NED', window=1.5), 0.0)

    def test_trim_off_keeps_the_default_streams(self):
        _robot, _link, tel, _streams = self.setup_streams(trim_streams=False)
        report = self.checked('connected')
        self.assertEqual(report.trimmed, [])
        self.assertGreater(tel.rate('LOCAL_POSITION_NED', window=2.0), 3.0)


if __name__ == '__main__':
    unittest.main()


class ReviewC3Test(unittest.TestCase):
    """Review of S7 C3 / C4 (no robot: the decisions alone)."""
    def test_a_refresh_without_imu_does_not_fail(self):
        from robot.streams import StreamReport, Streams
        streams = Streams.__new__(Streams)
        streams.telemetry = type('T', (), {'snapshot': lambda self: type('S', (), {'imu_source': None})(),
                                           'times': lambda self, name, since: []})()
        report = StreamReport(reason='reconnected', started_at=0.0, method='REQUEST_DATA_STREAM')
        report.requested = {'SYS_STATUS': 1.0}          # the last check found no IMU: no 'IMU' key
        report.requested_at = 0.0
        streams._check(report)
        self.assertIn('IMU: no IMU message arrives', report.problems)

    def test_servo_output_faster_than_asked_is_not_off(self):
        # RcMonitor runs SERVO_OUTPUT_RAW at 10 Hz for the output watch; 5 Hz asked by streams is the minimum
        from robot.streams import rate_off
        self.assertFalse(rate_off('SERVO_OUTPUT_RAW', 5.0, 10.0))
        self.assertTrue(rate_off('SERVO_OUTPUT_RAW', 5.0, 2.0))
        self.assertTrue(rate_off('VFR_HUD', 2.0, 4.0))
        self.assertFalse(rate_off('VFR_HUD', 2.0, 2.2))

    def test_trim_never_disables_rc_or_servo_output_streams(self):
        # S11 A3: readiness / motor-delay read RC_CHANNELS and SERVO_OUTPUT_RAW; trimming them hides receiver state.
        from robot.streams import KEEP, UNUSED_GROUPS
        from robot.mavlink_v2 import mavlink
        for name in ('RC_CHANNELS', 'RC_CHANNELS_RAW', 'SERVO_OUTPUT_RAW'):
            self.assertIn(name, KEEP)
        self.assertNotIn(mavlink.MAV_DATA_STREAM_RC_CHANNELS, UNUSED_GROUPS)
