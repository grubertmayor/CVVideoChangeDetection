"""S6.10.1: robot profiles — a name instead of an address in every robot tool."""
import json
import os
import tempfile
from unittest import mock

from tests import WatchdogTestCase

HOST, PORT = '100.64.0.10', 15760


def _store(folder=None):
    from robot.robot_profiles import ProfileStore
    return ProfileStore(folder or tempfile.mkdtemp())


def _add(store, name='robot1', transport='tcp_client', host=HOST, port=PORT, sysid=0):
    from robot.robot_profiles import RobotProfile
    return store.add(RobotProfile(name, transport, host, port, sysid))


class ResolveTest(WatchdogTestCase):
    def test_name_resolves_to_its_connection(self):
        from robot.robot_profiles import resolve
        store = _store()
        _add(store, sysid=3)
        got = resolve(['robot1'], store, target_sysid=0)
        self.assertEqual((got.settings.transport, got.settings.host, got.settings.port, got.settings.target_sysid,
                          got.settings.expected_sysid), ('tcp_client', HOST, PORT, 0, 3))      # S17: it filters nothing
        self.assertEqual((got.name, got.hint), ('robot1', None))
        self.assertEqual(resolve(['robot1'], store, target_sysid=7).settings.target_sysid, 7)    # --sysid wins

    def test_unknown_name_lists_the_known_ones(self):
        from robot.robot_profiles import resolve
        store = _store()
        _add(store)
        _add(store, 'robot2', port=PORT + 1)
        with self.assertRaises(ValueError) as caught:
            resolve(['robot3'], store)
        text = str(caught.exception)
        self.assertIn('профіль «robot3» не знайдено', text)
        self.assertIn('robot1, robot2', text)
        with self.assertRaises(ValueError) as caught:
            resolve(['robot1'], _store())
        self.assertIn('профілів ще немає', str(caught.exception))

    def test_raw_connection_still_works_and_hints_once(self):
        from robot.robot_profiles import resolve
        store = _store()
        got = resolve(['tcp_client', HOST, str(PORT)], store)
        self.assertEqual((got.settings.host, got.settings.port, got.name), (HOST, PORT, None))
        self.assertIn('збережіть профіль: pixi run robot_profile add <назва> tcp_client 100.64.*.* ****', got.hint)
        self.assertNotIn(HOST, got.hint)
        self.assertNotIn(str(PORT), got.hint)
        self.assertEqual(resolve(['tcp:{}:{}'.format(HOST, PORT)], store).settings.port, PORT)
        _add(store)
        got = resolve(['tcp_client', HOST, str(PORT)], store)          # a saved robot: under its name, no hint
        self.assertEqual((got.name, got.hint), ('robot1', None))

    def test_missing_and_corrupt_file_give_an_empty_store(self):
        store = _store()
        self.assertEqual(store.all(), {})
        self.assertIsNone(store.warning)
        with open(store.path, 'w', encoding='utf-8') as f:
            f.write('{not json')
        with self.assertLogs('robot.robot_profiles', 'WARNING'):
            self.assertEqual(store.all(), {})
        self.assertIn('не читається', store.warning)
        with self.assertLogs('robot.robot_profiles', 'WARNING'):
            _add(store)                                  # the bad file is kept aside, never silently lost
        self.assertEqual(sorted(store.all()), ['robot1'])
        backups = [n for n in os.listdir(os.path.dirname(store.path)) if '.bad-' in n]
        self.assertEqual(len(backups), 1)
        with open(store.path, 'w', encoding='utf-8') as f:
            json.dump({'version': 99, 'profiles': {}}, f)
        with self.assertLogs('robot.robot_profiles', 'WARNING'):
            self.assertEqual(store.all(), {})
        self.assertIn('версія формату 99', store.warning)

    def test_names_that_look_like_connections_are_refused(self):
        from robot.robot_profiles import check_name
        for bad in ('tcp_client', 'udp', 'a b', 'tcp:x', '', '-x', 'x' * 41):
            with self.assertRaises(ValueError, msg=bad):
                check_name(bad)
        self.assertEqual(check_name('robot1'), 'robot1')
        self.assertEqual(check_name('ровер-2'), 'ровер-2')

    def test_cameras_are_stored_for_the_ui(self):
        from robot.robot_profiles import Camera, RobotProfile
        store = _store()
        store.add(RobotProfile('robot1', 'udp_client', HOST, PORT, cameras=(Camera('front', 'rtsp://cam/1', 'main'),)))
        self.assertEqual(store.all()['robot1'].cameras, (Camera('front', 'rtsp://cam/1', 'main'),))


