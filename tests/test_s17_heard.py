"""S17 A8 / F: who is heard on our port, and a connection without an address."""
import socket
import tempfile
import time

from robot.heard import GONE_S, HeardRobots, listen_port
from robot.mavlink_v2 import mavlink
from robot.robot_profiles import ProfileStore, resolve
from tests import WatchdogTestCase
from tools.sim.robot_net import PC, Net


def packet(sysid=1, kind='heartbeat', armed=False, seq=0, mav_type=mavlink.MAV_TYPE_GROUND_ROVER, uid=0):
    tx = mavlink.MAVLink(None, srcSystem=sysid, srcComponent=1)
    tx.seq = seq
    if kind == 'version':
        msg = mavlink.MAVLink_autopilot_version_message(0, 0, 0, 0, 0, [0] * 8, [0] * 8, [0] * 8, 0, 0, uid)
    else:
        autopilot = mavlink.MAV_AUTOPILOT_INVALID if mav_type == mavlink.MAV_TYPE_GCS else 3
        msg = mavlink.MAVLink_heartbeat_message(mav_type, autopilot,
                                                mavlink.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0, 0, 4, 3)
    return msg.pack(tx)


class HeardTest(WatchdogTestCase):
    def test_rows_keep_their_order_and_go_after_five_seconds(self):
        heard = HeardRobots()
        for n in (3, 1, 2):
            heard.feed(packet(seq=n), ('10.0.0.{}'.format(n), 14550), 100.0 + n / 10)
        self.assertEqual([r.ip for r in heard.rows(101)], ['10.0.0.3', '10.0.0.1', '10.0.0.2'])
        for t in range(101, 110):
            heard.feed(packet(seq=t % 256, armed=True), ('10.0.0.1', 14550), t)
            heard.feed(packet(seq=t % 256), ('10.0.0.3', 14550), t)
        self.assertEqual([(r.ip, r.robot, r.armed) for r in heard.rows(109)],
                         [('10.0.0.3', 'ArduRover, №1', False), ('10.0.0.1', 'ArduRover, №1', True)])
        self.assertEqual(heard.rows(109 + GONE_S + 0.1), [])

    def test_a_station_and_noise_are_no_robots(self):
        heard = HeardRobots()
        heard.feed(packet(255, mav_type=mavlink.MAV_TYPE_GCS), ('10.0.0.9', 14550), 1)
        heard.feed(b'GET / HTTP/1.1\r\n\r\n', ('10.0.0.8', 14550), 1)
        self.assertEqual((heard.rows(1), len(heard.stations), heard.noise), ([], 1, 1))

    def test_a_restart_from_a_new_port_is_one_row_and_two_robots_are_marked(self):
        heard = HeardRobots()
        for t in range(5):
            heard.feed(packet(seq=t), ('10.0.0.1', 5000), t)
        for t in range(6, 10):
            heard.feed(packet(seq=t), ('10.0.0.1', 5001), t)
        (row,) = heard.rows(9)
        self.assertEqual((row.port, row.twins), (5001, False))
        for t in range(10, 16):
            heard.feed(packet(seq=t), ('10.0.0.1', 5001), t)
            heard.feed(packet(seq=t), ('10.0.0.1', 5002), t + 0.5)
        self.assertTrue(heard.rows(15.5)[0].twins)

    def test_the_board_is_asked_twice_and_only_while_disarmed(self):
        heard = HeardRobots()
        asked = []
        for t in range(12):
            heard.feed(packet(seq=t), ('10.0.0.1', 14550), t)
            heard.feed(packet(2, seq=t, armed=True), ('10.0.0.2', 14550), t)
            asked += [(addr, msg.command, msg.param1) for addr, _path, msg in heard.questions(t)]
        self.assertEqual(asked, [(('10.0.0.1', 14550), mavlink.MAV_CMD_REQUEST_MESSAGE,
                                  mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION)] * 2)
        heard.feed(packet(kind='version', uid=0xAB), ('10.0.0.1', 14550), 12)
        self.assertEqual(heard.rows(12)[0].uid, '{:016x}'.format(0xAB))


class NoAddressTest(WatchdogTestCase):
    """A8: nobody is picked by itself, also not the only one."""

    def setUp(self):
        super().setUp()
        self.net = self.enterContext(Net(seed=3))
        self.store = ProfileStore(self.enterContext(tempfile.TemporaryDirectory()))

    def resolve(self, answer='', kind='udp_listen'):
        self.asked = []

        def ask(prompt):
            self.asked.append(prompt)
            return answer
        return resolve([kind, '0.0.0.0', str(self.net.port)], self.store, ask=ask,
                       listener=lambda s: listen_port(self.net.settings(s.method, ''), 1.5))

    def refused(self, answer=''):
        with self.assertRaises(ValueError) as caught:
            self.resolve(answer)
        text = str(caught.exception)
        self.assertNotIn(str(self.net.port), text)
        self.net.check(allowed=())
        return text

    def test_nobody_one_and_several(self):
        self.assertIn('нікого не чути', self.refused())
        robot = self.net.robot('udp_push')
        time.sleep(0.3)
        text = self.refused()
        self.assertIn('№1, DISARM', text)
        self.assertNotIn(robot.typed[0], text)
        self.assertEqual(len(self.asked), 1)
        got = self.resolve('так').settings
        self.assertEqual((got.method, got.host, got.port, got.local_port, got.target_sysid),
                         ('udp_listen', robot.typed[0], self.net.port, self.net.port, 1))
        self.net.others(2)
        time.sleep(0.3)
        self.assertEqual(self.refused('так').count('№1'), 3)
        self.assertEqual(self.asked, [])

    def test_a_robot_that_dials_us_is_named_too(self):
        robot = self.net.robot('tcp_dial', again_s=(0.1, 0.2))
        with self.assertRaises(ValueError) as caught:
            self.resolve(kind='tcp_listen')
        self.assertIn('№1, DISARM', str(caught.exception))
        self.net.check()                                   # nothing was said to it
        got = self.resolve('так', kind='tcp_listen').settings
        self.assertEqual((got.method, got.host, got.port, got.local_port, got.target_sysid),
                         ('tcp_listen', robot.typed[0], self.net.port, self.net.port, 1))

    def test_a_busy_port_is_said(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            busy.bind((PC, self.net.port))
            busy.listen()
            with self.assertRaisesRegex(ValueError, 'зайнят'):
                self.resolve(kind='tcp_listen')
