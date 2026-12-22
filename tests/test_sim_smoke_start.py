"""S1.5: sim_smoke on robot.link: a moving start state, the ArduPilot neutral, another GCS on the link.

Seen on ArduPilot SITL: started while the rover drove in GUIDED, sim_smoke switched to MANUAL and
tested neutral at once; the coasting rover moved with all zeros, so it tried z=500 (50 % throttle on
ArduPilot) as "neutral", failed and disarmed."""
import socket
import time
import types
import unittest

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tools import sim_smoke

# The first 3 s are passive on UDP. Push to the default local port to exercise the original 3 s deadline.
PUSH = ('--push', 'udp:127.0.0.1:14550')
FAST = ['--seconds', '1', '--probe-seconds', '0.5', '--step-seconds', '0.6', '--ack-timeout', '0.5',
        '--heartbeat-timeout', '3', '--arm-retry', '0.3', '--skip-control-loss']


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class MovingStartTest(WatchdogTestCase):
    def test_armed_and_moving_robot_is_stopped_in_hold_first(self):
        # armed in GUIDED at 1 m/s, braking at 0.5 m/s^2: 2 s and ~1 m to stop, like the coasting rover
        robot = start_robot('--initial-speed', '1.0', '--max-accel', '0.5', *PUSH, listen=None)
        self.addCleanup(robot.stop)
        lines = []
        smoke = sim_smoke.Smoke(sim_smoke.parse_args(['udpout:127.0.0.1:{}'.format(robot.port)] + FAST),
                                out=lines.append)
        result = smoke.run()
        text = '\n'.join(lines)
        start = result['start_state']
        self.assertEqual((start['armed'], start['mode']), (True, 'GUIDED'))
        self.assertGreater(start['speed'], 0.5)
        self.assertEqual(start['action'], 'HOLD')
        self.assertGreater(start['stopped_after_s'], 1.0)          # braking + 1 s at rest
        self.assertIn('armed, GUIDED, moving', text)
        self.assertIn('switched to HOLD', text)
        self.assertEqual(result['mapping']['neutral'], (0, 0, 0, 0))
        self.assertTrue(result['drive_ok'])
        self.assertNotIn('neutral candidate x,y,z,r=(0, 0, 500, 0)', text)

    def test_vehicle_that_does_not_stop_fails_clearly(self):
        robot = start_robot('--initial-speed', '1.0', '--max-accel', '0.01', *PUSH, listen=None)
        self.addCleanup(robot.stop)
        lines = []
        code = sim_smoke.main(['udpout:127.0.0.1:{}'.format(robot.port)] + FAST + ['--stop-timeout', '1.5'],
                              out=lines.append)
        text = '\n'.join(lines)
        self.assertEqual(code, sim_smoke.EXIT_NOT_STOPPED, text)
        self.assertIn('FAIL: the vehicle did not stop within 1.5 s in HOLD', text)

    def test_stopped_disarmed_start_needs_no_hold(self):
        robot = start_robot(*PUSH, listen=None)
        self.addCleanup(robot.stop)
        smoke = sim_smoke.Smoke(sim_smoke.parse_args(['udpout:127.0.0.1:{}'.format(robot.port)] + FAST),
                                out=lambda _l: None)
        result = smoke.run()
        self.assertEqual(result['start_state']['action'], 'none')


class StubSmoke(sim_smoke.Smoke):
    """Smoke with the vehicle replaced by a response model: (values) -> (forward m, turn deg)."""

    def __init__(self, args, response):
        super().__init__(args, out=self.lines_append)
        self.lines = []
        self.sent = []
        self.response = response

    def lines_append(self, line):
        self.lines.append(line)

    def control(self, values):
        self.sent.append(None if values is None else tuple(int(v) for v in values))

    def settle(self):
        pass

    def wait_pose(self, timeout=3.0):
        return (0.0, 0.0, 0.0, 0.0, 0.0)

    def wait_full_stop(self, hold_s=0.3, timeout=None):
        return 0.0

    def measure(self, values, seconds):
        self.control(values)
        forward, turn = self.response(tuple(values))
        return forward, turn, abs(forward) / seconds, (forward, 0.0)


def ardupilot_rover(values):
    """ArduPilot Rover skid: z = throttle, y = steering, x and r ignored (docs/robot_sim.md)."""
    _x, y, z, _r = values
    return z / 500.0 * 1.2, y / 500.0 * 120.0


