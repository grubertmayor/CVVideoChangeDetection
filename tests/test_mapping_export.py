"""S6.10.5: robot_setup --export / --import (the RC mapping), robot_profile export / import (profiles)."""
import dataclasses
import json
import os
import tempfile

from tests import WatchdogTestCase
from tests import robot_param_sets as sets

HOST, PORT, UID = '100.64.1.204', 15760, '00000000c0ffee01'


class MappingExportTest(WatchdogTestCase):
    def setUp(self):
        from robot import privacy
        from robot.rc_override import RcMappingStore
        from robot.robot_profiles import ProfileStore, RobotProfile
        from robot.vehicle_config import ConfigCache, IdentityStore
        from tests.test_stand_check import tank_mapping
        privacy.reset()
        self.addCleanup(privacy.reset)
        self.folder = tempfile.mkdtemp()
        ProfileStore(self.folder).add(RobotProfile('robot1', 'tcp_client', HOST, PORT, notes='4 колеса, ESC 30 A'))
        IdentityStore(self.folder).remember('{}:{}'.format(HOST, PORT), 1, UID)
        self.mapping = dataclasses.replace(tank_mapping(), verified=True, source='stand_test')
        RcMappingStore(self.folder).save('sysid1-' + UID, self.mapping)
        ConfigCache(self.folder).save('sysid1-' + UID, dict(sets.passthrough4(), SERVO_RC_FS_MSK=53), 'ArduRover')
        self.file = os.path.join(self.folder, 'robot1_mapping.json')

    def setup(self, *args, ask=None):
        from tools import robot_setup
        said = []
        code = robot_setup.main(list(args) + ['--mapping-dir', self.folder], ask=ask or (lambda q: 'ні'),
                                say=said.append)
        return code, '\n'.join(said)

    def read(self):
        with open(self.file, encoding='utf-8') as f:
            return f.read()

    def test_export_without_addresses_and_uids(self):
        from robot.mapping_transfer import FILE_FORMAT, FILE_VERSION
        from tools import robot_setup
        code, text = self.setup('robot1', '--export', self.file)             # no robot is running: offline
        self.assertEqual(code, robot_setup.EXIT_OK, text)
        self.assertIn('Адрес, портів і uid плати у файлі немає', text)
        raw = self.read()
        for secret in (HOST, str(PORT), UID, '100.64'):
            self.assertNotIn(secret, raw)
            self.assertNotIn(secret, text)
        data = json.loads(raw)
        self.assertEqual((data['format'], data['version'], data['notes']), (FILE_FORMAT, FILE_VERSION,
                                                                            '4 колеса, ESC 30 A'))
        self.assertEqual(data['params']['SERVO4_FUNCTION'], 56)
        self.assertNotIn('SERVO_RC_FS_MSK', data['params'])                  # the outputs only
        self.assertNotIn('identity', data)

    def test_with_identity_has_the_uid_never_the_address(self):
        code, text = self.setup('robot1', '--export', self.file, '--with-identity')
        data = json.loads(self.read())
        self.assertEqual(data['identity'], {'keys': ['sysid1-' + UID]})
        self.assertNotIn(HOST, self.read())
        self.assertNotIn(str(PORT), self.read())

    def test_round_trip_never_verified(self):
        from robot.mapping_transfer import copied, find_source
        self.setup('robot1', '--export', self.file)
        source = find_source(self.file, self.folder)
        self.assertEqual(source.mapping, self.mapping)                       # exactly what was stored
        copy = copied(source.mapping, source.label)
        self.assertFalse(copy.verified)
        self.assertEqual(copy.origin(), 'скопійовано з robot1_mapping.json, не перевірено')

    def test_import_on_a_robot(self):
        from tests.robot_helpers import start_robot
        from tools import robot_setup
        self.setup('robot1', '--export', self.file)
        robot = start_robot('--outputs', 'passthrough')
        self.addCleanup(robot.stop)
        code, text = self.setup('udp_client', '127.0.0.1', str(robot.port), '--import', self.file)
        self.assertEqual(code, robot_setup.EXIT_OK, text)
        self.assertIn('скопійовано з robot1_mapping.json, не перевірено', text)
        self.assertIn('у цей робот менше прохідних каналів', text)           # compared with the file's params
        with open(os.path.join(self.folder, 'rc_mapping.json'), encoding='utf-8') as f:
            imported = [e for e in json.load(f).values() if e.get('source') == 'copied']
        self.assertEqual([e['verified'] for e in imported], [False])

    def test_old_or_unknown_version_and_wrong_files(self):
        from robot.mapping_transfer import FILE_FORMAT, read_file
        from tools import robot_setup
        for version, expected in ((0, 'версія формату 0'), (2, 'версія формату 2'), (None, 'версія формату None')):
            with open(self.file, 'w', encoding='utf-8') as f:
                json.dump({'format': FILE_FORMAT, 'version': version, 'mapping': self.mapping.to_json()}, f)
            with self.assertRaises(ValueError) as caught:
                read_file(self.file)
            self.assertIn(expected, str(caught.exception))
            self.assertIn('ця програма читає лише 1', str(caught.exception))
        with open(self.file, 'w', encoding='utf-8') as f:
            f.write('{"profiles": {}}')
        with self.assertRaises(ValueError) as caught:
            read_file(self.file)
        self.assertIn('не мапінг робота', str(caught.exception))
        with open(self.file, 'w', encoding='utf-8') as f:
            f.write('not json')
        with self.assertRaises(ValueError) as caught:
            read_file(self.file)
        self.assertIn('не JSON', str(caught.exception))
        code, _ = self.setup('robot1', '--import', os.path.join(self.folder, 'missing.json'))
        self.assertEqual(code, robot_setup.EXIT_SETUP)

    def test_existing_file_asks_and_bad_combinations(self):
        from tools import robot_setup
        with open(self.file, 'w', encoding='utf-8') as f:
            f.write('keep')
        code, text = self.setup('robot1', '--export', self.file, ask=lambda q: 'ні')
        self.assertEqual(code, robot_setup.EXIT_NOT_DONE)
        self.assertEqual(self.read(), 'keep')
        code, _ = self.setup('robot1', '--export', self.file, ask=lambda q: 'так')
        self.assertEqual(code, robot_setup.EXIT_OK)
        for extra in (['--check'], ['--copy-from', 'robot1'], ['--show']):
            code, _ = self.setup('robot1', '--export', self.file, *extra)
            self.assertEqual(code, robot_setup.EXIT_SETUP, extra)
        code, _ = self.setup('robot1', '--with-identity')
        self.assertEqual(code, robot_setup.EXIT_SETUP)


