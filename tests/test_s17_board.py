"""S17 D: the board a profile's robot has: robot.known_board (the memory and the rule), the profile it belongs to and the
teleop tool that asks the operator."""
import dataclasses
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.test_control_input import ARM, GUID, STR, THR, TX12, mapping
from tests.test_robot_link import wait_for
from tests.test_s17_link import LinkCase
from robot.known_board import OTHER_BOARD, PROMPTS, UNREAD_BOARD, WAIT_BOARD, BoardGuard, Known, KnownRobots
from robot.robot_profiles import ProfileStore, RobotProfile
from robot.vehicle_config import IdentityStore


class GuardTest(unittest.TestCase):
    """The rule alone, with a simulated clock."""

    def test_the_first_board_is_learned_without_a_question(self):
        guard = BoardGuard('')
        guard.connected(0.0)
        self.assertIsNone(guard.refused(0.0))
        self.assertTrue(guard.board('aa', 0.5))             # to be stored
        self.assertIsNone(guard.refused(20.0))
        self.assertIsNone(guard.question(20.0))
        self.assertFalse(guard.board('aa', 21.0))           # nothing new

    def test_a_robot_without_a_uid_is_never_blocked(self):
        guard = BoardGuard('')
        guard.connected(0.0)
        self.assertIsNone(guard.refused(60.0))
        self.assertIsNone(guard.question(60.0))

    def test_a_known_board_is_waited_for_then_driven(self):
        guard = BoardGuard('aa')
        guard.connected(0.0)
        self.assertEqual(guard.refused(0.1), WAIT_BOARD)
        self.assertIsNone(guard.question(9.9))
        self.assertFalse(guard.board('aa', 3.0))
        self.assertIsNone(guard.refused(3.0))
        self.assertIsNone(guard.question(60.0))

    def test_another_board_is_refused_until_the_operator_says_so(self):
        guard = BoardGuard('aa')
        guard.connected(0.0)
        self.assertFalse(guard.board('bb', 1.0))            # not stored by itself
        self.assertEqual(guard.refused(1.0), OTHER_BOARD)
        self.assertEqual(guard.question(1.0), OTHER_BOARD)
        guard.declined()
        self.assertEqual(guard.refused(2.0), OTHER_BOARD)
        self.assertIsNone(guard.question(2.0))              # not again by itself
        guard.asked_to_arm()
        self.assertEqual(guard.question(3.0), OTHER_BOARD)
        self.assertEqual(guard.confirmed(), 'bb')           # to be stored
        self.assertIsNone(guard.refused(4.0))
        guard.board('aa', 5.0)                              # the old one is now the other one
        self.assertEqual(guard.refused(5.0), OTHER_BOARD)

    def test_a_board_that_cannot_be_read_is_asked_about_after_ten_seconds(self):
        guard = BoardGuard('aa')
        guard.connected(100.0)
        self.assertIsNone(guard.question(109.9))
        self.assertEqual(guard.refused(109.9), WAIT_BOARD)
        self.assertEqual(guard.question(110.0), UNREAD_BOARD)
        self.assertEqual(guard.refused(110.0), UNREAD_BOARD)
        self.assertEqual(guard.confirmed(), '')             # nothing to store: the known board stays known
        self.assertIsNone(guard.refused(111.0))
        guard.connected(200.0)                              # once per session: a reconnect asks nothing
        self.assertIsNone(guard.refused(200.0))
        self.assertIsNone(guard.question(300.0))
        guard.board('bb', 301.0)                            # ... but a board that is read is believed
        self.assertEqual(guard.refused(301.0), OTHER_BOARD)

    def test_a_reconnect_in_a_session_drives_at_once(self):
        guard = BoardGuard('aa')
        guard.connected(0.0)
        guard.board('aa', 1.0)
        guard.connected(50.0)
        self.assertIsNone(guard.refused(50.0))
        guard.board('bb', 52.0)
        self.assertEqual(guard.refused(52.0), OTHER_BOARD)
        guard.board('aa', 60.0)                             # the right one is back
        self.assertIsNone(guard.refused(60.0))
        self.assertIsNone(guard.question(60.0))


class FolderCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)


