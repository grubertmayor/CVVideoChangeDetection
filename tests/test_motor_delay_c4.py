"""S7 C4: robot.motor_delay — stick -> motor output delay from our sends and SERVO_OUTPUT_RAW."""
from tests import WatchdogTestCase


class MotorDelayTest(WatchdogTestCase):
    def tracker(self):
        from robot.motor_delay import MotorDelay
        return MotorDelay(motors=(1, 2))

    def test_a_stick_move_and_the_output_that_follows(self):
        d = self.tracker()
        d.on_servo(0.0, {1: 1500, 2: 1500, 9: 1000})          # neutral outputs while the sticks are centred
        d.on_sent(0.10, 0.0)
        d.on_sent(1.00, 0.6)                                   # the stick leaves neutral at 1.00 s
        d.on_sent(1.04, 0.7)
        d.on_servo(1.10, {1: 1500, 2: 1500, 9: 1000})          # not yet
        d.on_servo(1.30, {1: 1700, 2: 1690, 9: 1000})          # the motors answer: 300 ms
        d.on_sent(1.50, 0.0)
        d.on_servo(1.60, {1: 1500, 2: 1500, 9: 1000})
        d.on_sent(2.00, -0.5)
        d.on_servo(2.10, {1: 1300, 2: 1300, 9: 1000})          # 100 ms
        s = d.summary()
        self.assertEqual(s.count, 2)
        self.assertAlmostEqual(s.p50_s, 0.2, places=6)
        self.assertAlmostEqual(s.max_s, 0.3, places=6)
        self.assertEqual(s.missed, 0)
        self.assertIn('стік → вихід мотора', s.text())

    def test_an_output_that_never_moves_is_missed(self):
        from robot.motor_delay import MAX_WAIT_S
        d = self.tracker()
        d.on_servo(0.0, {1: 1500, 2: 1500})
        d.on_sent(1.0, 0.8)
        d.on_servo(1.0 + MAX_WAIT_S + 0.1, {1: 1500, 2: 1500})
        s = d.summary()
        self.assertEqual((s.count, s.missed), (0, 1))
        self.assertIn('не змінився', s.text())

    def test_no_servo_messages(self):
        d = self.tracker()
        d.on_sent(1.0, 0.8)
        s = d.summary()
        self.assertEqual(s.count, 0)
        self.assertIn('SERVO_OUTPUT_RAW не надходить', s.text())

    def test_any_output_when_the_motors_are_unknown(self):
        from robot.motor_delay import MotorDelay
        d = MotorDelay(motors=())
        d.on_servo(0.0, {3: 1500})
        d.on_sent(1.0, 0.5)
        d.on_servo(1.2, {3: 1600})
        self.assertEqual(d.summary().count, 1)


class ReadinessTest(WatchdogTestCase):
    def test_the_readiness_line(self):
        from robot import readiness
        from robot.motor_delay import DelaySummary
        cases = [(None, readiness.OK, 'не вимірюється'),
                 (DelaySummary(0), readiness.WARN, 'SERVO_OUTPUT_RAW не надходить'),
                 (DelaySummary(3, 0.2, 0.3, 0.35, 0, True), readiness.OK, 'p50 200 мс'),
                 (DelaySummary(0, missed=2, servo_seen=True), readiness.WARN, 'не змінився')]
        for summary, mark, text in cases:
            line = readiness.readiness(readiness.Facts(motor_delay=summary))[-1]
            self.assertEqual((line.name, line.mark), ('стік → мотор', mark))
            self.assertIn(text, line.text)


class ToolTest(WatchdogTestCase):
    def test_cli_and_rc_monitor_restore(self):
        from tools import teleop
        args = teleop.parse_args(['udp_client', '127.0.0.1', '14550', '--servo-rate-hz', '2'])
        self.assertEqual(args.servo_rate_hz, 2.0)
        self.assertEqual(teleop.parse_args(['udp_client', '127.0.0.1', '14550']).servo_rate_hz, 5.0)
        from robot.rc_monitor import RcMonitor
        calls = []

        class Link:
            def subscribe(self, *_a):
                return lambda: None
        monitor = RcMonitor(Link(), restore_hz={'SERVO_OUTPUT_RAW': 5.0})
        monitor._interval = lambda name, us, wait=True: calls.append((name, us))
        monitor.stop()
        self.assertEqual(dict(calls), {'RC_CHANNELS': -1, 'SERVO_OUTPUT_RAW': 200000})
        # teleop's monitors give SERVO_OUTPUT_RAW back at --servo-rate-hz, not off
        tool = teleop.TeleopTool.__new__(teleop.TeleopTool)
        tool.link, tool.telemetry = Link(), type('T', (), {'settings': type('S', (), {'rate_servo_hz': 2.0})()})()
        tool._rc_monitor = None                 # the running output watch (an attribute of the tool)
        self.assertEqual(tool._new_rc_monitor().restore_hz, {'SERVO_OUTPUT_RAW': 2.0})

    def test_motor_outputs(self):
        import types
        from tools.teleop import motor_outputs
        rover = types.SimpleNamespace(outputs=types.SimpleNamespace(motors=((2, 'ThrottleLeft'), (1, 'ThrottleRight')),
                                                                    passthrough=()))
        self.assertEqual(motor_outputs(rover), (1, 2))
        passthrough = types.SimpleNamespace(outputs=types.SimpleNamespace(
            motors=(), passthrough=(types.SimpleNamespace(output=3), types.SimpleNamespace(output=1))))
        self.assertEqual(motor_outputs(passthrough), (1, 3))

    def test_the_magnitude_of_a_command(self):
        from robot.teleop import command_magnitude
        self.assertEqual(command_magnitude({'x': 0, 'y': -485, 'z': 0, 'r': 0}), 0.485)
        self.assertEqual(command_magnitude(rc={1: 1700, 3: 1500}), 0.4)
        self.assertEqual(command_magnitude(), 0.0)


class ReviewC4Test(WatchdogTestCase):
    """Review of S7 C1-C5: the cases the first version got wrong."""
    def test_px4_neutral_is_not_a_move(self):
        from robot import profiles
        from robot.teleop import command_magnitude
        px4 = profiles.neutral_fields(profiles.PX4)
        self.assertEqual(command_magnitude(px4, neutral=px4), 0.0)
        self.assertAlmostEqual(command_magnitude(dict(px4, z=800), neutral=px4), 0.6)    # 300 of the 500 up
        self.assertAlmostEqual(command_magnitude({'x': 0, 'y': -400, 'z': 0, 'r': 0}), 0.4)

    def test_a_move_with_no_servo_after_it_is_missed(self):
        from robot.motor_delay import MAX_WAIT_S, MotorDelay
        d = MotorDelay(motors=(1,))
        d.on_servo(0.0, {1: 1500})
        d.on_sent(0.1, 0.0)
        d.on_sent(1.0, 0.8)                     # then SERVO_OUTPUT_RAW stops for the rest of the ride
        d.on_sent(1.0 + MAX_WAIT_S + 0.1, 0.8)
        self.assertEqual(d.summary().missed, 1)
        d.on_sent(9.0, 0.0)
        d.on_servo(9.1, {1: 1500})
        d.on_sent(10.0, 0.8)
        d.on_servo(10.2, {1: 1700})
        self.assertEqual(d.summary().count, 1)  # a new move after the missed one is measured

    def test_teleop_monitor_factory_is_not_shadowed(self):
        from tools import teleop
        self.assertFalse(hasattr(teleop.TeleopTool, '_rc_monitor') and callable(
            getattr(teleop.TeleopTool, '_rc_monitor')), 'the attribute self._rc_monitor hides the method')
