"""S8.3: pixi run robot_aux <робот> add / list / show / remove / check / discover, --copy-from / --export / --import."""
import json
import os
import shutil
import tempfile

from tests import WatchdogTestCase


def answers_of(*words):
    queue = list(words)
    return lambda question: queue.pop(0) if queue else 'ні'


LAMP_ROBOT = ('--outputs', 'passthrough', '--param', 'SERVO9_FUNCTION=59', '--param', 'RC10_OPTION=28',
              '--param', 'RELAY1_FUNCTION=1', '--param', 'RELAY1_PIN=13')


class RobotAuxCase(WatchdogTestCase):
    def setUp(self):
        from robot.robot_profiles import ProfileStore, RobotProfile
        from tests.robot_helpers import start_robot
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.robot = start_robot(*LAMP_ROBOT)
        self.addCleanup(self.robot.stop)
        self.robot2 = start_robot(*LAMP_ROBOT)
        self.addCleanup(self.robot2.stop)
        store = ProfileStore(self.folder)
        store.add(RobotProfile('robot1', 'udp_client', '127.0.0.1', self.robot.port))
        # Both robots keep transmitting after disconnect, with the same sysid. Give each its own port.
        from tests.test_robot_link import free_port
        store.add(RobotProfile('robot2', 'udp', '127.0.0.1', self.robot2.port, local_port=free_port()))

    def aux(self, *args, ask=None):
        from tools import robot_aux
        said = []
        answer = ask or answers_of()

        def asked(question):                      # the questions are part of what the operator saw
            said.append(question)
            return answer(question)
        code = robot_aux.main(list(args) + ['--mapping-dir', self.folder, '--pause', '0.3'], ask=asked,
                              say=said.append)
        return code, '\n'.join(said)

    def stored(self):
        with open(os.path.join(self.folder, 'aux_outputs.json'), encoding='utf-8') as f:
            return json.load(f)

    def drive(self):
        """robot1's drive mapping: direct, RC3 throttle, RC1 steering."""
        from tools import robot_setup
        said = []
        code = robot_setup.main(['robot1', '--manual', 'direct', '--throttle', '3', '--steering', '1',
                                 '--mapping-dir', self.folder], ask=answers_of(), say=said.append)
        self.assertEqual(code, 0, said)


class AddListRemoveTest(RobotAuxCase):
    def test_add_list_remove(self):
        from robot.control_input import DeviceMapping, MappingStore
        from tools import robot_aux
        self.drive()
        code, text = self.aux('robot1', 'add', 'лампа', 'rc', '9', '1100', '1900')
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('Збережено для robot1: лампа → rc 9: 1100 / 1900 мкс (задано вручну, не перевірено)', text)
        self.assertIn('pixi run robot_aux robot1 check лампа', text.splitlines()[-1])
        (key,) = self.stored()
        self.assertEqual(self.stored()[key]['лампа']['values'], [1100, 1900])
        code, text = self.aux('robot1', 'add', 'фара', 'rc', '3', '1100', '1900')
        self.assertEqual(code, robot_aux.EXIT_SETUP, text)
        self.assertIn('канал зайнятий керуванням', text)
        code, text = self.aux('robot1', 'add', 'сирена', 'relay', '0')
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        MappingStore(self.folder).save(DeviceMapping.from_dict({'guid': 'abcd', 'name': 'TX12', 'aux': {
            'лампа': {'source': {'kind': 'button', 'index': 8}, 'button_mode': 'toggle', 'label': 'SC'}}}))
        code, text = self.aux('robot1', 'list')
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('лампа', text)
        self.assertIn('rc 9: 1100 / 1900 мкс', text)
        self.assertIn('не перевірено', text)
        self.assertIn('пульт: SC (toggle)', text)
        self.assertIn('сирена', text)
        self.assertIn('на пульті не призначено', text)
        code, text = self.aux('robot1', 'show', 'лампа')
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('коли не озброєно: так', text)
        code, text = self.aux('robot1', 'remove', 'лампа', ask=answers_of('так'))
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertNotIn('лампа', self.stored()[key])
        code, text = self.aux('robot1', 'remove', 'лампа')
        self.assertEqual(code, robot_aux.EXIT_NOT_DONE, text)

    def test_options_and_bad_arguments(self):
        from tools import robot_aux
        code, text = self.aux('robot1', 'add', 'захват', 'servo', '10', '1000', '2000', '--kind', 'analog',
                              '--stop-off', '--not-when-disarmed', '--on-link-loss', 'hold', '--startup', '0')
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        entry = next(iter(self.stored().values()))['захват']
        self.assertEqual((entry['analog'], entry['stop_off'], entry['when_disarmed'], entry['on_link_loss'],
                          entry['startup']), (True, True, False, 'hold', 0.0))
        for argv in (['robot1'], ['robot1', 'fly'], ['robot1', 'add', 'лампа'], ['robot1', 'add', 'лампа', 'rc', '9'],
                     ['robot1', 'add', 'з пробілом', 'rc', '9', '1100', '1900'], ['robot1', 'check'],
                     ['robot1', 'list', '--kind', 'hold'], ['robot1', 'add', 'x', 'relay', '0', '--startup', '2']):
            with self.subTest(argv):
                self.assertEqual(self.aux(*argv)[0], robot_aux.EXIT_SETUP)


