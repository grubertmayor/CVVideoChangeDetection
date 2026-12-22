"""S6.10.4: robot_setup robot2 --copy-from robot1: the RC mapping copied as unverified; S8.0: it drives at once with
warnings, --check is recommended and marks it verified."""
import json
import os
import tempfile

from tests import WatchdogTestCase
from tests import robot_param_sets as sets


def answers_of(*words):
    queue = list(words)
    return lambda question: queue.pop(0) if queue else 'ні'


class CopyFlowTest(WatchdogTestCase):
    def setUp(self):
        from robot.robot_profiles import ProfileStore, RobotProfile
        from tests.robot_helpers import start_robot
        self.folder = tempfile.mkdtemp()
        self.robot1 = start_robot('--outputs', 'passthrough')
        self.addCleanup(self.robot1.stop)
        self.robot2 = start_robot('--outputs', 'passthrough')
        self.addCleanup(self.robot2.stop)
        store = ProfileStore(self.folder)
        store.add(RobotProfile('robot1', 'udp_client', '127.0.0.1', self.robot1.port))
        # Both robots keep transmitting after disconnect, with the same sysid. Give each its own port.
        from tests.test_robot_link import free_port
        store.add(RobotProfile('robot2', 'udp', '127.0.0.1', self.robot2.port, local_port=free_port()))

    def setup(self, *args, ask=None):
        from tools import robot_setup
        said = []
        code = robot_setup.main(list(args) + ['--mapping-dir', self.folder, '--pulse', '0.3'],
                                ask=ask or answers_of(), say=said.append)
        return code, '\n'.join(said)

    def mappings(self):
        with open(os.path.join(self.folder, 'rc_mapping.json'), encoding='utf-8') as f:
            return json.load(f)

    def robot2_entry(self):
        (key,) = [k for k in self.mappings() if k.endswith('{:x}'.format(0xFA4E0000 + self.robot2.port))]
        return key, self.mappings()[key]

    def test_copy_unverified_arm_allowed_then_check_verifies(self):
        from robot import vehicle_config as vc
        from robot.control_input import MappingStore
        from robot.rc_override import RcMapping, choose_plan
        from tools import robot_setup
        joystick = MappingStore(self.folder).path('0300abcd')
        with open(joystick, 'w', encoding='utf-8') as f:
            f.write('{"marker": 1}')
        code, text = self.setup('robot1', '--manual', 'direct', '--throttle', '3', '--steering', '1')
        self.assertEqual(code, robot_setup.EXIT_OK, text)
        code, text = self.setup('robot2', '--copy-from', 'robot1')
        self.assertEqual(code, robot_setup.EXIT_OK, text)
        self.assertIn('Мапінг robot1: direct: газ RC3; кермо RC1', text)
        self.assertIn('Дуже рекомендовано перевірити на підставці', text)                 # S8.0: not a block
        self.assertIn('pixi run robot_setup robot2 --check', text)
        key, entry = self.robot2_entry()
        self.assertEqual((entry['source'], entry['copied_from'], entry['verified']), ('copied', 'robot1', False))
        self.assertEqual(len(self.mappings()), 2)                            # robot1's own mapping kept
        mapping = RcMapping.from_json(entry)
        config = vc.VehicleConfig(key, 'ArduRover', sets.passthrough2(), (), vc.classify(sets.passthrough2()))
        plan = choose_plan('auto', config, mapping)
        self.assertIsNone(plan.arm_refused)                                   # S8.0: teleop: ARM allowed ...
        self.assertIn('скопійовано з robot1, не перевірено', plan.note)
        self.assertIn('robot_setup <робот> --check', plan.unverified)          # ... with the warning
        with open(joystick, encoding='utf-8') as f:
            self.assertEqual(f.read(), '{"marker": 1}')                       # the joystick mapping untouched
        code, text = self.setup('robot2', '--check', ask=answers_of('так', 'вв', 'нн', 'вн', 'нв'))
        self.assertEqual(code, robot_setup.EXIT_OK, text)
        self.assertIn('Перевірка пройдена', text)
        _key, entry = self.robot2_entry()
        self.assertTrue(entry['verified'])
        self.assertIsNone(choose_plan('auto', config, RcMapping.from_json(entry)).arm_refused)
        self.assertIsNone(choose_plan('auto', config, RcMapping.from_json(entry)).unverified)
        self.assertIn('скопійовано з robot1, перевірено на підставці', RcMapping.from_json(entry).origin())

    def test_overwriting_a_verified_mapping_asks(self):
        from tools import robot_setup
        self.setup('robot1', '--manual', 'tank', '--left', '1', '--right', '3')
        self.setup('robot2', '--copy-from', 'robot1')
        self.setup('robot2', '--check', ask=answers_of('так', 'вв', 'нн', 'вн', 'нв'))
        self.assertTrue(self.robot2_entry()[1]['verified'])
        code, text = self.setup('robot2', '--copy-from', 'robot1', ask=answers_of('ні'))
        self.assertEqual(code, robot_setup.EXIT_NOT_DONE)
        self.assertIn('Не змінено: лишається перевірений мапінг', text)
        self.assertTrue(self.robot2_entry()[1]['verified'])
        asked = []
        code, text = self.setup('robot2', '--copy-from', 'robot1', ask=lambda q: asked.append(q) or 'nfr')
        self.assertEqual(code, robot_setup.EXIT_OK, text)
        self.assertEqual(len(asked), 1)
        self.assertIn('Замінити перевірений мапінг', asked[0])
        self.assertFalse(self.robot2_entry()[1]['verified'])

    def test_copy_onto_itself_and_unknown_sources(self):
        from tools import robot_setup
        self.setup('robot1', '--manual', 'direct', '--throttle', '3', '--steering', '1')
        code, text = self.setup('robot1', '--copy-from', 'robot1')
        self.assertEqual(code, robot_setup.EXIT_NOT_DONE)
        self.assertIn('той самий робот', text)
        with self.assertRaises(SystemExit):                                  # an unknown profile: exit 6 before
            robot_setup.parse_args(['robot2', '--copy-from', 'robot9', '--mapping-dir', self.folder])
        code, _ = self.setup('robot2', '--copy-from', 'robot9')
        self.assertEqual(code, robot_setup.EXIT_SETUP)
        code, _ = self.setup('robot1', '--copy-from', 'robot2')               # robot2 has no mapping yet
        self.assertEqual(code, robot_setup.EXIT_SETUP)


