"""S8.1: a user function = a control on the radio (stored with the joystick mapping) + an output on the robot
(stored per robot identity, aux_outputs.json)."""
import json
import os
import shutil
import tempfile
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_control_input import GUID, Rig, mapping


def aux_mapping():
    """camera_swap (toggle on button 7) as before, лампа toggle on button 8, сирена hold on button 9, режим_світла on
    axis 5 as a 3-position switch, прожектор on the slider axis 0."""
    return mapping(aux={'camera_swap': {'source': {'kind': 'button', 'index': 7}, 'on': [1]},
                        'лампа': {'source': {'kind': 'button', 'index': 8}, 'on': [1], 'button_mode': 'toggle'},
                        'сирена': {'source': {'kind': 'button', 'index': 9}, 'on': [1], 'button_mode': 'hold'}},
                   aux_levels={'режим_світла': {'source': {'kind': 'axis_switch', 'index': 5, 'positions': 3}}},
                   aux_analog={'прожектор': {'source': {'kind': 'axis', 'index': 0}}})


class ControlBindingTest(WatchdogTestCase):
    def test_round_trip_and_kinds(self):
        from robot.control_input import DeviceMapping
        m = aux_mapping()
        again = DeviceMapping.from_dict(json.loads(json.dumps(m.to_dict())))
        self.assertEqual(again.to_dict(), m.to_dict())
        self.assertEqual((again.aux_levels, again.aux_analog), (m.aux_levels, m.aux_analog))
        self.assertEqual({n: m.aux_kind(n) for n in m.aux_names()},
                         {'camera_swap': 'toggle', 'лампа': 'toggle', 'сирена': 'hold', 'режим_світла': 'levels',
                          'прожектор': 'analog'})
        self.assertIsNone(m.aux_kind('нема'))
        self.assertEqual(m.labels()['режим_світла'], 'A5')
        self.assertEqual(m.labels()['прожектор'], 'A0')

    def test_old_file_loads_and_camera_swap_is_unchanged(self):
        from robot.control_input import DeviceMapping
        old = mapping().to_dict()
        old.pop('aux_levels', None)
        old.pop('aux_analog', None)
        m = DeviceMapping.from_dict(old)
        self.assertEqual((m.aux_levels, m.aux_analog), ({}, {}))
        self.assertEqual(m.aux_kind('camera_swap'), 'toggle')

    def test_bad_levels_refused(self):
        from robot.control_input import AuxLevelMap, Source
        with self.assertRaises(ValueError):
            AuxLevelMap(Source('button', 1)).validate()
        with self.assertRaises(ValueError):
            AuxLevelMap(Source('axis_switch', 1, positions=3), order=[0, 0, 2]).validate()
        self.assertEqual(AuxLevelMap(Source('axis_switch', 1, positions=2)).validate().count(), 2)

    def test_states_of_each_kind(self):
        rig = Rig(self, aux_mapping())
        rig.axes[5] = -1.0
        rig.axes[0] = -1.0
        c = rig.connect()
        self.assertEqual(c.aux_values, {'camera_swap': 0.0, 'лампа': 0.0, 'сирена': 0.0, 'режим_світла': 0.0,
                                        'прожектор': 0.0})
        rig.buttons[8] = True                     # toggle: on with the press, stays on after release
        rig.push()
        rig.buttons[8] = False
        c = rig.push()
        self.assertEqual(c.aux_values['лампа'], 1.0)
        rig.buttons[9] = True                     # hold: on only while held
        self.assertEqual(rig.push().aux_values['сирена'], 1.0)
        rig.buttons[9] = False
        self.assertEqual(rig.push().aux_values['сирена'], 0.0)
        self.assertEqual(rig.push(mode=0.0).aux_values['режим_світла'], 0.5)        # level 1 of 0..2
        self.assertEqual(rig.push(mode=1.0).aux_values['режим_світла'], 1.0)
        c = rig.push()
        rig.axes[0] = 0.2
        c = rig.push()
        self.assertAlmostEqual(c.aux_values['прожектор'], 0.6)
        self.assertEqual(c.aux_kinds['прожектор'], 'analog')
        rig.buttons[7] = True                     # camera_swap: as before (S4.x)
        c = rig.push()
        self.assertTrue(c.camera_swapped)
        self.assertEqual(c.aux_values['camera_swap'], 1.0)

    def test_changes_are_operator_requests_with_the_source(self):
        from robot.control_input import AUX
        rig = Rig(self, aux_mapping())
        rig.axes[5] = -1.0
        rig.connect()
        rig.mapper.take_requests()
        rig.buttons[8] = True
        rig.push()
        rig.push(mode=0.0)
        notes = [(r[0], r.source, r.note) for r in rig.mapper.take_requests()]
        self.assertIn((AUX, 'Пульт: B8', 'лампа ON'), notes)
        self.assertIn((AUX, 'Пульт: A5', 'режим_світла: рівень 2 з 3'), notes)

    def test_one_function_one_control(self):
        from robot.control_input import DeviceMapping
        data = aux_mapping().to_dict()
        data['aux_analog']['лампа'] = {'source': {'kind': 'axis', 'index': 1}}
        with self.assertRaises(ValueError):                                  # review S8.1
            DeviceMapping.from_dict(data)

    def test_hold_released_when_the_joystick_goes(self):
        rig = Rig(self, aux_mapping())
        rig.connect()
        rig.buttons[9] = True
        rig.buttons[8] = True
        self.assertEqual(rig.push().aux_values['сирена'], 1.0)
        rig.mapper.on_disconnected(rig.info(), 'test')
        c = rig.mapper.snapshot()
        self.assertEqual((c.aux_values['сирена'], c.aux['сирена']), (0.0, False))     # review S8.1
        self.assertEqual(c.aux_values['лампа'], 1.0)                                  # a toggle keeps its state

    def test_slider_start_is_not_an_operator_action(self):
        from robot.control_input import AUX
        rig = Rig(self, aux_mapping())
        rig.axes[5] = -1.0
        rig.axes[0] = -0.2
        t = time.perf_counter()
        rig.connect()
        for i in range(1, 12):
            rig.push(t=t + i * 0.1)
        self.assertEqual([r for r in rig.mapper.take_requests() if r[0] == AUX], [])   # review S8.1
        rig.axes[0] = 0.6
        for i in range(12, 24):
            rig.push(t=t + i * 0.1)
        self.assertEqual([r.note for r in rig.mapper.take_requests() if r[0] == AUX], ['прожектор 80 %'])

    def test_toggle_not_flipped_by_a_reconnect(self):
        rig = Rig(self, aux_mapping())
        rig.connect()
        rig.buttons[8] = True
        self.assertEqual(rig.push().aux_values['лампа'], 1.0)
        rig.mapper.on_disconnected(rig.info(), 'test')
        self.assertEqual(rig.connect().aux_values['лампа'], 1.0)         # held at the reconnect: no flip


