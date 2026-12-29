"""S17 B: TCP listen: the robot dials this PC. Only its address is accepted, a new connection of it takes over only when
the old one is dead, the port is free again after every end. Real sockets, virtual boards (tools/sim/robot_net.py)."""
import collections
import socket
import threading
import time

from tests.test_robot_link import wait_for
from tests.test_s17_link import LinkCase
from robot.link import HINTS, LinkState, MavLink, mavlink
from tools.sim.robot_net import CONTROL, PC

BEHIND_ONE_ADDRESS = ('HEARTBEAT', 'TIMESYNC')      # broadcasts: what tells two robots of one address apart


class ListenCase(LinkCase):
    def dialing(self, **options):
        options.setdefault('again_s', (0.1, 0.3))
        return self.net.robot('tcp_dial', **options)

    def listen(self, typed, **values):
        return self.drive('tcp_listen', typed, **values)

    def sticks_in(self, robot, seconds):
        before = self.sticks(robot)
        time.sleep(seconds)
        return self.sticks(robot) - before


class Spare:
    """A second connection of a robot of robot_net: its own packet numbers, the clock of the same autopilot."""

    def __init__(self, robot, target):
        self.robot, self.silent, self.received = robot, False, collections.Counter()
        self.sock = socket.create_connection(target, 3, source_address=(robot.typed[0], 0))
        self.sock.settimeout(0.05)
        self.out = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
        self.stopped = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _send(self, msg):
        self.sock.sendall(msg.pack(self.out))
        self.out.seq = (self.out.seq + 1) % 256

    def _run(self):
        parser, beat = mavlink.MAVLink(None), 0.0
        parser.robust_parsing = True
        while not self.stopped:
            try:
                data = self.sock.recv(65535)
                if not data:
                    return
            except socket.timeout:
                data = b''
            except OSError:
                return
            for msg in parser.parse_buffer(data) or []:
                self.received[msg.get_type()] += 1
                if msg.get_type() == 'TIMESYNC' and not self.silent:
                    self._send(mavlink.MAVLink_timesync_message(int((time.perf_counter() - self.robot.t_boot) * 1e9), msg.ts1))
            if not self.silent and time.perf_counter() - beat >= 1.0:
                beat = time.perf_counter()
                self._send(mavlink.MAVLink_heartbeat_message(mavlink.MAV_TYPE_GROUND_ROVER,
                                                             mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, 0, 0, 4, 3))

    def close(self):
        self.stopped = True
        self.thread.join(2)
        self.sock.close()


class OneRobotTest(ListenCase):
    def test_only_the_typed_address_is_accepted_and_the_others_are_counted(self):
        dialers = self.net.others(4, mode='dial')
        self.net.others(3)
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        self.assertTrue(wait_for(lambda: drive.link.status().others_heard == 4, 5), drive.link.status().others_heard)
        self.assertEqual([dict(d.received) for d in dialers], [{}] * 4)
        self.assertEqual(drive.link.status().refusal, None)

    def test_without_an_address_nobody_is_chosen(self):
        others = self.net.others(1, mode='dial')
        drive = self.listen(None, no_heartbeat_hint_s=0.5)
        self.assertTrue(wait_for(lambda: any(c == 'no_address' for c, _t in drive.hints), 4), drive.hints)
        time.sleep(1.5)
        self.assertIsNone(drive.link.status().target)
        self.assertEqual(drive.link.status().others_heard, 1)
        self.net.check()
        self.assertFalse(others[0].received)

    def test_the_link_says_what_it_waits_for(self):
        drive = self.listen((self.net.address(), self.net.port), no_heartbeat_hint_s=0.4)
        self.assertTrue(wait_for(lambda: drive.hints, 3))
        code, text = drive.hints[0]
        self.assertEqual(code, 'tcp_listen_silent')
        self.assertIn('TCP-порту {}'.format(self.net.port), text)