class MemoryTest(FolderCase):
    def test_each_profile_has_its_own_file(self):
        store = KnownRobots(self.folder)
        self.assertIsNone(store.get('p1'))
        store.update('p1', uid='aa', sysid=1, mav_type=10, method='udp_client')
        store.update('p2', uid='bb', sysid=1)
        store.update('p1', uid='cc')
        again = KnownRobots(self.folder)
        self.assertEqual(again.get('p1'), Known('cc', 1, 10, 'udp_client'))
        self.assertEqual(again.get('p2').uid, 'bb')
        again.forget('p1')
        again.forget('p1')
        self.assertIsNone(store.get('p1'))
        self.assertEqual(store.get('p2').uid, 'bb')

    def test_a_damaged_file_is_no_crash_and_a_name_is_no_path(self):
        store = KnownRobots(self.folder)
        store.update('p1', uid='aa')
        path = store.path('p1')
        for text in ('{', '[]', '{"uid": 5, "sysid": "x"}'):
            with open(path, 'w', encoding='utf-8') as f:
                f.write(text)
            known = KnownRobots(self.folder).get('p1')
            self.assertIn(known, (None, Known()))
        for bad in ('../x', 'a/b', '', None):
            self.assertIsNone(store.get(bad))
            store.update(bad, uid='zz')
            store.forget(bad)
        self.assertEqual(os.listdir(os.path.dirname(path)), [os.path.basename(path)])


class ProfileTest(FolderCase):
    def setUp(self):
        super().setUp()
        self.store = ProfileStore(self.folder)
        self.known = KnownRobots(self.folder)
        self.store.add(RobotProfile('robot1', 'udp', '100.64.0.10', 14550))
        self.known.update(self.ident(), uid='aa', sysid=1)

    def ident(self, name='robot1'):
        return self.store.get(name).ident

    def test_name_cameras_and_notes_keep_the_board(self):
        from robot.cameras import Camera
        before = self.ident()
        self.assertTrue(before)
        self.store.rename('robot1', 'rover')
        profile = self.store.get('rover')
        self.store.add(dataclasses.replace(profile, notes='x', cameras=(Camera('c', 'rtsp://h/1'),),
                                           control=(('rate', 30.0),)), previous=profile)
        self.assertEqual(self.ident('rover'), before)
        # a form builds the profile anew: the same type, IP and port are the same robot
        self.store.add(RobotProfile('rover2', 'udp', '100.64.0.10', 14550), previous=self.store.get('rover'))
        self.assertEqual(self.ident('rover2'), before)
        self.assertEqual(self.known.get(before).uid, 'aa')

    def test_type_ip_and_port_forget_it(self):
        for change in ({'host': '100.64.0.11'}, {'port': 14551}, {'transport': 'tcp_client'}):
            with self.subTest(**change):
                profile = self.store.get('robot1')
                self.known.update(profile.ident, uid='aa')
                self.store.add(dataclasses.replace(profile, **change), previous=profile)
                self.assertNotEqual(self.ident(), profile.ident)
                self.assertIsNone(self.known.get(self.ident()))
                self.assertIsNone(self.known.get(profile.ident))
                self.store.add(profile, previous=self.store.get('robot1'))     # typed back: still from zero
                self.assertIsNone(self.known.get(self.ident()))

    def test_a_profile_that_was_not_saved_keeps_its_board(self):
        """The file is held by another program: the old address stays, so its board must stay known too."""
        profile = self.store.get('robot1')
        with mock.patch('robot.robot_profiles.os.replace', side_effect=PermissionError('held')):
            with self.assertRaises(OSError):
                self.store.add(dataclasses.replace(profile, host='100.64.0.99'), previous=profile)
            with self.assertRaises(OSError):
                self.store.remove('robot1')
        self.assertEqual(self.store.get('robot1').host, '100.64.0.10')
        self.assertEqual(self.known.get(profile.ident).uid, 'aa')

    def test_a_new_profile_with_the_old_data_starts_from_zero(self):
        before = self.ident()
        self.store.remove('robot1')
        self.assertIsNone(self.known.get(before))
        self.store.add(RobotProfile('robot1', 'udp', '100.64.0.10', 14550))
        self.assertNotEqual(self.ident(), before)

    def test_an_old_file_gets_a_steady_id_without_being_written(self):
        entry = {'transport': 'udp', 'host': '100.64.0.10', 'port': 14550, 'sysid': 1, 'local_port': 14550}
        with open(self.store.path, 'w', encoding='utf-8') as f:
            json.dump({'version': 2, 'profiles': {'a': entry, 'b': dict(entry)}}, f)
        ids = [ProfileStore(self.folder).get(n).ident for n in ('a', 'b', 'a')]
        self.assertEqual(ids[0], ids[2])
        self.assertNotEqual(ids[0], ids[1])
        self.store.rename('a', 'c')
        self.assertEqual(self.ident('c'), ids[0])


