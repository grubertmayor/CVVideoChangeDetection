"""S0.1: pymavlink is installed, pinned in requirements.txt, and the robot tools speak MAVLink 2."""
import importlib.metadata
import os
import re
import unittest

from tests import WatchdogTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class PymavlinkDependencyTest(WatchdogTestCase):
    def test_requirements_pin_matches_installed_version(self):
        with open(os.path.join(ROOT, 'requirements.txt'), encoding='utf-8') as fh:
            text = fh.read()
        match = re.search(r'^pymavlink==([\w.]+)\s*$', text, re.MULTILINE)
        self.assertIsNotNone(match, 'requirements.txt has no pymavlink== pin')
        self.assertEqual(match.group(1), importlib.metadata.version('pymavlink'))

    def test_robot_tools_use_mavlink2(self):
        from tools.mavlink_v2 import mavutil
        self.assertEqual(mavutil.mavlink.WIRE_PROTOCOL_VERSION, '2.0')
        # MANUAL_CONTROL and COMMAND_ACK are in the dialect the tools use
        self.assertTrue(hasattr(mavutil.mavlink, 'MAVLink_manual_control_message'))
        self.assertTrue(hasattr(mavutil.mavlink, 'MAVLink_command_ack_message'))


if __name__ == '__main__':
    unittest.main()