class SourceTest(WatchdogTestCase):
    def test_errors_in_ukrainian(self):
        from robot.mapping_transfer import find_source
        from robot.robot_profiles import ProfileStore, RobotProfile
        folder = tempfile.mkdtemp()
        ProfileStore(folder).add(RobotProfile('robot1', 'udp_client', '127.0.0.1', 14550))
        with self.assertRaises(ValueError) as caught:
            find_source('robot9', folder)
        self.assertIn('robot1', str(caught.exception))                       # the known names listed
        with self.assertRaises(ValueError) as caught:
            find_source('robot1', folder)
        self.assertIn('для robot1 збереженого мапінгу RC немає', str(caught.exception))

    def test_a_raw_connection_and_a_file(self):
        from robot.mapping_transfer import FILE_FORMAT, find_source
        from robot.rc_override import RcMappingStore
        from tests.test_stand_check import tank_mapping
        folder = tempfile.mkdtemp()
        RcMappingStore(folder).save('sysid1-127.0.0.1:14550', tank_mapping())
        source = find_source('udp_client 127.0.0.1 14550', folder)
        self.assertEqual(source.mapping, tank_mapping())
        path = os.path.join(folder, 'robot1_mapping.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'format': FILE_FORMAT, 'version': 1, 'mapping': tank_mapping().to_json(),
                       'params': sets.passthrough4()}, f)
        source = find_source(path, folder)
        self.assertEqual((source.mapping, source.label), (tank_mapping(), 'robot1_mapping.json'))
        self.assertEqual(source.params['SERVO3_FUNCTION'], 55)


