"""S0.4: tools/sim_smoke.py checks a robot end to end; here against the in-process fake_robot.

SITL runs (ArduPilot, PX4) are manual / integration runs, reported in docs/robot_sim.md."""
import socket
import time
import unittest

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tools import sim_smoke

# The first 3 s are passive on UDP. Push to the default local port to exercise the original 3 s deadline.
PUSH = ('--push', 'udp:127.0.0.1:14550')
FAST = ['--seconds', '1.5', '--probe-seconds', '0.5', '--step-seconds', '0.6', '--ack-timeout', '0.5',
        '--heartbeat-timeout', '3', '--arm-retry', '0.3']


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class SmokeAgainstFakeRobotTest(WatchdogTestCase):
    def run_smoke(self, connection, *extra):
        lines = []
        smoke = sim_smoke.Smoke(sim_smoke.parse_args([connection] + FAST + list(extra)), out=lines.append)
        result = smoke.run()
        return result, '\n'.join(lines)

    def test_full_check_over_udp(self):
        robot = start_robot(*PUSH, listen=None)
        self.addCleanup(robot.stop)
        result, text = self.run_smoke('udpout:127.0.0.1:{}'.format(robot.port))
        self.assertEqual(result['autopilot'], 'MAV_AUTOPILOT_GENERIC')
        self.assertEqual(result['type'], 'MAV_TYPE_GROUND_ROVER')
        self.assertEqual((result['sysid'], result['compid']), (1, 1))
        rates = result['rates']
        self.assertAlmostEqual(rates['ATTITUDE'], 10, delta=2)
        self.assertAlmostEqual(rates['SCALED_IMU'], 5, delta=1)
        self.assertAlmostEqual(rates['SYS_STATUS'], 1, delta=0.7)
        self.assertEqual(result['imu'], 'SCALED_IMU')
        self.assertEqual(result['arm_result'], 'ACCEPTED')
        self.assertEqual(result['arm_attempts'], 1)
        mapping = result['mapping']
        self.assertEqual((mapping['throttle'], mapping['forward_sign'], mapping['reverse']), ('x', 1, True))
        self.assertEqual((mapping['steering'], mapping['right_sign']), ('y', 1))
        self.assertEqual(mapping['neutral'], (0, 0, 0, 0))
        self.assertTrue(result['drive_ok'])
        self.assertGreater(result['drive']['forward']['forward_m'], 0.2)
        self.assertLess(result['drive']['reverse']['forward_m'], -0.2)
        self.assertLess(result['drive']['left turn']['turn_deg'], -10)
        self.assertGreater(result['drive']['right turn']['turn_deg'], 10)
        # fake_robot: control timeout 0.7 s, then a stop at 8 m/s^2; LOCAL_POSITION_NED at 5 Hz
        self.assertLess(result['control_loss_stop_s'], 0.7 + 0.2 + 0.25)
        self.assertEqual(result['control_loss_mode'], 'MANUAL')      # S5: stops, stays in MANUAL
        self.assertEqual(result['disarm_result'], 'MAV_RESULT_ACCEPTED')
        self.assertEqual(result['downlink_loss'], 0.0)
        for heading in ('== 1. HEARTBEAT', '== 2. Telemetry rates', 'throttle  x', 'steering  y', '== Link'):
            self.assertIn(heading, text)

    def test_tcp_and_arm_retried_while_prearm_fails(self):
        robot = start_robot('--prearm-seconds', '7', listen='tcp:127.0.0.1:0')   # steps 1-2 take ~4 s
        self.addCleanup(robot.stop)
        result, text = self.run_smoke('tcp:127.0.0.1:{}'.format(robot.port), '--skip-control-loss')
        self.assertEqual(result['arm_result'], 'ACCEPTED')
        self.assertGreater(result['arm_attempts'], 1)
        self.assertIn('PreArm', text)
        self.assertTrue(result['drive_ok'])

    def test_udpin_with_a_pushing_robot(self):
        port = free_udp_port()
        robot = start_robot('--push', 'udp:127.0.0.1:{}'.format(port), listen=None)
        self.addCleanup(robot.stop)
        code = sim_smoke.main(['udpin:127.0.0.1:{}'.format(port)] + FAST + ['--skip-control-loss'],
                              out=lambda _line: None)
        self.assertEqual(code, sim_smoke.EXIT_OK)


class SmokeFailureTest(WatchdogTestCase):
    def main(self, *argv):
        lines = []
        code = sim_smoke.main(list(argv) + FAST, out=lines.append)
        return code, '\n'.join(lines)

    def test_no_heartbeat(self):
        t0 = time.perf_counter()
        code, text = self.main('udpout:127.0.0.1:{}'.format(free_udp_port()), '--heartbeat-timeout', '1')
        self.assertEqual(code, sim_smoke.EXIT_NO_HEARTBEAT)
        self.assertIn('FAIL: no vehicle HEARTBEAT', text)
        self.assertLess(time.perf_counter() - t0, 5)

    def test_arm_denied(self):
        robot = start_robot('--prearm-seconds', '60', *PUSH, listen=None)
        self.addCleanup(robot.stop)
        code, text = self.main('udpout:127.0.0.1:{}'.format(robot.port), '--arm-timeout', '1.5')
        self.assertEqual(code, sim_smoke.EXIT_ARM)
        self.assertIn('FAIL: ARM failed', text)
        self.assertIn('MAV_RESULT_DENIED', text)
        self.assertIn('PreArm', text)

    def test_no_motion(self):
        robot = start_robot('--max-speed', '0', '--max-turn-rate', '0', *PUSH, listen=None)
        self.addCleanup(robot.stop)
        code, text = self.main('udpout:127.0.0.1:{}'.format(robot.port))
        self.assertEqual(code, sim_smoke.EXIT_MAPPING)
        self.assertIn('FAIL: no MANUAL_CONTROL field moves the vehicle', text)
        self.assertIn('DISARM: MAV_RESULT_ACCEPTED', text)     # left disarmed after a failure

    def test_bad_arguments(self):
        code, _text = self.main()
        self.assertEqual(code, sim_smoke.EXIT_SETUP)


class FindingsDocumentTest(WatchdogTestCase):
    def test_findings_table_in_robot_sim(self):
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'docs', 'robot_sim.md')
        with open(path, encoding='utf-8') as fh:
            text = fh.read()
        for needle in ('## sim_smoke findings per autopilot', 'Manual / hold mode', 'Throttle axis',
                       'Steering axis', 'ARM prerequisites', 'IMU message'):
            self.assertIn(needle, text)


if __name__ == '__main__':
    unittest.main()