class Session:
    """The window's robot process for one profile, in this process: events in a list, a joystick we hold."""

    def __init__(self, case, folder, name='robot1', **known):
        from robot.control_input import MappingStore
        from robot.joystick import FakeJoystickSource
        from robot.teleop_process import make_tool
        from tools import teleop
        MappingStore(folder).save(mapping())
        self.fake = FakeJoystickSource()
        self.fake.plug(**TX12)
        for index, value in ((ARM, -1.0), (THR, 0.0), (STR, 0.0)):
            self.fake.set_axis(GUID, index, value)
        self.events = []
        args = teleop.parse_args([name, '--mapping-dir', folder, '--no-tailscale'])
        self.tool = make_tool(args, self.events.append, joystick_factory=lambda: self.fake)
        self.thread = threading.Thread(target=self.tool.run, daemon=True)
        self.thread.start()
        case.addCleanup(self.close)

    def of(self, kind):
        return [e for e in list(self.events) if e.get('ev') == kind]

    def status(self):
        found = self.of('status')
        return found[-1] if found else {}

    def questions(self):
        """Those about the board; the simulated robot also gets the one about its link loss settings."""
        return [e['prompt'] for e in self.of('question') if e['prompt'] in PROMPTS.values()]

    def arm(self):
        """SF: DISARM -> ARM."""
        self.fake.set_axis(GUID, ARM, -1.0)
        time.sleep(0.3)
        self.fake.set_axis(GUID, ARM, 1.0)

    def close(self):
        self.tool.command({'cmd': 'quit'})
        self.thread.join(10)


