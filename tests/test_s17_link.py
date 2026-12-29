"""S17 A: the UDP link accepts only the robot behind the typed address. Real sockets, virtual boards
(tools/sim/robot_net.py); every test ends with the invariant «no other robot received anything from us»."""
import socket
import threading
import time

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for
from robot.chosen_robot import Verdict
from robot.link import LinkState, MavLink, mavlink
from tools.sim.robot_net import CONTROL, Drive, LightRobot, Net


class LinkCase(WatchdogTestCase):
    seed = 11

    def setUp(self):
        super().setUp()
        self.net = Net(seed=self.seed)
        self.addCleanup(self.net.close)

    def drive(self, kind, typed, **values):
        drive = Drive(self.net.settings(kind, typed, **values))
        drive.notes = []
        drive.link.subscribe('choice', lambda code, info: drive.notes.append(code))
        drive.start()
        self.addCleanup(drive.close)
        return drive

    def sticks(self, robot):
        return sum(robot.received().get(k, 0) for k in CONTROL)

    def assert_drives(self, drive, robot, connect_s=1.6, others=()):
        took = drive.wait_connected(8)
        self.assertIsNotNone(took, drive.hints)
        before = self.sticks(robot)
        time.sleep(1.0)
        self.assertGreaterEqual(self.sticks(robot) - before, 20)
        self.net.check([robot, *others])
        self.assertLessEqual(took, connect_s)
        return took


class ChosenRobotTest(LinkCase):
    def among_others(self, kind, how='udp', **options):
        self.net.others(5)
        waiting = self.net.others(1, mode='wait')
        robot = self.net.robot(kind, **options)
        time.sleep(0.2)
        drive = self.drive(how, robot.typed)
        self.assert_drives(drive, robot)
        self.assertFalse(waiting[0].received)
        return robot, drive

    def test_a_waiting_robot(self):
        robot, drive = self.among_others('udp_wait')
        status = drive.link.status()
        self.assertEqual((status.target.sysid, status.others_heard, status.refusal), (1, 5, None))
        self.assertEqual(status.source, '{}:{}'.format(*robot.typed))
        self.assertTrue(wait_for(lambda: 'others' in drive.notes, 3))
        self.assertEqual(drive.notes.count('others'), 1)

    def test_ardupilots_own_udp_server(self):
        self.among_others('udp_server')

    def test_a_robot_that_answers_from_another_address(self):
        robot, drive = self.among_others('udp_other')
        self.assertEqual(drive.notes.count('other_address'), 1)
        self.assertEqual(robot.transport.lost_at_back, 0)          # nothing went to the address it answers from

    def test_a_robot_that_sends_by_itself(self):
        for kind in ('udp_push', 'udp_push_follow'):
            for how in ('udp', 'udp_listen'):
                with self.subTest(kind=kind, how=how):
                    with Net(seed=self.seed) as self.net:
                        self.net.others(3)
                        robot = self.net.robot(kind)
                        drive = self.drive(how, robot.typed)
                        self.assert_drives(drive, robot, connect_s=2.6)
                        drive.close()

    def test_several_robots_on_several_ports_of_one_address(self):
        self.among_others('ports')

    def test_a_companion_and_a_robot_without_timesync(self):
        for kind in ('companion', 'no_timesync'):
            with self.subTest(kind=kind):
                with Net(seed=self.seed) as self.net:
                    robot = self.net.robot(kind)
                    drive = self.drive('udp', robot.typed)
                    self.assert_drives(drive, robot, others=[robot.twin] if kind == 'companion' else ())
                    drive.close()

    def test_a_silent_address_connects_to_nobody(self):
        self.net.others(3)
        drive = self.drive('udp', (self.net.address(), self.net.port))
        self.assertIsNone(drive.wait_connected(3))
        status = drive.link.status()
        self.assertEqual((status.state, status.target, status.vehicles, status.others_heard),
                         (LinkState.WAITING_HEARTBEAT, None, (), 3))
        self.assertEqual((status.received, status.other_sources, drive.sent), (0, (), 0))
        self.net.check()

    def test_no_address_picks_nobody_not_even_the_only_one(self):
        self.net.others(1)
        drive = self.drive('udp_listen', None)
        self.assertIsNone(drive.wait_connected(2.5))
        self.assertEqual(drive.link.status().others_heard, 1)
        self.net.check()

    def test_udp_listen_writes_to_nobody_first(self):
        robot = self.net.robot('udp_wait')
        drive = self.drive('udp_listen', robot.typed)
        self.assertIsNone(drive.wait_connected(2.5))
        self.assertEqual(robot.received(), {})