class RedialTest(ListenCase):
    def test_the_robot_closes_and_dials_again(self):
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        for reset in (True, False):
            robot.transport.drop(reset)
            self.assertTrue(wait_for(lambda: robot.transport.connected, 3))
            time.sleep(1.2)
            self.assertGreaterEqual(self.sticks_in(robot, 1.0), 20, 'reset={}'.format(reset))
        self.assertEqual(drive.link.state, LinkState.CONNECTED)
        self.net.check(robot)

    def test_a_new_connection_takes_over_from_a_dead_one(self):
        """The router forgot the connection: nobody closes the old one, the robot dials again."""
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        t0 = time.perf_counter()
        robot.transport.leave()
        self.assertTrue(wait_for(lambda: robot.sticks and robot.sticks[-1] > t0 + 0.5, 5))
        self.assertLess(robot.sticks[-1] - t0, 3.5)
        self.assertGreaterEqual(self.sticks_in(robot, 1.0), 20)

    def test_a_second_live_connection_never_takes_the_control(self):
        """A twin behind the same address dials too: it gets no control, ARM is refused, our robot is still driven."""
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        twin = self.net.others(1, mode='dial', ip=robot.typed[0])[0]
        self.assertTrue(wait_for(lambda: drive.link.status().refusal == 'several_same', 6), drive.hints)
        self.assertGreaterEqual(self.sticks_in(robot, 2.0), 40)
        self.assertEqual([k for k in twin.received if k not in BEHIND_ONE_ADDRESS], [])

    def spare(self, robot):
        """The robot dialled a second time and holds both connections."""
        spare = Spare(robot, self.net.pc)
        self.addCleanup(spare.close)
        return spare

    def test_a_total_outage_is_no_takeover(self):
        """Both connections go silent at once: the link is lost, the spare one must not make it look alive again."""
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        spare = self.spare(robot)
        time.sleep(2.5)
        self.assertIsNone(drive.link.status().refusal)
        states, sent = [], spare.received['MANUAL_CONTROL']
        spare.silent = True
        robot.outage(6.0)
        drive.link.subscribe('state', lambda _old, new, _s: states.append(new.value))
        t0 = time.perf_counter()
        self.assertTrue(wait_for(lambda: drive.link.state == LinkState.LOST, 5), states)
        self.assertLess(time.perf_counter() - t0, 3.6)
        self.assertNotIn('CONNECTED', states)
        self.assertEqual(spare.received['MANUAL_CONTROL'], sent)

    def test_a_spare_connection_is_not_questioned_for_ever(self):
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        spare = self.spare(robot)
        time.sleep(3.0)
        before = spare.received['TIMESYNC']
        self.assertGreater(before, 2)
        time.sleep(3.0)
        self.assertLessEqual(spare.received['TIMESYNC'] - before, 8)       # was 20 a second for the whole drive
        self.assertIsNone(drive.link.status().refusal)

    def test_a_takeover_is_no_packet_loss(self):
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        robot.transport.leave()
        t0 = time.perf_counter()
        self.assertTrue(wait_for(lambda: robot.sticks and robot.sticks[-1] > t0 + 0.5, 5))
        time.sleep(2.0)
        self.assertLess(drive.link.status().loss_window or 0.0, 0.02)

    def test_a_second_robot_number_never_takes_the_control(self):
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        other = self.net.others(1, mode='dial', ip=robot.typed[0], sysid=7)[0]
        time.sleep(2.0)
        robot.transport.leave()                           # even when ours goes silent
        time.sleep(2.0)
        self.assertEqual([k for k in other.received if k not in BEHIND_ONE_ADDRESS], [])
        self.assertGreaterEqual(self.sticks_in(robot, 1.0), 20)

    def test_two_robots_behind_the_address_at_the_start(self):
        robot = self.dialing()
        self.net.others(1, mode='dial', ip=robot.typed[0])
        time.sleep(0.2)
        drive = self.listen(robot.typed)
        self.assertTrue(wait_for(lambda: any(c == 'several_same' for c, _t in drive.hints), 6), drive.hints)
        self.assertEqual(self.sticks(robot), 0)

    def after_outage(self, seconds):
        """x of every command handled after an outage; 700 is what was held at its start, 0 what is held since."""
        robot = self.dialing()
        drive = self.listen(robot.typed)
        self.assert_drives(drive, robot, connect_s=2.5)
        drive.x = 700
        time.sleep(0.3)
        robot.outage(seconds)
        end = time.perf_counter() + seconds
        time.sleep(0.5)
        drive.x = 0
        self.assertTrue(wait_for(lambda: robot.sticks[-1] > end + 1.0, seconds + 8), drive.hints)
        return [x for t, x in zip(robot.sticks, robot.stick_x) if t >= end - 0.1]

    def test_no_old_commands_after_a_long_outage(self):
        after = self.after_outage(7.0)                   # longer than tcp_stale_reconnect_s: a new connection
        self.assertEqual(set(after), {0})

    def test_a_short_outage_leaves_a_small_backlog_that_ends_with_the_newest(self):
        after = self.after_outage(2.0)                   # the same socket goes on, as with the TCP client
        self.assertLessEqual(after.count(700), 15)       # 0.5 s of 25 a second
        self.assertNotIn(700, after[after.count(700):])
        self.assertGreater(len(after), 20)


class PortTest(ListenCase):
    def free(self):
        """The listening port can be taken by somebody else now."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind((PC, self.net.port))
        return True

    def test_the_port_is_free_at_once_after_a_disconnect(self):
        robot = self.dialing()
        for _i in range(3):
            drive = self.listen(robot.typed)
            self.assert_drives(drive, robot, connect_s=2.5)
            drive.close()
            self.assertTrue(self.free())

    def test_the_port_is_free_when_the_user_gives_up_waiting(self):
        drive = self.listen((self.net.address(), self.net.port))
        time.sleep(0.4)
        t0 = time.perf_counter()
        drive.close()
        self.assertLess(time.perf_counter() - t0, 0.5)
        self.assertTrue(self.free())

    def test_a_busy_port_is_named_and_nothing_else_is_tried(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            busy.bind((PC, self.net.port))
            busy.listen()
            drive = self.listen((self.net.address(), self.net.port))
            self.assertTrue(wait_for(lambda: drive.link.state == LinkState.DISCONNECTED and drive.hints, 3))
        code, text = drive.hints[-1]
        self.assertEqual(code, 'listen_busy')
        self.assertTrue(text.startswith('TCP: '), text)
        self.assertIn(str(self.net.port), text)


class TeleopTest(ListenCase):
    def test_the_tools_know_the_type(self):
        from robot import privacy
        from robot.settings import parse_connection
        from tools.teleop import rate_for
        s = parse_connection('tcp_listen 127.9.9.9 {}'.format(self.net.port))
        self.assertEqual((s.method, s.host, s.port, s.local_port), ('tcp_listen', '127.9.9.9', self.net.port, self.net.port))
        self.assertEqual(rate_for(s.method), 25.0)
        self.assertEqual(privacy.connection_text('tcp_listen', '100.64.0.10', 14550), 'tcp_listen 100.64.*.* 14550')
        self.assertEqual(privacy.connection_text('tcp_listen', '100.64.0.10', 15760), 'tcp_listen 100.64.*.* ****')
        self.addCleanup(privacy.reset)
        privacy.register_link(parse_connection('tcp_listen 100.64.0.10 15760'))
        self.assertNotIn('15760', privacy.mask('на порт 15760 з 100.64.0.10'))
