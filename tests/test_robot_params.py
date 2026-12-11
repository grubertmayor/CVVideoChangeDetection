"""S5.1: ArduPilot Rover parameters for the failsafe decisions (docs/robot_params.md).

Link loss = motors neutral, the robot stays armed in MANUAL; battery = warnings only. The values were
measured on Rover 4.7.3 SITL (docs/robot_params.md); these tests keep the SITL file, the real-robot
template and the checklist in step."""
import os
import re
import unittest

from tests import WatchdogTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIM = os.path.join(ROOT, 'tools', 'sim')
SITL_PARM = os.path.join(SIM, 'ardupilot_rover_contract.parm')
NO_RECEIVER_PARM = os.path.join(SIM, 'ardupilot_rover_no_receiver.parm')
TEMPLATE = os.path.join(ROOT, 'docs', 'robot_params_ardupilot_rover.parm')
DOC = os.path.join(ROOT, 'docs', 'robot_params.md')
ARMING_SKIP_BATTERY = 1 << 8          # ARMING_SKIPCHK bit 8: Battery Level


def read(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


def parse_parm(text):
    """Mission Planner / SITL .parm: 'NAME VALUE' (or NAME,VALUE) per line, '#' comments."""
    params = {}
    for line in text.splitlines():
        line = line.split('#', 1)[0].strip()
        if not line:
            continue
        name, value = re.split(r'[\s,]+', line)[:2]
        params[name] = float(value)
    return params


def commented_params(text):
    """NAME VALUE lines that are commented out ('# NAME VALUE'): the optional receiver section."""
    return {m.group(1): float(m.group(2))
            for m in re.finditer(r'^#\s*([A-Z][A-Z0-9_]+)[ \t]+(-?[0-9.]+)\s*$', text, re.MULTILINE)}


class FailsafeParamsTest(WatchdogTestCase):
    def assert_link_loss_and_battery_rules(self, params, where):
        msg = '{}: {}'.format(where, params)
        self.assertTrue(0.5 <= params['RC_OVERRIDE_TIME'] <= 1.0, msg)
        # without a receiver the stop comes from the RC failsafe: same timeout as the override
        self.assertEqual(params['RC_FS_TIMEOUT'], params['RC_OVERRIDE_TIME'], msg)
        self.assertEqual(params['FS_THR_ENABLE'], 1, msg)      # 0: no receiver -> the last command stays
        self.assertEqual(params['FS_ACTION'], 0, msg)          # Nothing: armed, MANUAL kept
        self.assertEqual(params['FS_GCS_ENABLE'], 0, msg)
        self.assertEqual(params['FS_TIMEOUT'], 1.5, msg)
        self.assertEqual(params['FS_CRASH_CHECK'], 0, msg)
        self.assertEqual(params['BATT_FS_LOW_ACT'], 0, msg)    # warn only
        self.assertEqual(params['BATT_FS_CRT_ACT'], 0, msg)
        self.assertGreater(params['BATT_CRT_VOLT'], 0, msg)    # 0 = no warning at all on Rover
        self.assertGreater(params['BATT_LOW_VOLT'], params['BATT_CRT_VOLT'], msg)
        self.assertTrue(int(params['ARMING_SKIPCHK']) & ARMING_SKIP_BATTERY, msg)

    def test_sitl_file_follows_the_decisions(self):
        params = parse_parm(read(SITL_PARM))
        self.assert_link_loss_and_battery_rules(params, 'SITL')
        # no takeover switch: read as LOW at boot and SITL's default channels are never HIGH (> 1800),
        # so it would turn our MANUAL_CONTROL off (measured, docs/robot_params.md)
        self.assertNotIn(46, [v for name, v in params.items() if name.endswith('_OPTION')])

    def test_real_robot_template_follows_the_decisions(self):
        text = read(TEMPLATE)
        params = parse_parm(text)
        self.assert_link_loss_and_battery_rules(params, 'template')
        self.assertFalse([name for name in params if name.startswith('SIM_')])
        self.assertEqual(params['MAV_GCS_SYSID'], 255)
        self.assertIn(params['PILOT_STEER_TYPE'], (0, 2))
        # S6.0 (user decision): standard ArduPilot receiver behaviour, no takeover switch, not even commented,
        # and no "Override CH forces centre" proposal; the doc keeps one short note about the switch
        optional = commented_params(text)
        self.assertNotIn(46, [value for name, value in optional.items() if re.fullmatch(r'RC\d+_OPTION', name)])
        self.assertNotIn('Override CH', text)

    def test_no_receiver_file_and_bat_option(self):
        self.assertEqual(parse_parm(read(NO_RECEIVER_PARM)), {'SIM_RC_FAIL': 1})
        bat = read(os.path.join(SIM, 'run_ardupilot_rover.bat'))
        code = [ln for ln in bat.splitlines() if not ln.lower().startswith('rem')]
        self.assertTrue([ln for ln in code if 'DEFAULTS=%DEFAULTS%,%SITL_EXTRA_PARM%' in ln], code)
        self.assertTrue([ln for ln in code if ln.startswith('if exist "%SITL_EXTRA_PARM%"')], code)
        self.assertTrue([ln for ln in code if '%%~fF' in ln], code)        # absolute before pushd


class RobotParamsDocTest(WatchdogTestCase):
    def test_checklist_names_every_template_parameter(self):
        text = read(DOC)
        for name in parse_parm(read(TEMPLATE)):
            self.assertIn('`{}`'.format(name), text)
        for needle in ('## Без радіоприймача', '## З радіоприймачем', 'robot_params_ardupilot_rover.parm',
                       'RC Override Enable', 'MAV_CMD_BATTERY_RESET', 'SIM_RC_FAIL', '4.7.3'):
            self.assertIn(needle, text)

    def test_radio_receiver_is_standard_ardupilot_behaviour(self):
        # S6.0: after our MANUAL_CONTROL times out the robot follows a radio that is on; the plain words for the
        # operator; the "Override CH forces centre" proposal is gone, one short note on the takeover switch stays
        text = ' '.join(read(DOC).split())
        self.assertIn('якщо радіопульт увімкнений, після обриву робот слухає його стіки; тримайте їх у центрі', text)
        self.assertNotIn('Override CH', text)
        self.assertNotIn('Найближчий безпечний варіант', text)
        self.assertEqual(text.count('RC Override Enable'), 1, 'one short note about the takeover switch')
        self.assertIn('ARMING_SKIPCHK', text)



class FailsafeDocsTest(WatchdogTestCase):
    """S5.5: the operator notes, the plan and the contract say what S5 decided and measured."""

    def test_operator_is_told_to_centre_the_sticks_during_a_loss(self):
        text = read(os.path.join(ROOT, 'docs', 'tx12_setup.md'))
        self.assertIn("після відновлення зв'язку робот одразу виконує положення стіків — тримайте стіки в центрі, "
                      "поки зв'язку немає", ' '.join(text.lower().split()))
        self.assertIn('якщо радіопульт увімкнений, після обриву робот слухає його стіки; тримайте їх у центрі',
                      ' '.join(text.lower().split()))

    def test_plan_stage_5_records_the_decisions_not_hold(self):
        text = read(os.path.join(ROOT, 'docs', 'robot-control-plan.md'))
        stage = ' '.join(text[text.index('### Етап 5.'):text.index('### Етап 6.')].split())
        self.assertNotIn("втраті зв'язку з GCS — HOLD", stage)             # the plan before S5
        self.assertIsNone(re.search(r'HOLD(?! / RTL / DISARM)', stage.replace('«HOLD при обриві»', '')), stage)
        for needle in ('ARMED у MANUAL', 'FS_GCS_ENABLE', 'failsafe_probe', 'лише попередження'):
            self.assertIn(needle, stage)
        self.assertIn('стандартна поведінка ArduPilot', stage)              # S6.0: radio receiver decision
        self.assertNotIn('ручне перехоплення радіо-перемикачем — можливе', stage)

    def test_contract_points_to_the_measurements(self):
        text = read(os.path.join(ROOT, 'docs', 'robot_contract.md'))
        self.assertIn('tools/sim/failsafe_probe.py', text)


if __name__ == '__main__':
    unittest.main()
