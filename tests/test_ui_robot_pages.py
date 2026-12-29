"""S10 U5: the seven steps of the Робот tab: the tool host (a console tool in its own process), the tool's options
as controls, the control parameters saved per profile, the pages' safety rules (dialogs, «Колеса підняті?», one
program drives the robot, STOP stops the tools)."""
import argparse
import os
import queue
import time
from unittest.mock import patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
from app import MainWindow  # noqa: E402
from robot import tool_host  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from tests.test_ui_robot import STATUS, FakeClient  # noqa: E402
from tools import teleop  # noqa: E402
from ui import robot_pages  # noqa: E402
from ui import robot_view as view  # noqa: E402
from ui.actions import STOP_SPACE  # noqa: E402
from ui.tool_runner import ArgForm, ToolRunner, argv_of, yes_no  # noqa: E402


class ToolHostTests(WatchdogTestCase):
    def test_say_and_ask_go_over_the_channel(self):
        events, answers = [], queue.Queue()
        answers.put('так')
        code = tool_host.run('robot_profile', ['add', 'hostbot', 'tcp_client', '10.1.2.3', '5760'], events.append,
                             answers)
        self.assertEqual(code, 0)
        said = [e['text'] for e in events if e['ev'] == 'say']
        self.assertTrue(any('hostbot' in t for t in said), said)
        self.assertFalse(any('10.1.2.3' in t for t in said), said)          # masked
        events.clear()
        code = tool_host.run('robot_profile', ['remove', 'hostbot'], events.append, answers)
        self.assertEqual(code, 0)
        self.assertEqual([e['ev'] for e in events if e['ev'] == 'ask'], ['ask'])
        self.assertNotIn('hostbot', ProfileStore().names())

    def test_unknown_tool_and_stop_interrupts_once(self):
        events = []
        self.assertEqual(tool_host.run('rm', [], events.append, queue.Queue()), 6)
        interrupts, answers = [], queue.Queue()
        tool_host.read_commands(['{"answer": "ні"}\n', '{"stop": true}\n', '{"stop": true}\n'], answers,
                                interrupt=lambda: interrupts.append(1))
        self.assertEqual(interrupts, [1])
        self.assertEqual(answers.get_nowait(), 'ні')
        tool_host.read_commands([], queue.Queue(), interrupt=lambda: interrupts.append(2))   # stdin closed = stop
        self.assertEqual(interrupts, [1, 2])


class ArgFormTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_every_option_becomes_a_control_and_back_to_words(self):
        from tools.cli_help import Parser
        parser = Parser(prog='x')
        parser.add_argument('connection', nargs='+')
        parser.add_argument('--check', action='store_true', help='c')
        parser.add_argument('--arm', choices=['auto', 'force'], default='auto', help='a')
        parser.add_advanced('--pwm', action='append', default=[], help='p')
        parser.add_advanced('--amplitude', type=float, default=30.0, help='amp')
        form = ArgForm(parser, skip=('connection',))
        self.assertEqual(set(form.controls), {'check', 'arm', 'pwm', 'amplitude'})
        self.assertTrue(form.advanced_box.isHidden())
        form.set_values({'check': True, 'arm': 'force', 'pwm': '3:1000:1500:2000; 4:1000:1500:2000',
                         'amplitude': '45'})
        self.assertEqual(form.argv(), ['--check', '--arm', 'force', '--pwm', '3:1000:1500:2000', '--pwm',
                                       '4:1000:1500:2000', '--amplitude', '45'])
        self.assertEqual(argv_of(parser, {}), [])
        self.assertIn('--amplitude: amp', form.controls['amplitude'][1].toolTip())

    def test_default_is_a_value_including_the_advanced_help(self):
        from ui.tool_runner import parser_of
        form = ArgForm(parser_of('teleop'))
        rate = form.controls['rate'][1]
        # S12: the default follows the transport (UDP 40 Hz, TCP 25 Hz)
        self.assertEqual(rate.placeholderText(), 'UDP 40 Гц, TCP 25 Гц (за замовчуванням)')
        self.assertIn('UDP 40 Гц, TCP 25 Гц (за замовчуванням)', rate.toolTip())
        self.assertEqual(form.controls['reverse_steering'][1].itemText(0), 'camera (за замовчуванням)')
        for action, widget in form.controls.values():
            self.assertNotIn('типово', widget.toolTip().lower(), action.dest)
            self.assertNotIn('%(default)', widget.toolTip(), action.dest)
        self.assertEqual(form.argv(), [])

    def test_yes_no_questions(self):
        self.assertTrue(yes_no('Видалити профіль? Мапінг робота лишається. Введіть «так»: '))
        self.assertFalse(yes_no('Введіть sysid потрібного: '))