class ProfileToolTest(WatchdogTestCase):
    def run_tool(self, *args, answers=()):
        from tools import robot_profile
        answers = list(answers)
        said = []
        code = robot_profile.main(['--mapping-dir', self.folder] + list(args), say=said.append,
                                  ask=lambda q: answers.pop(0))
        return code, '\n'.join(said)

    def setUp(self):
        self.folder = tempfile.mkdtemp()

    def test_add_list_show_rename_remove(self):
        from tools import robot_profile as tool
        code, text = self.run_tool('add', 'robot1', 'tcp_client', HOST, str(PORT))
        self.assertEqual(code, tool.EXIT_OK, text)
        self.assertIn('pixi run teleop robot1', text)
        code, text = self.run_tool('add', 'robot1', 'udp_client', HOST, '14550')
        self.assertEqual(code, tool.EXIT_NOT_DONE)
        self.assertIn('уже є', text)
        self.run_tool('add', 'robot2', 'udp:{}:14550'.format(HOST), '--sysid', '2', '--notes', 'запасний')
        code, text = self.run_tool('list')
        self.assertEqual(code, tool.EXIT_OK)
        self.assertIn('robot1', text)
        self.assertIn('robot2', text)
        self.assertIn('tcp_client 100.64.*.* ****', text)
        self.assertIn('udp_listen — 14550', text)  # Public default when used as the local port.
        for secret in (HOST, str(PORT)):
            self.assertNotIn(secret, text)
        code, text = self.run_tool('show', 'robot2')
        self.assertEqual(code, tool.EXIT_OK)
        self.assertIn('запасний', text)
        self.assertIn('ще не підключались', text)
        code, text = self.run_tool('show', 'nope')
        self.assertEqual(code, tool.EXIT_NOT_DONE)
        self.assertIn('robot1, robot2', text)
        self.assertEqual(self.run_tool('rename', 'robot2', 'spare')[0], tool.EXIT_OK)
        self.assertEqual(self.run_tool('remove', 'spare', answers=['ні'])[0], tool.EXIT_NOT_DONE)
        self.assertEqual(self.run_tool('remove', 'spare', answers=['так'])[0], tool.EXIT_OK)
        self.assertEqual(sorted(_store(self.folder).all()), ['robot1'])

    def test_show_names_the_robot_and_its_mapping(self):
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        from robot.vehicle_config import IdentityStore
        self.run_tool('add', 'robot1', 'tcp_client', HOST, str(PORT))
        IdentityStore(self.folder).remember('{}:{}'.format(HOST, PORT), 1, '00000000feed0001')
        RcMappingStore(self.folder).save('sysid1-00000000feed0001', RcMapping(
            'direct', (ChannelMap(3, 'throttle'), ChannelMap(1, 'steering')), verified=True, source='stand_test'))
        _code, text = self.run_tool('show', 'robot1')
        self.assertIn('робот sysid1-00000000feed0001: мапінг RC direct: газ RC3; кермо RC1', text)
        self.assertIn('перевірено на підставці', text)


