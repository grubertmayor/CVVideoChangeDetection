"""S17 C: the type Auto. UDP (both ways), TCP client and TCP listen are tried at once behind one typed address; the first
proven one wins, UDP before TCP. Real sockets, virtual boards (tools/sim/robot_net.py)."""
import socket
import tempfile
import threading
import time

from tests.test_control_input import ARM, GUID, STR, THR, TX12, mapping
from tests.test_robot_link import wait_for
from tests.test_s17_link import LinkCase
from robot.control_input import MappingStore
from robot.joystick import FakeJoystickSource
from robot.link import LinkState
from robot.search import GIVE_UP_S, NOT_FOUND_S
from tools import teleop
from tools.sim.robot_net import PC, Net


def found_by(drive):
    return drive.link.status().method


class AutoTest(LinkCase):
    def test_every_kind_of_board_among_others(self):
        for kind, method, limit in (('udp_wait', 'udp_client', 1.6), ('udp_push', 'udp_client', 1.6),
                                    ('udp_other', 'udp_client', 1.6), ('tcp_server', 'tcp_client', 2.6),
                                    ('tcp_dial', 'tcp_listen', 2.6)):
            with self.subTest(kind=kind):
                with Net(seed=self.seed) as self.net:
                    self.net.others(3)
                    self.net.others(1, mode='dial')
                    self.net.others(1, mode='wait')
                    robot = self.net.robot(kind)
                    time.sleep(0.2)
                    drive = self.drive('auto', robot.typed)
                    self.assertEqual((drive.link.status().transport, found_by(drive)), ('auto', None))
                    took = self.assert_drives(drive, robot, connect_s=limit)
                    self.assertEqual(found_by(drive), method, took)
                    drive.close()

    def test_a_robot_with_another_robot_on_the_other_path_is_refused(self):
        """UDP and TCP of one address lead to two autopilots with one number: nobody can tell which one is meant."""
        udp = self.net.robot('udp_wait')
        tcp = self.net.robot('tcp_server', ip=udp.typed[0])
        tcp.t_boot -= 30                                                   # switched on half a minute earlier
        drive = self.drive('auto', udp.typed)
        self.assertTrue(wait_for(lambda: drive.link.status().hint_code == 'several_same', 6), drive.hints)
        self.assertEqual((self.sticks(udp), self.sticks(tcp)), (0, 0))

    def test_two_robots_with_two_numbers_are_named_and_the_picked_one_is_driven(self):
        robot = self.net.robot('two_sysids')
        crashes = []
        self.addCleanup(setattr, threading, 'excepthook', threading.excepthook)
        threading.excepthook = crashes.append
        drive = self.drive('auto', robot.typed)
        self.assertTrue(wait_for(lambda: drive.link.state == LinkState.DISCONNECTED and drive.hints, 6))
        self.assertEqual(crashes, [])
        code, text = drive.hints[-1]
        self.assertEqual(code, 'several')
        for one in (robot, robot.twin):
            self.assertIn('№{}'.format(one.args.sysid), text)
        drive.close()
        drive = self.drive('auto', robot.typed, expected_sysid=robot.args.sysid)
        self.assert_drives(drive, robot, others=[robot.twin])
        self.assertEqual(self.sticks(robot.twin), 0)

    def test_udp_wins_over_an_earlier_tcp(self):
        """One robot reachable both ways: it answers TCP at once and UDP some tenths of a second later."""
        udp = self.net.robot('udp_wait')
        tcp = self.net.robot('tcp_server', ip=udp.typed[0])
        tcp.t_boot = udp.t_boot = min(tcp.t_boot, udp.t_boot)                     # one autopilot, one clock
        drive = self.drive('auto', udp.typed)
        self.assertIsNotNone(drive.wait_connected(4), drive.hints)
        self.assertEqual(found_by(drive), 'udp_client')
        time.sleep(1.0)
        self.assertGreater(self.sticks(udp), 15)
        self.assertEqual(self.sticks(tcp), 0)
        self.assertFalse(tcp.transport.connected)                          # the loser was closed

    def test_the_remembered_method_goes_first(self):
        robot = self.net.robot('tcp_server')
        drive = self.drive('auto', robot.typed, first_method='tcp_client')
        self.assert_drives(drive, robot, connect_s=1.0)                    # no wait for UDP
        self.assertEqual(found_by(drive), 'tcp_client')

    def test_a_remembered_method_that_no_longer_works_costs_four_seconds(self):
        robot = self.net.robot('udp_wait')
        drive = self.drive('auto', robot.typed, first_method='tcp_client')
        took = self.assert_drives(drive, robot, connect_s=6.0)
        self.assertGreater(took, 4.0)
        self.assertEqual(found_by(drive), 'udp_client')

    def test_a_busy_udp_port_leaves_the_tcp_ways(self):
        robot = self.net.robot('tcp_server')
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
            busy.bind((PC, self.net.port))
            drive = self.drive('auto', robot.typed)
            self.assertIsNotNone(drive.wait_connected(3), drive.hints)
        self.assertEqual(found_by(drive), 'tcp_client')

    def test_after_an_outage_the_method_stays(self):
        robot = self.net.robot('tcp_server')
        drive = self.drive('auto', robot.typed)
        self.assert_drives(drive, robot, connect_s=2.6)
        self.net.robot('udp_wait', ip=robot.typed[0])                      # UDP starts to answer, too
        robot.transport.drop(True)
        time.sleep(3.0)
        self.assertEqual((drive.link.state, found_by(drive)), (LinkState.CONNECTED, 'tcp_client'))
        self.assertEqual(self.sticks(self.net.robots[-1]), 0)

    def test_the_command_rate_of_the_method_that_was_found(self):
        """UDP 40 Hz, TCP 25 Hz (S12 F); a rate the user gave stays."""
        for kind, given, rate in (('udp_wait', None, 40.0), ('tcp_server', None, 25.0), ('tcp_server', '30', 30.0)):
            with self.subTest(kind=kind, given=given), tempfile.TemporaryDirectory() as folder:
                robot = self.net.robot(kind)
                args = teleop.parse_args(['tcp_client', robot.typed[0], str(robot.typed[1]), '--mapping-dir', folder,
                                          '--no-tailscale', *(['--rate', given] if given else [])])
                args.settings = self.net.settings('auto', robot.typed)
                if not given:
                    args.rate = teleop.rate_for('auto')
                MappingStore(folder).save(mapping())
                fake = FakeJoystickSource()
                fake.plug(**TX12)
                for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
                    fake.set_axis(GUID, index, value)
                tool = teleop.TeleopTool(args, write=lambda _text: None, joystick_factory=lambda: fake)
                thread = threading.Thread(target=tool.run, daemon=True)
                thread.start()
                try:
                    self.assertTrue(wait_for(lambda: tool.link.state == LinkState.CONNECTED, 4))
                    time.sleep(1.5)                      # the robot's configuration is read first
                    self.assertEqual(tool.teleop.settings.control_rate_hz, rate)
                    before, t0 = self.sticks(robot), time.perf_counter()
                    time.sleep(2.0)
                    got = (self.sticks(robot) - before) / (time.perf_counter() - t0)
                    self.assertAlmostEqual(got, rate, delta=rate * 0.15)
                finally:
                    tool._quit.set()
                    thread.join(5)
                self.assertFalse(thread.is_alive())

    def test_no_thread_and_no_port_is_left(self):
        before = threading.active_count()
        for _i in range(3):
            drive = self.drive('auto', (self.net.address(), self.net.port))
            time.sleep(0.7)
            t0 = time.perf_counter()
            drive.close()
            self.assertLess(time.perf_counter() - t0, 0.5)
            for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
                with socket.socket(socket.AF_INET, kind) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    s.bind((PC, self.net.port))
        self.assertLessEqual(threading.active_count(), before)


