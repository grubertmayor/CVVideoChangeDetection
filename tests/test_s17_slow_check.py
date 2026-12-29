"""S17: on a link that loses many packets it takes long until it is sure that one robot only is behind the address. A robot
that is heard meanwhile is there: nothing may call it missing, give it up or start again."""
import time
from unittest.mock import patch

from tests.test_robot_link import wait_for
from tests.test_s17_link import LinkCase
from robot import autodetect
from robot.chosen_robot import RobotCheck
from robot.robot_list import RobotList
from robot.settings import AutodetectSettings
from tools.sim.robot_net import CONTROL

SURE_AFTER_S = 3.5
MISSING = {'only_other_sources', 'udp_no_heartbeat', 'udp_listen_silent', 'tcp_no_heartbeat', 'tcp_listen_silent', 'tcp_stale',
           'not_found'}


class SlowCheckTest(LinkCase):
    def setUp(self):
        super().setUp()
        decide = RobotCheck._decide

        def slowly(check, now):
            """As with heavy loss: too few answers for a decision before SURE_AFTER_S of each connection."""
            if not check.sources or now - min(s.first for s in check.sources.values()) < SURE_AFTER_S:
                return None
            return decide(check, now)
        self.enterContext(patch.object(RobotCheck, '_decide', slowly))
        self.mine = []

    def robot(self, board):
        self.mine.append(self.net.robot(board))
        return self.mine[-1]

    def assert_patient(self, drive, robot):
        said = set()
        self.assertTrue(wait_for(lambda: said.add(drive.link.status().hint_code) or drive.connected_at, SURE_AFTER_S + 3),
                        drive.hints)
        self.assertIn('checking', said)
        self.assertFalse(MISSING & (said | {code for code, _text in drive.hints}), drive.hints)
        text = next(text for code, text in drive.hints if code == 'checking')
        self.assertIn('Робота чути', text)
        self.assertTrue(wait_for(lambda: self.sticks(robot) > 5, 3))
        self.net.check(self.mine)

    def test_the_explicit_types(self):
        for board, kind in (('udp_wait', 'udp'), ('udp_push', 'udp_listen'), ('tcp_server', 'tcp_client'),
                            ('tcp_dial', 'tcp_listen')):
            with self.subTest(kind=kind):
                robot = self.robot(board)
                drive = self.drive(kind, robot.typed, no_heartbeat_hint_s=1.0, tcp_stale_reconnect_s=1.5)
                self.assert_patient(drive, robot)
                self.assertEqual(drive.link.status().connects, 1)               # the good connection was not given up
                drive.close()

    def test_auto_neither_reports_nor_ends(self):
        for board in ('udp_wait', 'tcp_server', 'tcp_dial'):
            with self.subTest(board=board), patch('robot.link.NOT_FOUND_S', 1.0), patch('robot.link.GIVE_UP_S', 2.0):
                robot = self.robot(board)
                drive = self.drive('auto', robot.typed)
                self.assert_patient(drive, robot)
                drive.close()

    def test_a_silent_robot_is_still_given_up(self):
        """The first HEARTBEATs came, then nothing more: the connection is dead, not slow."""
        robot = self.robot('tcp_server')
        drive = self.drive('tcp_client', robot.typed, tcp_stale_reconnect_s=1.5)
        self.assertTrue(wait_for(lambda: drive.link._check is not None and drive.link._check.sources, 3))
        robot.outage(30)
        self.assertTrue(wait_for(lambda: 'tcp_stale' in [code for code, _text in drive.hints], 4), drive.hints)

    def test_the_list_asks_the_typed_address_until_it_is_sure(self):
        robot = self.robot('udp_wait')
        found = RobotList(self.net.port, 'udp_client', bind_host='127.0.0.1', typed=self.net.settings('udp', robot.typed),
                          typed_s=1.5)
        self.addCleanup(found.close)
        self.assertTrue(wait_for(lambda: found.answered, SURE_AFTER_S + 3))
        self.assertFalse(any(robot.received().get(k) for k in CONTROL))

    def test_the_check_of_the_form_waits_for_the_decision(self):
        robot = self.robot('udp_wait')
        found = autodetect.check_connection(self.net.settings('udp', robot.typed), AutodetectSettings(timeout_s=2.0))
        self.assertTrue(found.found, found.reasons)
        self.assertLess(found.elapsed_s, SURE_AFTER_S + 3)


del LinkCase             # its own tests run in their module