class ToolsAcceptProfileNamesTest(WatchdogTestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        _add(_store(self.folder), sysid=1)
        patcher = mock.patch.dict(os.environ, {'FRAMEGUARD_ROBOT_SETTINGS_DIR': self.folder})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_teleop_mav_probe_robot_setup(self):
        from tools import mav_probe, robot_setup, teleop
        for args in (teleop.parse_args(['robot1']), mav_probe.parse_args(['robot1']),
                     robot_setup.parse_args(['robot1', '--show'])):
            self.assertEqual((args.settings.host, args.settings.port, args.settings.expected_sysid), (HOST, PORT, 1))
            self.assertEqual(args.profile, 'robot1')
        args = teleop.parse_args(['tcp_client', '127.0.0.1', '5762'])
        self.assertIsNone(args.profile)
        self.assertIn('збережіть профіль', args.profile_hint)

    def test_unknown_profile_is_a_setup_error(self):
        from tools import mav_probe, teleop
        self.assertEqual(teleop.main(['robot9'], write=lambda text: None, keys=None), teleop.EXIT_SETUP)
        self.assertEqual(mav_probe.main(['robot9'], out=lambda line: None), mav_probe.EXIT_SETUP)


class SameRobotTwoProfilesTest(WatchdogTestCase):
    def test_two_profiles_of_one_robot_share_its_key(self):
        """The mapping belongs to the robot (board uid): 127.0.0.1 and localhost reach the same board."""
        from tests.robot_helpers import start_robot
        from tools import robot_setup
        robot = start_robot('--outputs', 'passthrough')
        self.addCleanup(robot.stop)
        folder = tempfile.mkdtemp()
        store = _store(folder)
        _add(store, 'a', 'udp_client', '127.0.0.1', robot.port)
        _add(store, 'b', 'udp_client', 'localhost', robot.port)
        keys = []
        for name in ('a', 'b'):
            said = []
            robot_setup.main([name, '--mapping-dir', folder, '--show'], ask=lambda q: '', say=said.append)
            keys.append(next(t for t in said if t.startswith('Ключ робота: ')))
        self.assertEqual(keys[0], keys[1])
        self.assertNotIn('127.0.0.1', keys[0])          # the board uid, not the address


class ReviewFixesTest(WatchdogTestCase):
    def _write(self, store, profiles):
        os.makedirs(os.path.dirname(store.path), exist_ok=True)
        with open(store.path, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'profiles': profiles}, f)

    def test_a_bad_entry_is_skipped_not_lost(self):
        store = _store()
        good = {'transport': 'tcp_client', 'host': HOST, 'port': PORT}
        self._write(store, {'robot1': good, 'robot2': dict(good, cameras=[{'name': 'c', 'url': 'u', 'role': 'aux'}]),
                            'robot3': 'tcp_client 1.2.3.4 5760'})
        with self.assertLogs('robot.robot_profiles', 'WARNING'):
            self.assertEqual(sorted(store.all()), ['robot1'])
        with self.assertLogs('robot.robot_profiles', 'WARNING'):
            _add(store, 'robot4', port=PORT + 4)
        folder = os.path.dirname(store.path)
        backup, = [n for n in os.listdir(folder) if '.bad-' in n]
        with open(os.path.join(folder, backup), encoding='utf-8') as f:
            self.assertIn('robot2', json.load(f)['profiles'])           # the skipped entries survive in the copy

    def test_unknown_name_names_the_file_problem(self):
        from robot.robot_profiles import resolve
        store = _store()
        os.makedirs(os.path.dirname(store.path), exist_ok=True)
        with open(store.path, 'w', encoding='utf-8') as f:
            f.write('{"version": 1, "profiles": {},}')
        with self.assertLogs('robot.robot_profiles', 'WARNING'), self.assertRaises(ValueError) as caught:
            resolve(['robot1'], store)
        self.assertIn('не читається', str(caught.exception))

    def test_one_quoted_connection_still_parses(self):
        from robot.robot_profiles import resolve
        got = resolve(['tcp_client 127.0.0.1 5762'], _store())
        self.assertEqual((got.settings.transport, got.settings.port), ('tcp_client', 5762))

    def test_show_lists_a_mapping_saved_under_the_address_key(self):
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        from tools import robot_profile
        folder = tempfile.mkdtemp()
        _add(_store(folder))
        RcMappingStore(folder).save('sysid1-{}:{}'.format(HOST, PORT), RcMapping(
            'direct', (ChannelMap(3, 'throttle'), ChannelMap(1, 'steering')), source='user'))
        said = []
        robot_profile.main(['--mapping-dir', folder, 'show', 'robot1'], say=said.append)
        self.assertTrue(any('мапінг RC direct: газ RC3' in t for t in said), said)