class NotFoundTest(LinkCase):
    def test_reasons_after_six_seconds_and_a_robot_that_comes_later(self):
        address = (self.net.address(), self.net.port)
        self.net.others(2)
        drive = self.drive('auto', address)
        self.assertTrue(wait_for(lambda: drive.hints, NOT_FOUND_S + 1), drive.hints)
        self.assertGreater(time.perf_counter() - drive.t0, NOT_FOUND_S - 0.2)
        code, text = drive.hints[0]
        self.assertEqual(code, 'not_found')
        self.assertIn('TCP: порт {} закритий: перевірте порт'.format(self.net.port), text)
        self.net.check()
        robot = self.net.robot('udp_wait', ip=address[0])                  # switched on only now
        self.assertTrue(wait_for(lambda: drive.connected_at, 4), drive.hints)
        time.sleep(0.5)
        self.net.check(robot)

    def test_the_search_ends_after_twenty_seconds(self):
        drive = self.drive('auto', (self.net.address(), self.net.port))
        self.assertTrue(wait_for(lambda: drive.link.state == LinkState.DISCONNECTED and drive.hints, GIVE_UP_S + 2))
        self.assertGreater(time.perf_counter() - drive.t0, GIVE_UP_S - 0.5)
        self.assertEqual(drive.link.status().hint_code, 'not_found')

    def test_a_robot_that_worked_before_is_waited_for(self):
        drive = self.drive('auto', (self.net.address(), self.net.port), first_method='udp_client')
        time.sleep(GIVE_UP_S + 1.0)
        self.assertEqual(drive.link.state, LinkState.CONNECTING)