class SlowSendTest(LinkCase):
    def test_the_robots_packets_never_wait_for_a_send_with_the_link_locked(self):
        """A packet of the robot that waits for a send while it holds the lock of the link stops the next stick command too:
        21-22 instead of 24-25 commands a second in a busy process."""
        for how in ('udp_client', 'udp_listen'):
            with self.subTest(how=how), Net(seed=self.seed) as self.net:
                robot = self.net.robot('udp_push')
                drive = self.drive(how, robot.typed)
                self.assertIsNotNone(drive.wait_connected(8), drive.hints)
                link, transport = drive.link, drive.link._transport
                send, slow = transport.send, []

                def slow_send(*args, **values):
                    time.sleep(0.3)
                    slow.append(1)
                    return send(*args, **values)
                transport.send = slow_send
                longest, received, end = 0.0, link.status().received, time.perf_counter() + 2.5
                while time.perf_counter() < end:
                    started = time.perf_counter()
                    link.status()
                    longest = max(longest, time.perf_counter() - started)
                    time.sleep(0.002)
                self.assertGreaterEqual(len(slow), 4)
                self.assertGreater(link.status().received, received)
                self.assertLess(longest, 0.15)
                self.net.check([robot])
                transport.send = send
                drive.close()


class SeveralTest(LinkCase):
    def test_twins_are_refused_and_nothing_more_is_sent(self):
        robot = self.net.robot('twins')
        drive = self.drive('udp', robot.typed)
        self.assertTrue(wait_for(lambda: drive.link.status().refusal == 'several_same', 4))
        self.assertIsNone(drive.connected_at)
        self.assertIn('кілька роботів з однаковим номером', drive.link.status().hint)
        self.assertEqual(sum(self.sticks(r) for r in (robot, robot.twin)), 0)
        time.sleep(0.1)                                              # what was under way in the moment of the refusal
        counts = [dict(r.received()) for r in (robot, robot.twin)]
        time.sleep(1.2)
        self.assertEqual([dict(r.received()) for r in (robot, robot.twin)], counts)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:      # the list may open on the same port
            sock.bind(self.net.pc)

    def test_two_sysids_are_named_and_the_chosen_one_is_driven(self):
        robot = self.net.robot('two_sysids')
        drive = self.drive('udp', robot.typed)
        self.assertTrue(wait_for(lambda: drive.link.status().refusal == 'several', 4))
        self.assertEqual(sorted(v.sysid for v in drive.link.status().vehicles), [1, 2])
        self.net.check([robot, robot.twin])
        self.assertEqual(sum(self.sticks(r) for r in (robot, robot.twin)), 0)
        drive.close()
        for choice in ({'target_sysid': 2}, {'expected_sysid': 2}):
            with self.subTest(**choice):
                again = self.drive('udp', robot.typed, **choice)
                self.assertIsNotNone(again.wait_connected(4), again.hints)
                self.assertEqual(again.link.status().target.sysid, 2)
                self.assertTrue(wait_for(lambda: self.sticks(robot.twin), 2))
                again.close()
        self.assertTrue(self.sticks(robot.twin))
        self.assertFalse(self.sticks(robot))

    def test_doubled_and_lost_packets_are_no_second_robot(self):
        for options, args in (({'double_out': 1.0, 'double_in': 1.0}, ()), ({'double_in': 0.5}, ('--loss', 0.2))):
            with self.subTest(**options):
                with Net(seed=self.seed) as self.net:
                    robot = self.net.robot('udp_wait', args=args)
                    vars(robot.transport).update(options)
                    drive = self.drive('udp', robot.typed)
                    self.assertIsNotNone(drive.wait_connected(8), drive.hints)
                    time.sleep(1.5)
                    self.assertIsNone(drive.link.status().refusal)
                    drive.close()