class CheckTest(RobotAuxCase):
    def test_check_rc_marks_verified(self):
        from tools import robot_aux
        self.aux('robot1', 'add', 'лампа', 'rc', '9', '1100', '1900')
        code, text = self.aux('robot1', 'check', 'лампа', ask=answers_of('так'))
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('RC9 надіслано 1900 → вхід 1900 → вихід 9 1900', text)
        self.assertIn('спрацювало? (так/ні)', text)
        self.assertIn('перевірено на підставці', text)
        self.assertTrue(next(iter(self.stored().values()))['лампа']['verified'])
        self.assertEqual(self.robot.rc_in[9], 1100)                         # left off at the end

    def test_check_relay_and_servo_and_a_failure(self):
        from tools import robot_aux
        self.aux('robot1', 'add', 'сирена', 'relay', '0')
        code, text = self.aux('robot1', 'check', 'сирена', ask=answers_of('так'))
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('relay 0 → 1: ACCEPTED', text)
        self.assertEqual(self.robot.relays[0], 0)                           # off at the end
        self.aux('robot1', 'add', 'прожектор', 'servo', '10', '1000', '2000', '--kind', 'analog')
        code, text = self.aux('robot1', 'check', 'прожектор', ask=answers_of('так'))
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('servo 10 → 1500: ACCEPTED; вихід 10 1500', text)
        self.aux('robot1', 'add', 'гудок', 'relay', '3')                    # RELAY4 not configured on the robot
        code, text = self.aux('robot1', 'check', 'гудок', ask=answers_of('так'))
        self.assertEqual(code, robot_aux.EXIT_NOT_DONE, text)
        self.assertIn('relay 3 → 1: FAILED', text)
        self.assertIn('RELAY4_FUNCTION', text)
        self.assertNotIn('спрацювало?', text)                                # review: never «так» to a refusal
        self.assertFalse(next(iter(self.stored().values()))['гудок']['verified'])


class DiscoverTest(RobotAuxCase):
    def test_discover_is_read_only(self):
        from tools import robot_aux
        self.drive()
        code, text = self.aux('robot1', 'discover')
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('вихід 9 копіює RC9', text)
        self.assertIn('robot_aux robot1 add НАЗВА rc 9', text)
        self.assertNotIn('вихід 1 копіює RC1', text)                         # the drive mapping's
        self.assertIn('RC10_OPTION 28', text)
        self.assertIn('реле 1', text)
        self.assertIn('реле 0 (RELAY1, пін 13)', text)
        self.assertIn('robot_aux robot1 add НАЗВА relay 0', text)
        self.assertIn('SERVOn_FUNCTION 0', text)
        self.assertNotIn('PARAM_SET', self.robot.rx_counts)


class TransferTest(RobotAuxCase):
    def test_export_import_and_copy_are_unverified(self):
        from tools import robot_aux
        self.aux('robot1', 'add', 'лампа', 'rc', '9', '1100', '1900')
        self.aux('robot1', 'check', 'лампа', ask=answers_of('так'))
        path = os.path.join(self.folder, 'robot1_aux.json')
        code, text = self.aux('robot1', '--export', path)
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        self.assertEqual((data['format'], data['version']), ('frameguard-aux-outputs', 1))
        self.assertNotIn('127.0.0.1', json.dumps(data))
        code, text = self.aux('robot2', '--import', path)
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('pixi run robot_aux robot2 check лампа', text)
        entries = [v for v in self.stored().values() if v.get('лампа', {}).get('source') == 'copied']
        self.assertEqual([(e['лампа']['verified'], e['лампа']['copied_from']) for e in entries],
                         [(False, 'robot1_aux.json')])
        code, text = self.aux('robot2', 'list')
        self.assertIn('скопійовано з robot1_aux.json, не перевірено', text)
        code, text = self.aux('robot2', '--copy-from', 'robot1', ask=answers_of('так'))
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('скопійовано з robot1, не перевірено', self.aux('robot2', 'list')[1])