class ReviewFixesTest(WatchdogTestCase):
    def setUp(self):
        from robot import privacy
        privacy.reset()
        self.addCleanup(privacy.reset)
        self.folder = tempfile.mkdtemp()

    def test_sysid_and_only_the_chosen_uid(self):
        from robot.rc_override import RcMappingStore
        from robot.vehicle_config import IdentityStore
        from tests.test_stand_check import direct_mapping, tank_mapping
        from tools import robot_setup
        address = '{}:{}'.format(HOST, PORT)
        IdentityStore(self.folder).remember(address, 1, 'aaaa')
        IdentityStore(self.folder).remember(address, 2, 'bbbb')
        RcMappingStore(self.folder).save('sysid1-aaaa', tank_mapping())
        RcMappingStore(self.folder).save('sysid2-bbbb', direct_mapping())
        path = os.path.join(self.folder, 'm.json')
        said = []
        code = robot_setup.main(['tcp_client', HOST, str(PORT), '--sysid', '2', '--export', path, '--with-identity',
                                 '--mapping-dir', self.folder], ask=lambda q: 'так', say=said.append)
        self.assertEqual(code, robot_setup.EXIT_OK, said)
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        self.assertEqual(data['mapping']['mixing'], 'direct')
        self.assertEqual(data['identity'], {'keys': ['sysid2-bbbb']})

    def test_unknown_params_stay_unknown(self):
        from robot.mapping_transfer import Source, export_data, find_source, write_file
        from tests.test_stand_check import tank_mapping
        path = os.path.join(self.folder, 'm.json')
        write_file(path, export_data(Source(tank_mapping(), 'robot1')))
        self.assertIsNone(find_source(path, self.folder).params)

    def test_a_failed_write_leaves_no_tmp(self):
        from robot.mapping_transfer import write_file
        path = os.path.join(self.folder, 'p.json')
        with self.assertRaises(TypeError):
            write_file(path, {'bad': object()})
        self.assertEqual(os.listdir(self.folder), [])

    def test_import_errors_never_show_the_host(self):
        from tools import robot_profile
        path = os.path.join(self.folder, 'p.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'format': 'frameguard-robot-profiles', 'version': 1,
                       'profiles': {'r1': {'transport': 'tcp_client', 'host': 'rover-lan', 'port': 99999}}}, f)
        said = []
        robot_profile.main(['--mapping-dir', self.folder, 'import', path], say=said.append, ask=lambda q: 'ні')
        text = '\n'.join(said)
        self.assertIn('«r1» не додано', text)
        self.assertNotIn('rover-lan', text)
        self.assertNotIn('99999', text)