class OutageTest(LinkCase):
    """After a cut only admitted addresses count; strangers that are louder than ever get nothing."""

    def back(self, drive, robot, act, within_s):
        self.net.others(3)
        self.assertIsNotNone(drive.wait_connected(6))
        time.sleep(1.2)
        act()
        t0 = time.perf_counter()
        self.assertTrue(drive.wait_state('LOST', 6))
        before = self.sticks(robot)
        self.assertTrue(wait_for(lambda: self.sticks(robot) > before + 10 and drive.link.state == LinkState.CONNECTED,
                                 within_s), (drive.hints, drive.link.status()))
        self.net.check(robot)
        return time.perf_counter() - t0

    def test_a_cut_of_five_seconds(self):
        robot = self.net.robot('udp_wait')
        self.back(self.drive('udp', robot.typed), robot, lambda: robot.outage(5.0), 5)

    def test_a_restarted_board_with_a_new_source_port(self):
        robot = self.net.robot('udp_push')
        self.back(self.drive('udp', robot.typed), robot, lambda: robot.restart(4.0), 5)

    def test_a_second_address_that_changed_is_proven_again(self):
        robot = self.net.robot('udp_other')
        drive = self.drive('udp', robot.typed)

        def move():
            robot.outage(4.0)
            robot.transport.move(self.net.address())
        self.back(drive, robot, move, 5)
        self.assertEqual(robot.transport.lost_at_back, 0)

    def test_the_neighbour_port_gets_nothing_when_the_robot_is_cut_right_after_the_choice(self):
        """Two robots on two ports of one address, one number (soak, seed 716): the chosen one falls silent before
        both were heard together for a second."""
        robot = self.net.robot('ports')
        first = self.drive('udp', robot.typed)
        self.assertIsNotNone(first.wait_connected(6))
        first.close()
        drive = self.drive('udp', robot.typed)                     # it still sends to us: chosen after 0.6 s
        self.assertIsNotNone(drive.wait_connected(6))
        robot.outage(5.0)
        self.assertTrue(drive.wait_state('LOST', 6))
        before = self.sticks(robot)
        self.assertTrue(wait_for(lambda: self.sticks(robot) > before + 10, 5), drive.link.status())
        self.net.check(robot)                                      # the neighbour is one of the crowd: not one packet

    def test_a_neighbour_first_heard_during_the_outage_is_never_driven(self):
        """The board number is not known: the clock of the neighbour says that it is neither our robot on a new port
        nor our robot after a restart."""
        robot = self.net.robot('udp_wait')
        drive = self.drive('udp', robot.typed)
        self.assertIsNotNone(drive.wait_connected(6))
        time.sleep(0.5)
        robot.outage(6.0)
        time.sleep(1.5)
        other = self.net.crowd.add(LightRobot(robot.typed[0], self.net.port, self.net.pc, source_port=self.net.port + 1))
        self.assertTrue(drive.wait_state('LOST', 6))
        before = self.sticks(robot)
        self.assertTrue(wait_for(lambda: self.sticks(robot) > before + 10, 6), drive.link.status())
        self.assertLessEqual(set(+other.received), {'uid request', 'TIMESYNC'})      # questions, no command

    def test_a_new_source_port_of_the_running_robot_is_followed(self):
        """The router gives it a new port, the board runs on: its clock tells, the board number is not known."""
        robot = self.net.robot('udp_push')

        def renumber():
            robot.outage(4.0)
            robot.transport.rebind()
        self.back(self.drive('udp', robot.typed), robot, renumber, 5)

    def test_the_second_address_is_followed_after_a_refusal_too(self):
        """A second robot was noticed while driving: ARM is refused, the control of the first one goes on."""
        robot = self.net.robot('udp_other')
        drive = self.drive('udp', robot.typed)

        def move():
            drive.link._check.refused = Verdict('several_same', vehicles=(((1, 1), None),))
            self.assertTrue(wait_for(lambda: drive.link.status().refusal == 'several_same', 2))
            robot.outage(4.0)
            robot.transport.move(self.net.address())
        self.back(drive, robot, move, 5)
        self.assertEqual(drive.link.status().refusal, 'several_same')