class TeleopBoardTest(LinkCase):
    def setUp(self):
        super().setUp()
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.robot = self.net.robot('udp_wait', args=('--prearm-seconds', '0', '--outputs', 'rover'))
        self.net.others(3)
        host, port = self.robot.typed
        ProfileStore(self.folder).add(RobotProfile('robot1', 'udp', host, port, local_port=self.net.port,
                                                   bind_host='127.0.0.1'))
        self.ident = ProfileStore(self.folder).get('robot1').ident
        self.known = KnownRobots(self.folder)

    def session(self):
        return Session(self, self.folder)

    def uid(self):
        known = self.known.get(self.ident)
        return known.uid if known else None

    def drives(self, session, within=8):
        """The operator arms and the wheels turn."""
        self.assertTrue(wait_for(lambda: session.status().get('sending') and not session.status().get('arm_refused'),
                                 within), session.status())
        session.arm()
        self.assertTrue(wait_for(lambda: self.robot.armed, 5), session.status())
        session.fake.set_axis(GUID, THR, 0.6)
        self.assertTrue(wait_for(lambda: self.robot.manual_x > 100, 3), session.status())
        session.fake.set_axis(GUID, THR, 0.0)

    def test_the_first_connection_learns_the_board_without_a_question(self):
        session = self.session()
        self.drives(session)
        self.assertTrue(wait_for(self.uid, 3))
        known = self.known.get(self.ident)
        self.assertEqual((known.sysid, known.method), (1, 'udp_client'))
        self.assertEqual(session.questions(), [])
        session.close()
        self.robot.armed = False
        again = self.session()                                       # the same board: as if nothing were stored
        self.drives(again)
        self.assertEqual(again.questions(), [])
        self.net.check([self.robot])

    def test_another_board_gets_neutral_and_no_arm_until_confirmed(self):
        self.known.update(self.ident, uid='1234', sysid=1)
        session = self.session()
        self.assertTrue(wait_for(session.questions, 8), session.status())
        question = [e for e in session.of('question') if e['prompt'] in PROMPTS.values()][0]
        self.assertIn('За цією адресою інший робот (інша плата)', question['prompt'])
        self.assertEqual((question['yes'], question['yes_no'], question['hold']), ('Так, це мій робот', True, True))
        session.fake.set_axis(GUID, THR, 0.0)
        session.tool.command({'cmd': 'answer', 'prompt': question['prompt'], 'text': ''})      # «Скасувати»
        self.assertTrue(wait_for(lambda: 'інша плата' in (session.status().get('arm_refused') or ''), 3))
        self.assertIn('інша плата', session.status()['why'])
        self.assertEqual(self.uid(), '1234')
        time.sleep(1.0)
        self.assertEqual(len(session.questions()), 1)                # not again by itself
        session.arm()                                                # ARM: refused, and the question is back
        self.assertTrue(wait_for(lambda: len(session.questions()) == 2, 3))
        time.sleep(0.5)
        self.assertFalse(self.robot.armed)
        self.assertEqual(self.robot.manual_x, 0)
        session.tool.command({'cmd': 'answer', 'prompt': question['prompt'], 'text': 'так'})
        self.assertTrue(wait_for(lambda: self.uid() == session.tool.board.known != '1234', 3))
        self.drives(session)
        self.net.check([self.robot])

    def test_the_stand_test_and_the_settings_wait_for_the_right_board_too(self):
        """S arms and turns the wheels, P writes parameters: not on a board the operator has not confirmed."""
        self.known.update(self.ident, uid='1234', sysid=1)
        session = self.session()
        self.assertTrue(wait_for(session.questions, 8), session.status())
        prompt = session.questions()[0]
        session.tool.command({'cmd': 'answer', 'prompt': prompt, 'text': ''})
        self.assertTrue(wait_for(lambda: session.tool._config is not None, 8))
        for cmd in ('stand', 'fix'):
            with self.subTest(cmd=cmd):
                asked = len(session.of('question'))
                session.tool.command({'cmd': cmd})
                time.sleep(0.5)
                self.assertIsNone(session.tool._stand)
                self.assertEqual(len(session.of('question')), asked)
                self.assertIn('інша плата', session.of('line')[-1]['text'])
        self.assertFalse(self.robot.armed)

    def test_a_late_board_ends_the_settings_of_the_wrong_robot(self):
        """Another board answered at this address last time, this time the first questions are lost: the settings are
        looked up under the old board. Once ours says who it is, its own are read."""
        uid = '{:016x}'.format(self.robot.uid)
        self.known.update(self.ident, uid=uid, sysid=1)
        IdentityStore(self.folder).remember('{}:{}'.format(*self.robot.typed), 1, '1234')
        self.robot.answer_version = False
        session = self.session()
        self.assertTrue(wait_for(lambda: session.tool._config is not None and session.tool._config.key.endswith('1234'), 15))
        self.robot.answer_version = True
        self.assertTrue(wait_for(lambda: session.tool.board.verified, 6), session.status())
        self.assertTrue(wait_for(lambda: session.tool._config.key == 'sysid1-' + uid, 8), session.tool._config.key)
        self.drives(session)

    def test_a_board_that_changes_in_a_session_stops_the_robot(self):
        session = self.session()
        self.drives(session)
        self.assertTrue(wait_for(self.uid, 3))
        first = self.uid()
        session.fake.set_axis(GUID, THR, 0.6)
        self.assertTrue(wait_for(lambda: self.robot.manual_x > 100, 3))
        self.robot.mute = True
        self.assertTrue(wait_for(lambda: session.status().get('link') == 'LOST', 6))
        self.robot.uid += 1                                          # another board behind the same address
        self.robot.mute = False
        self.assertTrue(wait_for(lambda: self.robot.manual_x == 0 and session.questions(), 10), session.status())
        self.assertIn('інша плата', session.questions()[0])
        time.sleep(0.5)
        self.assertEqual(self.robot.manual_x, 0)
        self.assertEqual(self.uid(), first)

    def test_a_board_that_does_not_answer_is_asked_about_once(self):
        self.known.update(self.ident, uid='1234', sysid=1)
        self.robot.answer_version = False
        session = self.session()
        self.assertTrue(wait_for(lambda: session.status().get('link') == 'CONNECTED', 8), session.status())
        t0 = time.perf_counter()
        self.assertTrue(wait_for(session.questions, 14))
        self.assertGreater(time.perf_counter() - t0, 8)              # 10 s after the connection
        self.assertIn(WAIT_BOARD, [e.get('arm_refused') for e in session.of('status')])
        self.assertIn('Не вдалося перевірити плату', session.questions()[0])
        session.tool.command({'cmd': 'answer', 'prompt': session.questions()[0], 'text': 'так'})
        self.drives(session)
        self.assertEqual(self.uid(), '1234')                         # the known board stays known
        self.assertEqual(len(session.questions()), 1)

    def test_a_late_answer_closes_the_question(self):
        self.robot.answer_version = False
        session = self.session()
        self.drives(session)                                         # never had a uid: no block
        self.assertEqual(session.questions(), [])
        session.close()
        self.robot.armed = False
        uid = '{:016x}'.format(self.robot.uid)
        self.known.update(self.ident, uid=uid)
        second = self.session()
        self.assertTrue(wait_for(second.questions, 14))
        self.robot.answer_version = True                             # it was only a bad link: still asked for
        self.assertTrue(wait_for(lambda: any('плату робота перевірено' in (e.get('result') or '')
                                             for e in second.of('question_closed')), 5), second.status())
        self.assertTrue(wait_for(lambda: self.uid() == second.tool.board.read, 3))
        self.drives(second)


if __name__ == '__main__':
    unittest.main()