class ProfileExportTest(WatchdogTestCase):
    def setUp(self):
        from robot import privacy
        from robot.robot_profiles import Camera, ProfileStore, RobotProfile
        privacy.reset()
        self.addCleanup(privacy.reset)
        self.folder = tempfile.mkdtemp()
        ProfileStore(self.folder).add(RobotProfile('robot1', 'tcp_client', HOST, PORT, sysid=1, notes='перший',
                                                   cameras=(Camera('front', 'rtsp://u:p@100.64.1.9:554/s', 'main'),)))
        self.file = os.path.join(self.folder, 'profiles.json')

    def run_tool(self, *args, folder=None, ask=lambda q: 'ні'):
        from tools import robot_profile
        said = []
        code = robot_profile.main(['--mapping-dir', folder or self.folder] + list(args), say=said.append, ask=ask)
        return code, '\n'.join(said)

    def test_without_addresses_by_default(self):
        from tools import robot_profile
        code, text = self.run_tool('export', self.file)
        self.assertEqual(code, robot_profile.EXIT_OK, text)
        with open(self.file, encoding='utf-8') as f:
            raw = f.read()
        for secret in (HOST, str(PORT), 'rtsp://', '100.64'):
            self.assertNotIn(secret, raw)
        other = tempfile.mkdtemp()
        code, text = self.run_tool('import', self.file, folder=other)
        self.assertEqual(code, robot_profile.EXIT_NOT_DONE)
        self.assertIn('у файлі немає адреси — додайте: pixi run robot_profile add robot1 tcp_client <адреса> <порт> '
                      '--sysid 1', text)

    def test_with_addresses_warns_and_round_trips(self):
        from robot.robot_profiles import ProfileStore
        from tools import robot_profile
        code, text = self.run_tool('export', self.file, '--with-addresses')
        self.assertEqual(code, robot_profile.EXIT_OK)
        self.assertIn('УВАГА: у файлі справжні адреси', text)
        self.assertNotIn(HOST, text)                                         # the console stays masked
        other = tempfile.mkdtemp()
        code, text = self.run_tool('import', self.file, folder=other)
        self.assertEqual(code, robot_profile.EXIT_OK, text)
        self.assertEqual(ProfileStore(other).get('robot1'), ProfileStore(self.folder).get('robot1'))
        code, text = self.run_tool('import', self.file, folder=other)        # exists: refused without --force
        self.assertEqual(code, robot_profile.EXIT_NOT_DONE)
        self.assertIn('уже є', text)
        code, _ = self.run_tool('import', self.file, '--force', folder=other)
        self.assertEqual(code, robot_profile.EXIT_OK)

    def test_unknown_version_and_unknown_name(self):
        from tools import robot_profile
        with open(self.file, 'w', encoding='utf-8') as f:
            json.dump({'format': 'frameguard-robot-profiles', 'version': 7, 'profiles': {}}, f)
        code, text = self.run_tool('import', self.file)
        self.assertEqual(code, robot_profile.EXIT_NOT_DONE)
        self.assertIn('версія формату 7', text)
        code, text = self.run_tool('export', self.file, 'robot9')
        self.assertEqual(code, robot_profile.EXIT_NOT_DONE)
        self.assertIn('robot1', text)                                         # the known names listed