class StrangersTest(LinkCase):
    def test_strangers_reach_no_statistics_and_no_acks(self):
        robot = self.net.robot('udp_wait')
        drive = self.drive('udp', robot.typed)
        drive.x = 0                                                # the robot refuses ARM with the throttle open
        self.assertIsNotNone(drive.wait_connected(4))
        seen, link = set(), drive.link
        link.subscribe('message', lambda msg, _t: seen.add(msg.get_srcSystem()))
        link.subscribe('foreign_control', lambda *args: seen.add('foreign'))
        link.subscribe('bad_data', lambda *args: seen.add('bad'))
        link.subscribe('udp_conflict', lambda *args: seen.add('conflict'))
        self.net.noise('gcs')
        self.net.noise('random')
        received = link.status().received
        stop = threading.Event()

        def stranger():
            tx = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.bind((self.net.address(), 0))
                while not stop.wait(0.01):
                    for msg in (mavlink.MAVLink_command_ack_message(400, 4),
                                mavlink.MAVLink_statustext_message(0, b'other'),
                                mavlink.MAVLink_timesync_message(5, 6)):
                        sock.sendto(msg.pack(tx), self.net.pc)
        thread = threading.Thread(target=stranger, daemon=True)
        thread.start()
        texts = []
        link.subscribe('statustext', lambda _s, text, _src: texts.append(text))
        ack = link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
        time.sleep(1.0)
        stop.set()
        thread.join(2)
        self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)
        status = link.status()
        self.assertEqual((seen, status.bad_data, status.other_sources), ({1}, 0, ()))
        self.assertNotIn('other', texts)
        self.assertLess(status.loss_window, 0.02)
        self.assertLess(status.received - received, 200)           # the stranger alone sent about 300
        self.net.check(robot)


class LoopbackTest(WatchdogTestCase):
    def test_a_simulator_on_this_pc_gets_a_free_local_port(self):
        from robot.settings import parse_connection
        for words in ('udp_client 127.0.0.1 14560', 'udpout:127.0.0.1:14560'):
            self.assertEqual(parse_connection(words).local_port, 0)
        self.assertEqual(parse_connection('udp_client 203.0.113.7 14560').local_port, 14560)
        self.assertEqual(parse_connection('udp 14999 127.0.0.1 14560').local_port, 14999)
        with Net(seed=1) as net:
            robot = net.robot('udp_wait', ip='127.0.0.1')
            with MavLink(parse_connection('udp_client 127.0.0.1 {}'.format(net.port))) as link:
                self.assertTrue(wait_for(lambda: link.state == LinkState.CONNECTED, 3))
                self.assertTrue(robot.received())


class TeleopChoiceTest(LinkCase):
    """The control core and the journal on top of the link."""

    def test_a_second_robot_found_later_blocks_arm_but_cuts_nothing(self):
        import types
        from robot.chosen_robot import Verdict
        from robot.journal import Journal
        from robot.teleop import Teleop
        robot = self.net.robot('udp_wait')
        drive = self.drive('udp', robot.typed)
        journal = Journal(drive.link)
        self.addCleanup(journal.close)
        self.assertIsNotNone(drive.wait_connected(4))
        teleop = Teleop(drive.link, None, journal, types.SimpleNamespace(snapshot=lambda: None))
        control = types.SimpleNamespace(connected=True, reverse_pending=False, throttle=0.0, throttle_blocked=None,
                                        steering=0.0, steering_blocked=None)
        self.assertIsNone(teleop._arm_block_reason(control, LinkState.CONNECTED))
        check = drive.link._check
        with drive.link._lock:
            check._verdict = Verdict('several_same', key=(1, 1), vehicles=check._verdict.vehicles)
        self.assertTrue(wait_for(lambda: drive.link.status().refusal == 'several_same', 2))
        self.assertIn('кілька роботів з однаковим номером', teleop._arm_block_reason(control, LinkState.CONNECTED))
        before = self.sticks(robot)
        time.sleep(0.5)
        self.assertGreater(self.sticks(robot), before + 8)              # nothing is cut while it may be driven
        self.assertEqual(drive.link.state, LinkState.CONNECTED)
        texts = [e.text for e in journal.entries()]
        self.assertEqual(sum('кілька роботів з однаковим номером' in t for t in texts), 1, texts)

    def test_the_journal_says_who_answered_without_an_address(self):
        from robot.journal import Journal
        self.net.others(3)
        robot = self.net.robot('udp_other')
        drive = Drive(self.net.settings('udp', robot.typed))
        journal = Journal(drive.link)
        self.addCleanup(journal.close)
        drive.start()
        self.addCleanup(drive.close)
        self.assertIsNotNone(drive.wait_connected(4))
        self.assertTrue(wait_for(lambda: any('чути ще' in e.text for e in journal.entries()), 4))
        texts = [e.text for e in journal.entries()]
        self.assertEqual([t for t in texts if 'перевірено' in t or 'чути ще' in t],
                         ['Робот відповідає з іншої адреси, перевірено: це він (UDP client)',
                          'На цьому порту чути ще 3 роботи: програма їм нічого не надсилає'])
        self.assertFalse([t for t in texts if robot.typed[0] in t or str(self.net.port) in t], texts)