class LinkLossShownTest(RobotAuxCase):
    """S8.5: robot_aux list / show and robot_audit say what each function does on a cut."""

    def test_list_show_and_audit(self):
        from tests.test_audit_prompt import RobotAuditTest
        self.drive()                       # the audit leaves a function out only beside a known drive mapping
        self.aux('robot1', 'add', 'лампа', 'rc', '9', '1100', '1900')
        self.aux('robot1', 'add', 'сирена', 'relay', '0', '--on-link-loss', 'off')
        code, text = self.aux('robot1', 'list')
        self.assertIn('при обриві зв’язку: через 3 с (RC_OVERRIDE_TIME) з приймачем — стан його перемикача, без '
                      'приймача — останній стан', text)
        self.assertIn('при обриві зв’язку: з приймачем — як перемикач RC10 (RC10_OPTION 28) через RC_OVERRIDE_TIME, '
                      'без приймача — останній стан; ваша оцінка: вимикається', text)    # RC10 switches relay 0
        code, text = self.aux('robot1', 'show', 'лампа')
        self.assertIn('при обриві зв’язку: через 3 с', text)
        code, text, _asked = RobotAuditTest.run_audit(self, self.robot, self.folder, '--check')
        self.assertIn('Додаткові функції при обриві зв’язку (після обриву програма нічого не надсилає, вимкнути їх не '
                      'може):', text)
        self.assertIn('  лампа (rc 9: 1100 / 1900 мкс): через 3 с (RC_OVERRIDE_TIME) канал повертається до приймача: '
                      'стан його перемикача', text)                        # the fake robot has a receiver
        self.assertIn('SERVO1_FUNCTION 51 → 140', text)
        self.assertNotIn('SERVO9_FUNCTION', text)                           # a lamp is not a wheel: not in the fix
        self.assertNotIn('RC9 (вихід 9,', text)


class ReviewFixTest(RobotAuxCase):
    def test_ctrl_c_leaves_the_function_off(self):
        from tools import robot_aux
        self.aux('robot1', 'add', 'сирена', 'relay', '0')
        real = robot_aux.send_state
        calls = []

        def interrupted(link, output, share):          # Ctrl+C right after the relay went on
            calls.append(share)
            result = real(link, output, share)
            if len(calls) == 1:
                raise KeyboardInterrupt
            return result
        robot_aux.send_state = interrupted
        try:
            code, text = self.aux('robot1', 'check', 'сирена')
        finally:
            robot_aux.send_state = real
        self.assertEqual(calls, [1.0, 0.0])
        self.assertEqual(code, robot_aux.EXIT_NOT_DONE, text)
        self.assertIn('Ctrl+C: перервано; вимкнено (0: ACCEPTED)', text)
        self.assertEqual(self.robot.relays[0], 0)

    def test_bare_word_is_a_profile_and_sysid_separates_robots(self):
        import os
        from robot.aux_outputs import AuxOutputStore, parse_output
        from tools import robot_aux
        self.aux('robot1', 'add', 'лампа', 'rc', '9', '1100', '1900')
        cwd = os.getcwd()
        os.chdir(self.folder)
        try:
            with open('robot1', 'w', encoding='utf-8') as f:
                f.write('a log, not functions')
            code, text = self.aux('robot2', '--copy-from', 'robot1')
        finally:
            os.chdir(cwd)
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        store = AuxOutputStore(self.folder)
        address = '127.0.0.1:{}'.format(self.robot.port)
        store.save('sysid7-' + address, parse_output('гудок', ['relay', '1']))
        store.save('sysid8-' + address, parse_output('фара', ['relay', '2']))
        code, text = self.aux('udp_client', '127.0.0.1', str(self.robot.port), '--export',
                              os.path.join(self.folder, 'x.json'))
        self.assertEqual(code, robot_aux.EXIT_NOT_DONE, text)
        self.assertIn('вкажіть --sysid', text)
        code, text = self.aux('udp_client', '127.0.0.1', str(self.robot.port), '--sysid', '8', '--export',
                              os.path.join(self.folder, 'x.json'))
        self.assertEqual(code, robot_aux.EXIT_OK, text)
        self.assertIn('фара', text)
        self.assertNotIn('гудок', text)