class OutputModelTest(WatchdogTestCase):
    def test_parse_and_values(self):
        from robot.aux_outputs import AuxOutput, parse_output
        lamp = parse_output('лампа', ['rc', '9', '1100', '1900'])
        self.assertEqual((lamp.type, lamp.number, lamp.values, lamp.analog), ('rc', 9, (1100, 1900), False))
        self.assertEqual([lamp.value(f) for f in (0.0, 1.0, 0.5)], [1100, 1900, 1900])
        three = parse_output('режим_світла', ['rc', '10', '1100', '1500', '1900'])
        self.assertEqual([three.value(f) for f in (0.0, 0.5, 1.0, 1.0 / 3)], [1100, 1500, 1900, 1500])
        pan = parse_output('прожектор', ['servo', '10', '1000', '2000'], kind='analog')
        self.assertEqual([pan.value(f) for f in (0.0, 0.25, 1.0)], [1000, 1250, 2000])
        siren = parse_output('сирена', ['relay', '0'])
        self.assertEqual([siren.value(f) for f in (0.0, 1.0)], [0, 1])
        cmd = parse_output('захват', ['command', '31010', '0,0,0,0,0,0,0', '1,0,0,0,0,0,0'])
        self.assertEqual(cmd.value(1.0), (1.0, 0, 0, 0, 0, 0, 0))
        for out in (lamp, three, pan, siren, cmd):
            self.assertEqual(AuxOutput.from_json(out.name, json.loads(json.dumps(out.to_json()))), out)
        self.assertEqual((lamp.verified, lamp.when_disarmed, lamp.stop_off, lamp.startup), (False, True, False,
                                                                                            None))

    def test_bad_outputs_have_ukrainian_errors(self):
        from robot.aux_outputs import parse_output
        bad = [(['rc', '19', '1100', '1900'], 'RC'), (['rc', '9', '1100'], 'PWM'), (['rc', '9', '700', '1900'], '800'),
               (['relay', '0', '1'], 'relay'), (['servo', '0', '1000', '2000'], 'вихід'), (['lamp'], 'тип'),
               (['rc', '9', '1100', '1500', '1900', '2000'], 'PWM'), (['command', 'x'], 'команд')]
        for words, part in bad:
            with self.subTest(words):
                with self.assertRaises(ValueError) as caught:
                    parse_output('лампа', words)
                self.assertIn(part, str(caught.exception))
        with self.assertRaises(ValueError):
            parse_output('прожектор', ['relay', '0'], kind='analog')            # a relay is on / off only
        for name in ('', 'з пробілом', 'x' * 25):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    parse_output(name, ['rc', '9', '1100', '1900'])

    def test_control_and_output_compatibility(self):
        from robot.aux_outputs import compatible, parse_output
        relay = parse_output('сирена', ['relay', '0'])
        self.assertIsNone(compatible('toggle', relay))
        self.assertIsNone(compatible('hold', relay))
        self.assertIn('реле', compatible('analog', relay))
        self.assertIn('реле', compatible('levels', relay))
        self.assertIsNone(compatible('levels', parse_output('р', ['rc', '10', '1100', '1500', '1900'])))


