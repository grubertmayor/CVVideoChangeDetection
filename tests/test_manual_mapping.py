"""S6.8.1: manual channel roles — robot_setup --manual / --show / --forget, validation, teleop uses the mapping."""
import json
import os
import tempfile

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_rc_override import config_for


class ManualMappingTest(WatchdogTestCase):
    def setUp(self):
        from robot import rc_override
        self.rc = rc_override
        self.params = sets.passthrough4(RC7_OPTION=153, RC3_MIN=1000, RC3_TRIM=1520, RC3_MAX=2000)

    def test_direct_with_reverse_and_pwm_from_params(self):
        mapping, warnings = self.rc.manual_mapping('direct', {'throttle': [1], 'steering': [3]}, reverse=[3],
                                                   params=self.params)
        self.assertEqual(mapping.source, 'user')
        self.assertFalse(mapping.verified)
        self.assertEqual([(c.rc, c.role, c.reverse, c.pwm_min, c.pwm_trim, c.pwm_max) for c in mapping.channels],
                         [(1, 'throttle', False, 1100, 1500, 1900), (3, 'steering', True, 1000, 1520, 2000)])
        self.assertEqual(mapping.describe(), 'direct: газ RC1; кермо RC3 (реверс)')
        self.assertEqual(warnings, [])

    def test_tank_with_explicit_pwm_and_defaults_without_params(self):
        mapping, _ = self.rc.manual_mapping('tank', {'left': [1, 3], 'right': [5, 6]}, reverse=[3, 6],
                                            pwm={5: (1000, 1500, 2000)}, params={})
        self.assertEqual([(c.rc, c.role, c.reverse, c.pwm_min, c.pwm_max) for c in mapping.channels],
                         [(1, 'left', False, 1000, 2000), (3, 'left', True, 1000, 2000),
                          (5, 'right', False, 1000, 2000), (6, 'right', True, 1000, 2000)])
        self.assertEqual(mapping.describe(), 'tank: ліві RC1, RC3 (реверс); праві RC5, RC6 (реверс)')

    def test_refused(self):
        cases = {'channel twice': ('direct', {'throttle': [1], 'steering': [1]}, {}),
                 'out of range': ('direct', {'throttle': [19], 'steering': [1]}, {}),
                 'zero': ('tank', {'left': [0], 'right': [1]}, {}),
                 'missing role': ('direct', {'throttle': [1]}, {}),
                 'wrong role': ('tank', {'left': [1], 'right': [2], 'throttle': [3]}, {}),
                 'reverse not mapped': ('direct', {'throttle': [1], 'steering': [3]}, {'reverse': [5]}),
                 'pwm not mapped': ('direct', {'throttle': [1], 'steering': [3]}, {'pwm': {5: (1000, 1500, 2000)}}),
                 'bad pwm': ('direct', {'throttle': [1], 'steering': [3]}, {'pwm': {1: (1500, 1500, 2000)}}),
                 'arm switch RC7': ('direct', {'throttle': [7], 'steering': [3]}, {}),
                 'mode channel RC8': ('tank', {'left': [1], 'right': [8]}, {}),
                 'bad mixing': ('car', {'throttle': [1], 'steering': [3]}, {})}
        for name, (mixing, roles, kw) in cases.items():
            with self.subTest(name), self.assertRaises(ValueError) as cm:
                self.rc.manual_mapping(mixing, roles, params=self.params, **kw)
            self.assertTrue(str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            self.rc.manual_mapping('direct', {'throttle': [7], 'steering': [3]}, params=self.params)
        self.assertIn('RC7_OPTION 153', str(cm.exception))
        self.assertIn('--allow-special', str(cm.exception))

    def test_special_channel_allowed_with_a_warning(self):
        mapping, warnings = self.rc.manual_mapping('direct', {'throttle': [7], 'steering': [8]}, params=self.params,
                                                   allow_special=True)
        self.assertEqual([c.rc for c in mapping.channels], [7, 8])
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any('MODE_CH' in w for w in warnings))

    def test_store_delete_and_plan_note_names_the_source(self):
        store = self.rc.RcMappingStore(tempfile.mkdtemp())
        mapping, _ = self.rc.manual_mapping('direct', {'throttle': [1], 'steering': [3]}, params=self.params)
        store.save('k1', mapping)
        store.save('k2', mapping)
        self.assertTrue(store.delete('k1'))
        self.assertFalse(store.delete('k1'))
        self.assertIsNone(store.load('k1'))
        self.assertEqual(store.load('k2'), mapping)
        plan = self.rc.choose_plan('auto', config_for(self.params), mapping)
        self.assertEqual(plan.mapping, mapping)
        self.assertIn('задано вручну', plan.note)
        self.assertIn('не перевірено', plan.note)