class ReviewFixesTest(WatchdogTestCase):
    def test_one_wiring_under_two_keys_is_not_a_conflict(self):
        from robot.mapping_transfer import find_source
        from robot.rc_override import RcMappingStore
        from robot.vehicle_config import IdentityStore
        from tests.test_stand_check import tank_mapping
        import dataclasses
        folder = tempfile.mkdtemp()
        store = RcMappingStore(folder)
        store.save('sysid1-127.0.0.1:14550', tank_mapping())                          # before the uid was read
        verified = dataclasses.replace(tank_mapping(), verified=True, source='stand_test')
        store.save('sysid1-00000000abcd', verified)
        IdentityStore(folder).remember('127.0.0.1:14550', 1, '00000000abcd')
        source = find_source('udp_client 127.0.0.1 14550', folder)
        self.assertEqual(source.mapping, verified)                                    # the verified one
        self.assertEqual(set(source.keys), {'sysid1-127.0.0.1:14550', 'sysid1-00000000abcd'})   # both: self-copy

    def test_a_file_named_like_a_profile_does_not_hide_it(self):
        from robot.mapping_transfer import find_source
        from robot.rc_override import RcMappingStore
        from robot.robot_profiles import ProfileStore, RobotProfile
        from tests.test_stand_check import tank_mapping
        folder = tempfile.mkdtemp()
        ProfileStore(folder).add(RobotProfile('robot1', 'udp_client', '127.0.0.1', 14550))
        RcMappingStore(folder).save('sysid1-127.0.0.1:14550', tank_mapping())
        cwd = os.getcwd()
        os.chdir(folder)
        self.addCleanup(os.chdir, cwd)
        with open('robot1', 'w') as f:
            f.write('ride data')
        self.assertEqual(find_source('robot1', folder).label, 'robot1')

    def test_bad_params_in_a_file_are_ignored(self):
        from robot import vehicle_config as vc
        from robot.mapping_transfer import FILE_FORMAT, compare, find_source
        from tests.test_stand_check import tank_mapping
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'm.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'format': FILE_FORMAT, 'version': 1, 'mapping': tank_mapping().to_json(),
                       'params': {'SERVO1_FUNCTION': 'abc', 'SERVO2_FUNCTION': {'x': 1}, 'SERVO3_FUNCTION': 55,
                                  'SERVO4_FUNCTION': True}}, f)
        source = find_source(path, folder)
        self.assertEqual(source.params, {'SERVO3_FUNCTION': 55})
        compare(source.mapping, source.label, source.params, vc.classify(sets.passthrough4()))       # no exception


class CompareTest(WatchdogTestCase):
    def test_fewer_channels_warns(self):
        from robot import vehicle_config as vc
        from robot.mapping_transfer import compare
        from tests.test_stand_check import tank_mapping
        warnings = compare(tank_mapping(), 'robot1', sets.passthrough4(), vc.classify(sets.passthrough2()), 'robot2')
        text = '\n'.join(warnings)
        self.assertIn('у robot2 менше прохідних каналів (2: RC1, RC3), ніж у мапінгу robot1 (4)', text)
        self.assertIn('канали RC5, RC6 мапінгу не призначено жодному виходу robot2', text)

    def test_method_and_raw_scaled_differences(self):
        from robot import vehicle_config as vc
        from robot.mapping_transfer import compare
        from tests.test_stand_check import direct_mapping
        text = '\n'.join(compare(direct_mapping(), 'robot1', sets.passthrough2(), vc.classify(sets.classic_skid()),
                                 'robot2'))
        self.assertIn('спосіб керування різний: robot1 — RC override, robot2 — MANUAL_CONTROL', text)
        self.assertIn('robot2 керується функціями ровера', text)
        text = '\n'.join(compare(direct_mapping(), 'robot1', sets.passthrough2(), vc.classify(sets.scaled2()),
                                 'robot2'))
        self.assertIn('канали RC1, RC3: в одного робота «сирі»', text)
        self.assertEqual(compare(direct_mapping(), 'robot1', sets.passthrough2(), vc.classify(sets.passthrough2())),
                         [])
