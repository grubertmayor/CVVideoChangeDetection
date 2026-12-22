"""S11 B6.1: the operator must keep driving and disarm the original board."""
import threading
import time

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tests.test_control_input import ARM, GUID, THR
from tests.test_rc_arm import tank
from tests.test_robot_link import wait_for
from tests.test_teleop_tool import ScriptedKeys, ToolRig
from tests.test_udp_s11 import heartbeat, udp_socket
from robot.link import LinkState, mavlink
from robot.rc_override import ControlPlan
from tools import teleop


ROVER = ('--outputs', 'rover', '--param', 'FS_ACTION=0', '--rate', 'HEARTBEAT=5')
CONFLICT = 'На цьому порту є інший робот з таким самим sysid'


class UdpIdentityTests(WatchdogTestCase):
    def connect(self, *args):
        rig = self.rig = ToolRig(self, *args)
        keys = ScriptedKeys([])
        self.tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--no-tailscale')), write=rig.write,
                                     keys=keys, joystick_factory=lambda: rig.fake, in_place=False)
        thread = threading.Thread(target=self.tool.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 8)
        self.addCleanup(keys.script.append, (0, 'q'))
        self.assertTrue(wait_for(lambda: rig.robot.last_manual is not None and self.tool.vehicle.config(), 8),
                        rig.text())
        return rig.robot

    def drive(self):
        self.rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: self.rig.robot.armed and self.tool.link.status().armed, 4),
                        self.rig.text())
        self.rig.fake.set_axis(GUID, THR, 0.6)
        self.assertTrue(wait_for(lambda: self.rig.robot.manual_x > 0, 2))

    def candidate(self, *args):
        robot = start_robot('--push', 'udp:127.0.0.1:{}'.format(self.rig.local_port), *args, listen=None)
        self.addCleanup(robot.stop)
        return robot

    def collision(self, gap, args, warnings):
        a = self.connect(*args)
        self.drive()
        b = self.candidate(*args)
        a.mute = True
        time.sleep(gap)
        status = self.tool.link.status()
        a.mute = False
        before = a.rx_counts['MANUAL_CONTROL']
        time.sleep(1)
        resumed = a.rx_counts['MANUAL_CONTROL'] - before
        throttle = a.manual_x
        self.rig.fake.set_axis(GUID, ARM, -1.0)
        wait_for(lambda: not a.armed or b.arm_disarm_counts['DISARM'], 3)
        print('gap {} s: A controls in 1 s {}, armed {}, B controls {}, DISARM {}'.format(
            gap, resumed, a.armed, b.rx_counts.get('MANUAL_CONTROL', 0), b.arm_disarm_counts['DISARM']))
        self.assertEqual(b.rx_counts.get('MANUAL_CONTROL', 0), 0)
        self.assertEqual(b.arm_disarm_counts, {'ARM': 0, 'DISARM': 0})
        self.assertEqual(b.rx_counts.get('PARAM_REQUEST_READ', 0), 0)
        self.assertTrue(status.armed)
        self.assertGreater(status.heartbeat_age_s, gap - 0.3)
        self.assertEqual(status.state == LinkState.LOST, gap > 3)
        self.assertGreater(resumed, 0)
        self.assertGreater(throttle, 0)
        self.assertFalse(a.armed)
        self.assertGreaterEqual(a.arm_disarm_counts['DISARM'], 1)
        self.assertEqual(sum(e.text == CONFLICT for e in self.tool.journal.entries()), warnings)

    def test_same_sysid_short_gap(self):
        self.collision(1.6, ROVER, warnings=1)

    def test_same_sysid_lost(self):
        self.collision(3.5, ROVER, warnings=1)

    def test_no_uid_while_armed(self):
        self.collision(3.5, (), warnings=0)

    def test_no_uid_software_arm_is_not_a_disarmed_robot(self):
        a = self.connect()
        self.tool.teleop.set_plan(ControlPlan('rc_override', tank(), arm='software'))
        self.rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: self.tool.teleop.status().software_armed, 2))
        self.assertFalse(self.tool.link.status().armed)
        a.mute = True
        b = self.candidate('--rate', 'HEARTBEAT=5')
        time.sleep(3.6)
        self.assertEqual(self.tool.link.state, LinkState.LOST)
        self.assertEqual(b.rx_counts.get('RC_CHANNELS_OVERRIDE', 0), 0)
        self.assertEqual(b.rx_counts.get('MANUAL_CONTROL', 0), 0)

    def test_mismatched_version_cannot_be_forgotten_after_lost(self):
        a = self.connect(*ROVER)
        a.mute = True
        link = self.tool.link
        source = link.status().source
        self.assertTrue(wait_for(lambda: link.status().rx_silence_s > 1.1, 2))
        tx = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
        version = mavlink.MAVLink_autopilot_version_message(
            0, 0, 0, 0, 0, bytes(8), bytes(8), bytes(8), 0, 0, 123).pack(tx)
        dest = ('127.0.0.1', self.rig.local_port)
        with udp_socket() as b:
            b.sendto(version, dest)
            self.assertTrue(wait_for(lambda: link.state == LinkState.LOST, 3))
            b.sendto(heartbeat(), dest)
            time.sleep(0.2)
            self.assertEqual(link.status().source, source)
            self.assertEqual(sum(e.text == CONFLICT for e in self.tool.journal.entries()), 1)

    def test_version_must_answer_our_probe_from_its_own_port_during_this_gap(self):
        a = self.connect(*ROVER)
        link = self.tool.link
        source = link.status().source
        tx = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
        version = mavlink.MAVLink_autopilot_version_message(
            0, 0, 0, 0, 0, bytes(8), bytes(8), bytes(8), 0, 0,
            int(self.tool.vehicle.config().key.split('-')[1], 16)).pack(tx)
        dest = ('127.0.0.1', self.rig.local_port)
        with udp_socket() as b, udp_socket() as other:
            a.mute = True
            self.assertTrue(wait_for(lambda: link.status().rx_silence_s > 1.1, 2))
            b.sendto(heartbeat(), dest)
            request = mavlink.MAVLink(None).parse_char(b.recvfrom(2048)[0])
            self.assertEqual(request.param1, mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION)
            other.sendto(version, dest)
            self.assertTrue(wait_for(lambda: link.status().rx_silence_s > 1.3, 1))
            self.assertEqual(link.status().source, source)
            a.mute = False
            self.assertTrue(wait_for(lambda: link.status().rx_silence_s < 0.2, 1))
            a.mute = True
            self.assertTrue(wait_for(lambda: link.status().rx_silence_s > 1.1, 2))
            b.sendto(version, dest)
            self.assertTrue(wait_for(lambda: link.status().rx_silence_s > 1.3, 1))
            self.assertEqual(link.status().source, source)

    def test_no_uid_disarmed_starts_a_new_session_only_after_lost(self):
        a = self.connect()
        old = self.tool.vehicle.config()
        a.mute = True
        b = self.candidate('--rate', 'HEARTBEAT=5')
        time.sleep(1.6)
        self.assertIsNone(b.last_manual)
        self.assertTrue(wait_for(lambda: self.tool.was_lost and b.last_manual is not None, 6))
        self.assertIsNotNone(self.tool.vehicle.config())
        self.assertIsNot(self.tool.vehicle.config(), old)
        self.assertNotEqual(self.tool.vehicle.config().key, old.key)
        self.rig.fake.set_axis(GUID, THR, 0.6)
        time.sleep(0.4)
        self.assertEqual(b.manual_x, 0)
        self.assertEqual(b.arm_disarm_counts['ARM'], 0)
        self.rig.fake.set_axis(GUID, THR, 0.0)
        time.sleep(0.4)
        self.rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: b.armed, 3), self.rig.text())

    def test_board_returns_from_new_port(self):
        a = self.connect(*ROVER)
        self.drive()
        dest = ('127.0.0.1', self.rig.local_port)
        with udp_socket() as bridge:
            a.mute = True
            time.sleep(1.6)
            a.transport.peer = bridge.getsockname()
            a.mute = False
            bridge.settimeout(2)
            parser = mavlink.MAVLink(None)
            start = probe = None
            deadline = time.perf_counter() + 3
            while time.perf_counter() < deadline:
                packet, addr = bridge.recvfrom(2048)
                if addr != dest:
                    start = start or time.perf_counter()
                    bridge.sendto(packet, dest)
                    continue
                msg = parser.parse_char(packet)
                bridge.sendto(packet, ('127.0.0.1', a.port))
                if msg.get_type() == 'MANUAL_CONTROL':
                    print('First control via new port in {:.1f} ms'.format((time.perf_counter() - start) * 1000))
                    self.assertEqual(probe, mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION)
                    self.assertGreater(msg.z, 0)
                    return
                if msg.get_type() == 'COMMAND_LONG' and msg.command == mavlink.MAV_CMD_REQUEST_MESSAGE:
                    probe = msg.param1
            self.fail('Control did not resume')