class ProfileControlTests(WatchdogTestCase):
    def test_saved_per_profile_old_files_load_bad_values_dropped(self):
        profile = RobotProfile('ctl', 'tcp_client', '127.0.0.1', 5760, control=(('rate', 30.0), ('smooth', 'off')))
        data = profile.to_json()
        self.assertEqual(data['control'], {'rate': 30.0, 'smooth': 'off'})
        self.assertEqual(RobotProfile.from_json('ctl', data).control, profile.control)
        self.assertNotIn('control', RobotProfile('old', 'tcp_client', '127.0.0.1', 5760).to_json())
        with self.assertLogs('robot.robot_profiles', 'WARNING'):
            loaded = RobotProfile.from_json('x', dict(data, control={'rate': [1], 'smooth': 'off'}))
        self.assertEqual(loaded.control, (('smooth', 'off'),))

    def test_teleop_takes_the_profile_values_unless_typed(self):
        store = ProfileStore()
        store.add(RobotProfile('ctl2', 'tcp_client', '127.0.0.1', 5760, control=(('rate', '30'),)), overwrite=True)
        self.addCleanup(store.remove, 'ctl2')
        parser = argparse.ArgumentParser()
        parser.add_argument('connection', nargs='+')
        parser.add_argument('--rate', type=float, default=25.0)
        parser.add_argument('--journal', nargs='?', const='j', default=None)
        args = parser.parse_args(['ctl2'])
        self.assertEqual(teleop.apply_profile_control(parser, args, ['ctl2'], store), ['rate'])
        self.assertEqual(args.rate, 30.0)
        args = parser.parse_args(['ctl2', '--rate=20'])
        self.assertEqual(teleop.apply_profile_control(parser, args, ['ctl2', '--rate=20'], store), [])
        self.assertEqual(args.rate, 20.0)
        store.add(RobotProfile('ctl2', 'tcp_client', '127.0.0.1', 5760, control=(('rate', 'abc'),)), overwrite=True)
        with self.assertRaisesRegex(ValueError, '--rate'):
            teleop.apply_profile_control(parser, parser.parse_args(['ctl2']), ['ctl2'], store)


class ConnectionFormTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_only_selected_fields_and_explicit_forms(self):
        dlg = robot_pages.ConnectionDialog()
        self.addCleanup(dlg.close)
        dlg.show()
        self.assertFalse(dlg.save.isEnabled())
        dlg.name.setText('bench')
        self.assertFalse(dlg.save.isEnabled())                    # S17: the type Auto calls the robot, it needs the IP
        self.assertTrue(dlg.host.isVisible())
        self.assertFalse(dlg.device.isVisible())
        dlg.host.setText('relay.local')
        self.assertTrue(dlg.save.isEnabled())
        self.assertEqual(dlg.words(), ['auto', 'relay.local', '14550'])
        dlg.kind.setCurrentText('UDP listen')
        dlg.host.setText('')
        dlg.port.setValue(14781)
        self.assertTrue(dlg.save.isEnabled())
        self.assertEqual(dlg.words(), ['udp_listen', '14781'])
        dlg.kind.setCurrentText('TCP client')
        self.assertFalse(dlg.save.isEnabled())
        self.assertTrue(dlg.host.isVisible())
        dlg.host.setText('127.0.0.1')
        dlg.port.setValue(5760)
        self.assertEqual(dlg.words(), ['tcp_client', '127.0.0.1', '5760'])
        dlg.kind.setCurrentText('COM-порт')
        self.assertTrue(dlg.device.isVisible())
        self.assertFalse(dlg.host.isVisible())
        self.assertFalse(dlg.save.isEnabled())
        dlg.device.setText('COM5')
        self.assertTrue(dlg.save.isEnabled())
        self.assertEqual(dlg.words(), ['serial', 'COM5', '57600'])


class RobotPagesWindowTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        ProfileStore().add(RobotProfile('rob5', 'tcp_client', '10.20.30.40', 5760), overwrite=True)
        self.addCleanup(lambda: 'rob5' in ProfileStore().names() and ProfileStore().remove('rob5'))
        self.clients = []
        for item in (patch.object(app.QMessageBox, 'warning'),
                     patch.object(MainWindow, '_ensure_stopped', return_value=True)):
            item.start()
            self.addCleanup(item.stop)
        self.window = MainWindow(None, None)
        self.window.robot_ui.controller._factory = lambda argv: self.clients.append(FakeClient(argv)) or \
            self.clients[-1]
        self.window.show()
        self.addCleanup(self.close)
        self.pages = self.window.robot_pages
        self.runs = []

    def close(self):
        self.window.close()
        QApplication.processEvents()

    def open(self, profile='rob5'):
        window = self.window
        window._fill_start_choices()
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
        window._confirm_selection()
        window._ip_profile_chosen(profile)
        QApplication.processEvents()
        return window.ip_page

    def record_runs(self):
        for page in self.pages.pages.values():
            patcher = patch.object(page.runner, 'run', side_effect=lambda tool, argv: self.runs.append(
                [tool] + argv) or True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def journal_text(self):
        return '\n'.join(entry.line() for entry in self.window.journal.entries())

    def test_create_profile_passes_setup_and_no_secrets_in_argv(self):
        from tools import robot_profile
        self.open()
        page = self.pages.profile_page
        store = ProfileStore()
        self.addCleanup(lambda: 'created5' in store.names() and store.remove('created5'))
        def fill(dialog):
            dialog.name.setText('created5')
            dialog.host.setText('100.64.0.12')
            dialog.notes.setText('bench')
            dialog.camera_editor.add_row(None)
            dialog.camera_editor.table.item(0, 1).setText('rtsp://user:example@standcam/x')
            dialog.save.click()
            return dialog.result()
        with patch.object(robot_pages.ConnectionDialog, 'exec', fill), patch.object(page.runner, 'run') as run:
            page.add()
        _, argv = run.call_args.args
        env = run.call_args.kwargs['env']
        self.assertNotIn('standcam', str(argv))
        self.assertNotIn('100.64.0.12', str(argv))
        self.assertNotIn('example', str(env))
        with patch.dict(os.environ, env):
            self.assertEqual(robot_profile.main(argv, say=lambda *_: None), 0)
        profile = store.get('created5')
        self.assertEqual((profile.type, profile.host, profile.port, profile.notes, profile.cameras[0].hd_url),
                         ('auto', '100.64.0.12', 14550, 'bench', 'rtsp://user@standcam/x'))

    def test_edit_profile_renames_without_losing_the_mapping_or_cameras(self):
        from robot.cameras import Camera
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        from tools.robot_profile import robots_of
        store = ProfileStore()
        original = RobotProfile('rob5', 'tcp_client', '203.0.113.7', 5760,
                                cameras=(Camera('front', 'rtsp://standcam/x', 'main'),),
                                control=(('rate', '30'),))
        store.add(original, overwrite=True)
        self.addCleanup(lambda: 'renamed5' in store.names() and store.remove('renamed5'))
        key = 'sysid1-203.0.113.7:5760'
        mappings = RcMappingStore()
        mapping = RcMapping('direct', (ChannelMap(3, 'throttle'), ChannelMap(1, 'steering')), source='user')
        mappings.save(key, mapping)
        self.open()
        page = self.pages.profile_page
        def fill(dialog):
            self.assertEqual(dialog.host.text(), original.host)
            self.assertEqual(dialog.camera_editor.cameras(), original.cameras)
            dialog.name.setText('renamed5')
            dialog.notes.setText('test')
            dialog.save.click()
            return dialog.result()
        with patch.object(robot_pages.ConnectionDialog, 'exec', fill):
            page.edit()
        self.assertNotIn('rob5', store.names())
        updated = store.get('renamed5')
        self.assertEqual((updated.notes, updated.cameras, updated.control), ('test', original.cameras, original.control))
        self.assertIn(key, robots_of(updated, None))
        self.assertEqual(mappings.load(key).describe(), mapping.describe())
        self.assertEqual(self.window.settings_store.value('ui/last_profile'), updated.name)
        self.assertEqual(self.pages.profile, updated.name)

    def test_detected_udp_hidden_until_eye(self):
        ProfileStore().add(RobotProfile('rob5', 'udp', 'bench-tunnel', 18347, local_port=15876,
                                       detected=True, typed='bench-tunnel 18347'), overwrite=True)
        self.open()
        page = self.pages.profile_page
        for value in ('18347', '15876', 'bench-tunnel 18347'):
            self.assertNotIn(value, page.live.text())
        page.eye.click()
        self.assertIn('udp 15876 bench-tunnel 18347', page.live.text())

    def test_seven_pages_and_a_masked_address_with_the_eye(self):
        page = self.open()
        for step in view.STEPS:
            widget = page.robot_pages.widget(view.STEPS.index(step))
            self.assertIs(widget, self.pages.pages[step], step)
        profile = self.pages.profile_page
        self.assertNotIn('10.20.30.40', profile.live.text())
        self.assertIn('10.20.*.*', profile.live.text())
        profile.eye.setChecked(True)
        self.assertIn('10.20.30.40', profile.live.text())
        self.assertNotIn('10.20.30.40', self.journal_text())

    def test_all_cameras_live_in_the_profile_including_no_robot(self):
        page = self.open()
        editor = page.camera_editor
        self.assertTrue(self.pages.profile_page.isAncestorOf(editor))
        self.assertEqual(page.settings_tabs.indexOf(editor), -1)
        self.assertNotIn('Камери', [page.settings_tabs.tabText(i) for i in range(page.settings_tabs.count())])
        self.window._ip_profile_chosen('')              # the top bar's «без робота»
        self.assertEqual(self.window.ip_profile, '')
        self.assertTrue(self.pages.profile_page.isAncestorOf(editor))
        self.assertEqual(page.settings_tabs.indexOf(editor), -1)

    def test_manual_wheel_branches_only_send_the_selected_channels(self):
        self.open()
        self.record_runs()
        page = self.pages.pages[view.STEP_WHEELS]
        self.assertEqual([page.method.itemText(i) for i in range(3)],
                         ['З параметрів робота', 'Вручну', 'Перевірка на підставці'])
        self.assertTrue(page.scheme.isHidden())
        page.method.setCurrentIndex(1)
        self.assertFalse(page.scheme.isHidden())
        self.assertTrue(page.stand_button.isHidden())
        self.assertTrue(page.channels['left'].isHidden())
        page.channels['throttle'].setText('3')
        page.channels['steering'].setText('1')
        self.assertIn('Газ', page.summary.text())
        page.save_button.click()
        page.scheme.setCurrentIndex(1)
        self.assertTrue(page.channels['throttle'].isHidden())
        page.channels['left'].setText('1,3')
        page.channels['right'].setText('5,6')
        page.reverse.setText('6')
        page.save_button.click()
        self.assertEqual(self.runs, [
            ['robot_setup', 'rob5', '--manual', 'direct', '--throttle', '3', '--steering', '1'],
            ['robot_setup', 'rob5', '--manual', 'tank', '--left', '1,3', '--right', '5,6', '--reverse', '6']])
        page.method.setCurrentIndex(2)
        self.assertFalse(page.stand_button.isHidden())
        self.assertTrue(page.save_button.isHidden())

    def test_a_candidate_is_not_saved_until_accepted_and_confirmed(self):
        self.open()
        self.record_runs()
        page = self.pages.pages[view.STEP_WHEELS]
        page.read_button.click()
        self.assertEqual(self.runs, [['robot_setup', 'rob5', '--from-params']])
        page.runner.rowsReceived.emit([['газ RC3'], ['лівий RC1, правий RC2']])
        with patch.object(page.runner, 'reply') as reply:
            page.candidates.setCurrentIndex(1)
            page.accept_button.click()
            self.assertIn('лівий RC1', page.summary.text())
            reply.assert_not_called()
            self.pages.set_profile('other5')
            page.save_button.click()
            reply.assert_not_called()
            self.assertIn('профіль', page.runner.state.text())
            self.pages.set_profile('rob5')
            page.save_button.click()
            reply.assert_called_once_with('2')

    def test_function_fields_follow_action_and_output_type(self):
        self.open()
        self.record_runs()
        page = self.pages.pages[view.STEP_FUNCTIONS]
        self.assertTrue(page.function_name.isHidden())
        page.action.setCurrentIndex(page.action.findData('add'))
        self.assertFalse(page.function_name.isHidden())
        page.function_name.setText('лампа')
        self.assertTrue(page.pwm.isHidden())
        page.output_type.setCurrentIndex(page.output_type.findData('rc'))
        self.assertFalse(page.pwm.isHidden())
        page.number.setValue(9)
        page.pwm.setText('1100 1900')
        page.execute.click()
        page.options_form.set_values({'kind': 'analog', 'allow_special': True})
        page.output_type.setCurrentIndex(page.output_type.findData('relay'))
        self.assertTrue(page.pwm.isHidden())
        page.execute.click()
        self.assertEqual(len(self.runs), 1)
        page.number.setValue(0)
        page.execute.click()
        page.action.setCurrentIndex(page.action.findData('list'))
        self.assertTrue(page.output_type.isHidden())
        page.execute.click()
        self.assertEqual(self.runs, [['robot_aux', 'rob5', 'add', 'лампа', 'rc', '9', '1100', '1900'],
                                    ['robot_aux', 'rob5', 'add', 'лампа', 'relay', '0'],
                                    ['robot_aux', 'rob5', 'list']])

    def test_failsafe_check_never_writes_and_fix_needs_typed_confirmation(self):
        from robot import link_loss_audit
        from ui.robot_panel import QuestionDialog
        from types import SimpleNamespace
        self.open()
        self.record_runs()
        page = self.pages.pages[view.STEP_FAILSAFE]
        self.assertTrue(page.fix_button.isHidden())
        page.check_button.click()
        self.assertEqual(self.runs, [['robot_audit', 'rob5', '--check']])
        page.action.setCurrentIndex(1)
        self.assertFalse(page.fix_button.isHidden())
        with patch.object(robot_pages, 'confirm', return_value=False):
            page.fix_button.click()
        self.assertEqual(len(self.runs), 1)
        page.runner.tool = 'robot_audit'
        page.runner._ask(link_loss_audit.PROMPT_LABEL)
        self.assertTrue(page.runner.yes.isHidden())
        self.assertFalse(page.runner.answer.isHidden())
        prompt = link_loss_audit.fix_text(SimpleNamespace(fix=[], fix_note=''))[-1]
        question = QuestionDialog({'prompt': prompt, 'yes_no': True})
        self.assertIsNotNone(question.text)
        self.assertEqual(question.text.text(), '')

    def test_find_robot_table_uses_the_masked_probe_results_even_on_failure(self):
        import json
        from unittest.mock import Mock
        from robot import autodetect
        self.open()
        self.record_runs()
        page = self.pages.pages[view.STEP_LINK]
        page.find_button.click()
        self.assertEqual(self.runs, [['robot_profile', 'detect', 'rob5']])
        probe = autodetect.ProbeResult('tcp_client', '203.0.113.7', 15876, why='Немає відповіді', rtt_s=0.042)
        result = autodetect.Detection('стенд', [probe])
        events = []
        with patch.object(autodetect, 'detect', return_value=result):
            code = tool_host.run('robot_profile', ['detect', 'rob5'], events.append, queue.Queue())
        self.assertNotEqual(code, 0)
        raw = ''.join(json.dumps(e) + '\n' for e in events).encode()
        with patch.object(page.runner, 'process', Mock(readAll=lambda: raw)):
            page.runner._read()
        table = page.results
        self.assertEqual((table.columnCount(), table.rowCount()), (5, 1))
        self.assertNotIn('203.0.113.7', table.item(0, 0).text())
        self.assertNotIn('15876', table.item(0, 0).text())
        self.assertEqual(table.item(0, 3).text(), '42 мс')
        self.assertIn('Немає відповіді', table.item(0, 4).text())
        page.runner.tool = 'robot_profile'
        page.runner.eye.click()
        self.assertIn('203.0.113.7', table.item(0, 0).text())
        page.runner.eye.click()
        self.assertNotIn('203.0.113.7', table.item(0, 0).text())
        self.pages.set_profile('')
        self.assertTrue(table.isHidden())
        page.runner.eye.click()
        self.assertTrue(table.isHidden())

    def test_stand_test_asks_wheels_up_and_goes_to_the_running_process(self):
        page = self.open()
        self.record_runs()
        wheels = self.pages.pages[view.STEP_WHEELS]
        wheels.method.setCurrentIndex(2)
        with patch.object(robot_pages, 'confirm', return_value=False) as asked:
            wheels.stand_button.click()
        self.assertEqual(asked.call_args[0][2], robot_pages.WHEELS_UP)
        self.assertEqual(self.runs, [])
        with patch.object(robot_pages, 'confirm', return_value=True):
            wheels.stand_button.click()
        self.assertEqual(self.runs, [['robot_setup', 'rob5', '--check']])
        page.connect_robot_button.click()
        with patch.object(robot_pages, 'confirm', return_value=True):
            wheels.stand_button.click()
            failsafe = self.pages.pages[view.STEP_FAILSAFE]
            failsafe.action.setCurrentIndex(1)
            failsafe.fix_button.click()
        self.assertEqual([s['cmd'] for s in self.clients[0].sent], ['stand', 'fix'])
        self.assertEqual(len(self.runs), 1)

    def test_a_driving_tool_is_refused_while_the_robot_is_driven(self):
        page = self.open()
        self.record_runs()
        page.connect_robot_button.click()
        with patch.object(robot_pages, 'confirm', return_value=True):
            self.pages.pages[view.STEP_WHEELS].wizard()
        self.assertEqual(self.runs, [])
        self.assertIn('роботом керує одна програма', self.journal_text())
        self.pages.pages[view.STEP_LINK].run('mav_probe', ['rob5'])          # listening only: allowed
        self.assertEqual(self.runs[0][:2], ['mav_probe', 'rob5'])

    def test_control_parameters_saved_in_the_profile_and_used_by_teleop(self):
        self.open()
        params = self.pages.pages[view.STEP_PARAMS]
        self.assertNotIn('connection', params.form.controls)
        self.assertNotIn('journal', params.form.controls)
        params.form.set_values({'rate': '30'})
        self.assertTrue(params.save_button.isEnabled())
        params.save_button.click()
        self.assertEqual(ProfileStore().get('rob5').control, (('rate', '30'),))
        self.assertIn('rate=30', params.live.text())
        params.form.set_values({'rate': 'abc'})
        self.assertFalse(params.save())
        params.form.set_values({'rate': '100'})             # a float, but out of teleop's range (review)
        self.assertFalse(params.save())
        self.assertEqual(ProfileStore().get('rob5').control, (('rate', '30'),))
        with patch.object(robot_pages, 'confirm', return_value=True):
            params.reset()
        self.assertEqual(ProfileStore().get('rob5').control, ())

    def test_live_status_on_the_pages(self):
        page = self.open()
        page.connect_robot_button.click()
        self.clients[0].events.append(dict(STATUS, rtt_p95_ms=140, loss=0.5, foreign=['sysid 255 (GCS)'],
                                           audit_level='critical', audit_text='FS_ACTION 0', mapping='direct T3 S1',
                                           mapping_verified=False, mapping_origin='з параметрів, не перевірено'))
        self.window.robot_ui.controller.poll()
        QApplication.processEvents()
        self.assertIn('140 мс', self.pages.pages[view.STEP_LINK].live.text())
        self.assertIn('sysid 255 (GCS)', self.pages.pages[view.STEP_LINK].live.text())
        self.assertIn('КРИТИЧНО', self.pages.pages[view.STEP_FAILSAFE].live.text())
        self.assertIn('⚠ direct T3 S1', self.pages.pages[view.STEP_WHEELS].live.text())

    def test_stop_stops_a_running_tool(self):
        self.open()
        runner = self.pages.pages[view.STEP_WHEELS].runner
        runner.tool = 'robot_setup'
        with patch.object(ToolRunner, 'running', new=property(lambda r: r is runner)), \
                patch.object(runner, 'process') as process:
            self.window.actions.stop(*STOP_SPACE)
        process.write.assert_called_once_with(b'{"stop": true}\n')
        self.assertIn('Пробіл → СТОП (robot_setup: Ctrl+C)', self.journal_text())
        self.assertNotIn('робот не підключений', self.journal_text().split('Пробіл → СТОП (robot_setup')[1])

    def test_redetect_runs_profile_detection(self):
        page = self.open()
        self.record_runs()
        page.redetect_button.click()
        self.assertEqual(self.runs, [['robot_profile', 'detect', 'rob5']])
        self.assertEqual(page.robot_pages.currentWidget(), self.pages.profile_page)


class ReviewFixTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_stuck_tool_is_killed_even_when_another_one_started(self):
        from unittest.mock import MagicMock
        from PySide6.QtCore import QProcess
        runner = ToolRunner()
        old = MagicMock()
        old.state.return_value = QProcess.ProcessState.Running
        runner.process = MagicMock()                       # the next tool of the page
        runner._kill(old)
        old.kill.assert_called_once_with()

    def test_detect_again_keeps_control_options_and_macros(self):
        from tools import robot_profile
        store = ProfileStore()
        store.add(RobotProfile('detbot', 'tcp_client', '10.0.0.1', 5760, control=(('rate', '30'),),
                               macros=({'name': 'm', 'steps': []},)), overwrite=True)
        self.addCleanup(lambda: 'detbot' in store.names() and store.remove('detbot'))
        found = RobotProfile('detbot', 'tcp_client', '10.0.0.2', 5760)
        with patch.object(robot_profile, '_detect_words'), \
                patch.object(robot_profile.rp, 'profile_from_detection', return_value=found):
            code = robot_profile.main(['detect', 'detbot'], say=lambda _t: None, ask=lambda _p: 'так')
        self.assertEqual(code, 0)
        saved = ProfileStore().get('detbot')
        self.assertEqual((saved.host, saved.control, saved.macros),
                         ('10.0.0.2', (('rate', '30'),), ({'name': 'm', 'steps': []},)))


class ToolRunnerProcessTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_a_real_tool_runs_and_answers_a_question(self):
        ProfileStore().add(RobotProfile('procbot', 'tcp_client', '10.9.8.7', 5760), overwrite=True)
        self.addCleanup(lambda: 'procbot' in ProfileStore().names() and ProfileStore().remove('procbot'))
        runner = ToolRunner()
        self.addCleanup(runner.shutdown)              # the child process never outlives the test
        codes = []
        runner.finished.connect(codes.append)
        runner.run('robot_profile', ['remove', 'procbot'])
        deadline = time.monotonic() + 60
        while runner.ask_row.isHidden() and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        self.assertTrue(runner.yes.isVisible() or not runner.yes.isHidden())
        runner.yes.click()
        while not codes and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        self.assertEqual(codes, [0], runner.output.toPlainText())
        self.assertNotIn('procbot', ProfileStore().names())
        self.assertNotIn('10.9.8.7', runner.output.toPlainText())
