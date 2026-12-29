import socket
import time

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tests.test_robot_link import free_port, wait_for
from robot.link import MavLink, LinkState, mavlink
from robot.settings import LinkSettings


def udp_socket():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(('127.0.0.1', 0))
    sock.settimeout(0.2)
    return sock


def heartbeat(sysid=1, gcs=False):
    sender = mavlink.MAVLink(None, srcSystem=sysid, srcComponent=1)
    return mavlink.MAVLink_heartbeat_message(6 if gcs else 10, 8 if gcs else 3, 0, 0, 4, 3).pack(sender)


class UdpLinkTests(WatchdogTestCase):
    def open_link(self, remote=None, local=None):
        settings = LinkSettings('udp', '127.0.0.1' if remote else '', remote or 0, local or free_port(),
                                degraded_after_s=0.3, lost_after_s=0.7, gcs_heartbeat_hz=5)
        link = MavLink(settings).start()
        self.addCleanup(link.close)
        return link

    def test_source_and_lost_routing(self):
        with udp_socket() as server, udp_socket() as source, udp_socket() as other:
            link = self.open_link(server.getsockname()[1])
            dest = ('127.0.0.1', link.settings.local_port)
            with self.assertRaises(socket.timeout):
                server.recv(2048)
            control = mavlink.MAVLink_manual_control_message(1, 0, 0, 0, 0, 0)
            self.assertFalse(link.send(control))         # S17: no command before the robot is chosen
            # S17: the typed port is silent; only then another port of that address counts, not the first one heard
            self.assertTrue(wait_for(lambda: source.sendto(heartbeat(), dest) and link.state == LinkState.CONNECTED, 4,
                                     step=0.1))
            while True:                                  # what the search asked the typed address
                try:
                    self.assertIn(mavlink.MAVLink(None).parse_char(server.recv(2048)).get_type(), ('HEARTBEAT', 'TIMESYNC'))
                except socket.timeout:
                    break
                source.sendto(heartbeat(), dest)
            other.sendto(heartbeat(), dest)
            time.sleep(0.1)
            self.assertTrue(link.send(control))
            with self.assertRaises(socket.timeout):
                other.recv(2048)
            with self.assertRaises(socket.timeout):
                server.recv(2048)
            self.assertTrue(wait_for(lambda: link.state == LinkState.LOST, 1))
            server.settimeout(1)
            self.assertEqual(mavlink.MAVLink(None).parse_char(server.recv(2048)).get_type(), 'HEARTBEAT')
            self.assertTrue(link.send(control))
            parser = mavlink.MAVLink(None)
            messages = []
            deadline = time.monotonic() + 1
            while messages.count('MANUAL_CONTROL') < 2 and time.monotonic() < deadline:
                messages.append(parser.parse_char(source.recv(2048)).get_type())
            self.assertEqual(messages.count('MANUAL_CONTROL'), 2)
            time.sleep(0.3)
            for packet in (heartbeat(2), heartbeat(gcs=True), b'bad'):
                other.sendto(packet, dest)
            time.sleep(0.1)
            self.assertEqual(link.status().source, '{}:{}'.format(*source.getsockname()))
            other.sendto(heartbeat(), dest)
            self.assertTrue(wait_for(lambda: link.status().source == '{}:{}'.format(*other.getsockname()), 1))

    def test_exclusive_and_busy(self):
        self.assertEqual(LinkSettings(transport='udp').local_port, 14550)
        link = self.open_link()
        self.assertTrue(wait_for(lambda: link.status().connects, 1))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as contender:
            contender.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                contender.bind(('0.0.0.0', link.settings.local_port))
        second = self.open_link(local=link.settings.local_port)
        self.assertTrue(wait_for(lambda: second.status().hint_code == 'listen_busy', 6))
        self.assertIn('python', second.status().hint.lower())
        link.close()
        time.sleep(0.7)
        self.assertEqual(second.status().connects, 0)

    def test_one_arm_and_disarm(self):
        robot = start_robot()
        self.addCleanup(robot.stop)
        link = self.open_link(robot.port)
        self.assertTrue(wait_for(lambda: link.state == LinkState.CONNECTED, 4))
        link.send(mavlink.MAVLink_manual_control_message(1, 0, 0, 0, 0, 0))
        for arm in (1, 0):
            link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, arm, attempts=1)
        self.assertEqual(robot.arm_disarm_counts, {'ARM': 1, 'DISARM': 1})