class RobotSetupManualTest(WatchdogTestCase):
    def setUp(self):
        from tests.robot_helpers import start_robot
        self.robot = start_robot('--outputs', 'passthrough')
        self.addCleanup(self.robot.stop)
        self.folder = tempfile.mkdtemp()
        self.said = []

    def run_setup(self, *args, answers=()):
        from tools import robot_setup
        answers = list(answers)
        return robot_setup.main(['udp_client', '127.0.0.1', str(self.robot.port), '--mapping-dir', self.folder]
                                + list(args), ask=lambda q: answers.pop(0), say=self.said.append)

    def stored(self):
        with open(os.path.join(self.folder, 'rc_mapping.json'), encoding='utf-8') as f:
            return json.load(f)

    def test_manual_direct_saved_shown_and_forgotten(self):
        from tools import robot_setup
        code = self.run_setup('--manual', 'direct', '--throttle', '1', '--steering', '3', '--reverse', '3',
                              '--pwm', '1:1000:1500:2000')
        self.assertEqual(code, robot_setup.EXIT_OK, self.said)
        (key, entry), = self.stored().items()
        self.assertTrue(key.startswith('sysid1-'))
        self.assertEqual((entry['source'], entry['verified'], entry['mixing']), ('user', False, 'direct'))
        self.assertEqual([(c['rc'], c['role'], c['reverse'], c['pwm_min']) for c in entry['channels']],
                         [(1, 'throttle', False, 1000), (3, 'steering', True, 1100)])
        text = '\n'.join(self.said)
        self.assertIn('газ RC1; кермо RC3 (реверс)', text)
        self.assertIn(os.path.join(self.folder, 'rc_mapping.json'), text)
        self.assertIn('--check', text)                                     # what to do next
        self.said.clear()
        self.assertEqual(self.run_setup('--forget', answers=['ні']), robot_setup.EXIT_NOT_DONE)
        self.assertIn(key, self.stored())
        self.assertEqual(self.run_setup('--forget', answers=['так']), robot_setup.EXIT_OK)
        self.assertNotIn(key, self.stored())
        self.assertEqual(self.run_setup('--show'), robot_setup.EXIT_NOT_DONE)
        self.assertTrue(any('немає' in t for t in self.said), self.said)

    def test_show_keeps_the_hand_made_mapping_unchanged(self):
        """The mapping the user wrote with RcMappingStore().save(...) on robot1 is shown as it is."""
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        from tools import robot_setup
        self.assertEqual(self.run_setup('--show'), robot_setup.EXIT_NOT_DONE)       # also learns the key
        key = [t for t in self.said if t.startswith('Ключ робота: ')][0].split(': ', 1)[1]
        self.assertTrue(key.startswith('sysid1-'), key)
        RcMappingStore(self.folder).save(key, RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900),
                                                                   ChannelMap(1, 'steering', 1100, 1500, 1900)),
                                                        source='user'))
        path = os.path.join(self.folder, 'rc_mapping.json')
        with open(path, 'rb') as f:
            before = f.read()
        self.said.clear()
        self.assertEqual(self.run_setup('--show'), robot_setup.EXIT_OK)
        text = '\n'.join(self.said)
        self.assertIn('direct: газ RC3; кермо RC1', text)
        self.assertIn('задано вручну', text)
        self.assertIn('RC3 газ: 1100 / 1500 / 1900', text)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), before)

    def test_bad_manual_arguments(self):
        from tools import robot_setup
        for args in (['--manual', 'direct', '--throttle', '1'],                       # no steering
                     ['--manual', 'tank', '--left', '1', '--right', '1'],              # twice
                     ['--manual', 'direct', '--throttle', '1', '--steering', 'x'],
                     ['--manual', 'direct', '--throttle', '1', '--steering', '3', '--pwm', '1:1500'],
                     ['--manual', 'tank', '--throttle', '1', '--steering', '3'],       # roles of direct
                     ['--throttle', '1'],                                              # roles without --manual
                     ['--show', '--forget']):
            with self.subTest(args):
                self.assertEqual(robot_setup.main(['udp_client', 'h', '1'] + args, ask=input, say=self.said.append),
                                 robot_setup.EXIT_SETUP)

    def test_special_channel_needs_allow_special(self):
        from tools import robot_setup
        self.robot.params['RC7_OPTION'] = 153
        code = self.run_setup('--manual', 'direct', '--throttle', '7', '--steering', '3')
        self.assertEqual(code, robot_setup.EXIT_SETUP)
        self.assertTrue(any('RC7_OPTION 153' in t for t in self.said), self.said)
        self.assertFalse(os.path.exists(os.path.join(self.folder, 'rc_mapping.json')))
        code = self.run_setup('--manual', 'direct', '--throttle', '7', '--steering', '3', '--allow-special')
        self.assertEqual(code, robot_setup.EXIT_OK, self.said)


class ParseRolesTest(WatchdogTestCase):
    def test_parse(self):
        from tools import robot_setup
        args = robot_setup.parse_args(['udp_client', 'h', '1', '--manual', 'tank', '--left', '1,3', '--right', '5,6',
                                       '--reverse', '3,6', '--pwm', '1:1100:1500:1900', '--pwm', '5:1000:1500:2000'])
        self.assertEqual(args.roles, {'left': [1, 3], 'right': [5, 6]})
        self.assertEqual(args.reverse_list, [3, 6])
        self.assertEqual(args.pwm_map, {1: (1100, 1500, 1900), 5: (1000, 1500, 2000)})