class ValidationTest(WatchdogTestCase):
    def drive(self):
        from robot.rc_override import ChannelMap, RcMapping
        return RcMapping('direct', (ChannelMap(3, 'throttle'), ChannelMap(1, 'steering')), source='user')

    def test_refuses_drive_arm_mode_and_motor_outputs(self):
        from robot.aux_outputs import check_output, parse_output
        params = dict(sets.passthrough4(), RC7_OPTION=153, MODE_CH=8, SERVO9_FUNCTION=70, SERVO10_FUNCTION=53,
                      RC11_OPTION=28, RC12_OPTION=16, RC13_OPTION=81, RC14_OPTION=46)
        cases = [(['rc', '3', '1100', '1900'], 'зайнятий керуванням'),
                 (['rc', '7', '1100', '1900'], 'ARM'),
                 (['rc', '8', '1100', '1900'], 'MODE_CH'),
                 (['servo', '9', '1000', '2000'], 'мотор'),
                 (['servo', '10', '1000', '2000'], 'зайнятий керуванням'),
                 (['rc', '12', '1100', '1900'], 'RC12_OPTION 16'),          # review: AUTO is not on a denylist
                 (['rc', '13', '1100', '1900'], 'DISARM'),
                 (['rc', '14', '1100', '1900'], 'RC14_OPTION 46')]
        for words, part in cases:
            with self.subTest(words):
                out = parse_output('лампа', words)
                with self.assertRaises(ValueError) as caught:
                    check_output(out, self.drive(), params)
                self.assertIn(part, str(caught.exception))
                self.assertIn('--allow-special', str(caught.exception))
                warnings = check_output(out, self.drive(), params, allow_special=True)
                self.assertTrue(warnings)
        self.assertEqual(check_output(parse_output('лампа', ['rc', '11', '1100', '1900']), self.drive(), params), [])
        self.assertEqual(check_output(parse_output('лампа', ['rc', '9', '1100', '1900']), None, {}), [])


class StoreTest(WatchdogTestCase):
    def test_per_robot_file_and_bad_entries(self):
        from robot.aux_outputs import AUX_FILE, AuxOutputStore, parse_output
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        store = AuxOutputStore(folder)
        self.assertEqual(store.load('k1'), {})
        lamp = parse_output('лампа', ['rc', '9', '1100', '1900'])
        store.save('k1', lamp)
        store.save('k2', parse_output('сирена', ['relay', '0']))
        self.assertEqual(store.load('k1'), {'лампа': lamp})
        self.assertEqual(os.path.basename(store.path), AUX_FILE)
        self.assertTrue(store.remove('k1', 'лампа'))
        self.assertFalse(store.remove('k1', 'лампа'))
        self.assertEqual(set(store.load('k2')), {'сирена'})
        with open(store.path, 'w', encoding='utf-8') as f:
            json.dump({'k3': {'добре': lamp.to_json(), 'погане': {'type': 'rc', 'number': 99, 'values': [1, 2]}}}, f)
        self.assertEqual(set(store.load('k3')), {'добре'})                  # the bad entry ignored (logged)
        with open(store.path, 'w', encoding='utf-8') as f:
            json.dump({'k3': {'рядок': 'rc 9'}, 'k4': 'не словник'}, f)
        self.assertEqual(store.load('k3'), {})                                # review: no AttributeError
        store.save('k4', lamp)
        self.assertEqual(store.load('k4'), {'лампа': lamp})
        with open(store.path, 'w', encoding='utf-8') as f:
            f.write('{broken')
        self.assertEqual(store.load('k3'), {})
        for write in (lambda: store.save('k1', lamp), lambda: store.remove('k1', 'лампа'),
                      lambda: store.replace('k1', {})):
            with self.assertRaises(ValueError) as caught:                    # review: never wipes the others
                write()
            self.assertIn('нічого не записано', str(caught.exception))
        with open(store.path, encoding='utf-8') as f:
            self.assertEqual(f.read(), '{broken')