class ArduPilotNeutralTest(WatchdogTestCase):
    def smoke(self, response):
        from robot import profiles
        smoke = StubSmoke(sim_smoke.parse_args(['tcp:127.0.0.1:5762']), response)
        smoke.profile = profiles.ARDUPILOT_ROVER
        return smoke

    def test_documented_mapping_is_verified_with_zero_neutral(self):
        smoke = self.smoke(ardupilot_rover)
        smoke.step_mapping()
        m = smoke.mapping
        self.assertEqual((m['throttle'], m['forward_sign'], m['steering'], m['right_sign']), ('z', 1, 'y', 1))
        self.assertEqual(m['neutral'], (0, 0, 0, 0))
        self.assertIn('documented', '\n'.join(smoke.lines))
        # every value sent is the zero neutral plus at most one probed field
        for values in smoke.sent:
            self.assertLessEqual(sum(1 for v in values if v), 1, values)

    def test_moving_at_neutral_fails_without_trying_another_neutral(self):
        smoke = self.smoke(lambda values: (0.8, 0.0))        # coasting: moves whatever is sent
        with self.assertRaises(sim_smoke.SmokeFailure) as ctx:
            smoke.step_mapping()
        self.assertEqual(ctx.exception.code, sim_smoke.EXIT_MAPPING)
        self.assertIn('moved at the documented neutral', str(ctx.exception))
        self.assertEqual(smoke.sent, [(0, 0, 0, 0)])

    def test_mapping_that_differs_from_the_documented_one_fails(self):
        smoke = self.smoke(lambda v: (v[0] / 500.0, v[1] / 500.0 * 90.0))   # x throttle: not ArduPilot's
        with self.assertRaises(sim_smoke.SmokeFailure) as ctx:
            smoke.step_mapping()
        self.assertIn('does not match the documented ArduPilot mapping', str(ctx.exception))
        self.assertEqual(smoke.sent[0], (0, 0, 0, 0))     # the only neutral sent is the documented one
        self.assertNotIn('neutral candidate', '\n'.join(smoke.lines))
        for values in smoke.sent:                         # zero neutral plus at most one probed field
            self.assertLessEqual(sum(1 for v in values if v), 1, values)


class ReviewFixesTest(WatchdogTestCase):
    def test_profile_without_manual_mode_fails_arm_clearly(self):
        from robot import profiles
        smoke = StubSmoke(sim_smoke.parse_args(['tcp:127.0.0.1:5762']), ardupilot_rover)
        smoke.profile = profiles.ARDUPILOT_OTHER                 # not a rover: no manual mode known
        with self.assertRaises(sim_smoke.SmokeFailure) as ctx:
            smoke.step_arm()
        self.assertEqual(ctx.exception.code, sim_smoke.EXIT_ARM)
        self.assertIn('no manual mode known', str(ctx.exception))

    def test_probe_on_a_vehicle_that_does_not_stop_fails(self):
        class StillMoving(StubSmoke):
            def wait_full_stop(self, hold_s=0.3, timeout=None):
                return None
            measure = sim_smoke.Smoke.measure
        smoke = StillMoving(sim_smoke.parse_args(['tcp:127.0.0.1:5762']), ardupilot_rover)
        smoke.telemetry = types.SimpleNamespace(speed=lambda: 0.8)
        with self.assertRaises(sim_smoke.SmokeFailure) as ctx:
            smoke.measure((0, 0, 0, 0), 0.5)
        self.assertEqual(ctx.exception.code, sim_smoke.EXIT_NOT_STOPPED)
        self.assertIn('did not stop before the probe', str(ctx.exception))
        self.assertEqual(smoke.sent, [])


class OtherGcsWarningTest(WatchdogTestCase):
    def test_warning_when_another_gcs_is_on_the_link(self):
        from robot.mavlink_v2 import mavlink
        port = free_udp_port()
        robot = start_robot('--push', 'udp:127.0.0.1:{}'.format(port), listen=None)
        self.addCleanup(robot.stop)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        mav = mavlink.MAVLink(None, srcSystem=255, srcComponent=190)
        lines = []
        smoke = sim_smoke.Smoke(sim_smoke.parse_args(['udpin:127.0.0.1:{}'.format(port)] + FAST),
                                out=lines.append)

        def other_gcs(*_a):                  # Mission Planner's forwarded TIMESYNC, before step 2 ends
            for i in range(3):
                mav.seq = i * 9
                sock.sendto(mavlink.MAVLink_timesync_message(0, 1000 + i).pack(mav), ('127.0.0.1', port))
        real_rates = smoke.step_rates

        def step_rates():
            other_gcs()
            time.sleep(0.2)
            real_rates()
        smoke.step_rates = step_rates
        smoke.run()
        text = '\n'.join(lines)
        self.assertIn('WARNING: another GCS on the link: 255/190', text)
        self.assertEqual(text.count('WARNING: another GCS'), 1)


if __name__ == '__main__':
    unittest.main()
