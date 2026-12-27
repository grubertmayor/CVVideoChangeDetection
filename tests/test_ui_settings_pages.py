"""S10 U8: Налаштування → Перевірка відео (console tools' forms, run in a process, result in a dialog, passwords by
the environment), Конфіденційність, Файли, Сервіс (simulators as processes, STOP ends the tree, «Профіль sim»)."""
import os
import socket
import tempfile
import time
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
from robot.robot_profiles import ProfileStore  # noqa: E402
from ui import settings_pages, video_check  # noqa: E402
from ui.settings_pages import (FilesPage, ServicePage, ToolForm, has_credentials, split_secrets,  # noqa: E402
                                split_words)

SECRET_URL = 'rtsp://admin:Sekret42@127.0.0.1:9/stream'


def wait(predicate, seconds=60):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.02)
    QApplication.processEvents()
    return predicate()


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class SecretTests(WatchdogTestCase):
    def test_addresses_and_passwords_go_by_the_environment(self):
        words, values, env = split_secrets('onvif_read', [('device', SECRET_URL)],
                                           {'user': 'admin', 'password': 'Sekret42'})
        self.assertEqual(words, ['env:FRAMEGUARD_TOOL_SECRET_1'])
        self.assertEqual(values, {'user': 'admin', 'password': 'env:FRAMEGUARD_TOOL_SECRET_2'})
        self.assertEqual(env, {'FRAMEGUARD_TOOL_SECRET_1': SECRET_URL, 'FRAMEGUARD_TOOL_SECRET_2': 'Sekret42'})
        words, _values, env = split_secrets('path_mtu_check', [('host', '10.0.0.5')], {})
        self.assertEqual((words, env), (['10.0.0.5'], {}))                 # an address alone is no secret

    def test_a_list_of_targets_is_split_and_a_url_with_a_password_goes_by_env(self):
        self.assertTrue(has_credentials(SECRET_URL))
        self.assertFalse(has_credentials('rtsp://10.0.0.5/a@b'))          # '@' in the path is no user
        words, _values, env = split_secrets('path_mtu_check', [('targets', [SECRET_URL, '10.0.0.6'])], {})
        self.assertEqual(words, ['env:FRAMEGUARD_TOOL_SECRET_1', '10.0.0.6'])
        self.assertEqual(env, {'FRAMEGUARD_TOOL_SECRET_1': SECRET_URL})
        self.assertEqual(split_words('a "C:\\My Videos\\x.mp4" b'), ['a', 'C:\\My Videos\\x.mp4', 'b'])

    def test_path_mtu_check_reads_its_target_from_the_environment(self):
        from tools import path_mtu_check
        os.environ.pop('FRAMEGUARD_TOOL_SECRET_9', None)
        self.assertEqual(path_mtu_check.main(['env:FRAMEGUARD_TOOL_SECRET_9']), 2)   # missing: a clear refusal
        seen = []
        original = path_mtu_check.targets
        path_mtu_check.targets = lambda words, store=None: seen.extend(words) or []
        self.addCleanup(setattr, path_mtu_check, 'targets', original)
        os.environ['FRAMEGUARD_TOOL_SECRET_9'] = SECRET_URL
        self.addCleanup(os.environ.pop, 'FRAMEGUARD_TOOL_SECRET_9', None)
        self.assertEqual(path_mtu_check.main(['env:FRAMEGUARD_TOOL_SECRET_9', '10.0.0.6']), 0)
        self.assertEqual(seen, [SECRET_URL, '10.0.0.6'])

    def test_rtsp_impair_proxy_refuses_a_missing_variable(self):
        from tools.sim import rtsp_impair_proxy
        os.environ.pop('FRAMEGUARD_TOOL_SECRET_8', None)
        self.assertEqual(rtsp_impair_proxy.main(['--upstream', 'env:FRAMEGUARD_TOOL_SECRET_8', '--seconds', '0']), 2)


class ToolFormTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_tool_lines_and_questions_follow_the_eye_even_after_display(self):
        import json
        from unittest.mock import Mock
        from robot import privacy
        from ui.tool_runner import ToolRunner
        self.addCleanup(privacy.reset)
        runner = ToolRunner()
        runner.process = Mock()
        text = 'rtsp://admin:example@203.0.113.7:8554/x'
        lines = []
        runner.lineAdded.connect(lines.append)
        runner.process.readAll.return_value = ('\n'.join((
            json.dumps({'ev': 'say', 'text': text}),
            json.dumps({'ev': 'ask', 'prompt': text}), text)) + '\n').encode()
        runner._read()
        runner.process = None
        self.assertEqual(len(lines), 3)
        self.assertTrue(all('203.0.*.*:****' in line for line in lines))
        for on in (False, True, False):
            runner.eye.setChecked(on)
            for shown in (runner.output.toPlainText(), runner.prompt.text()):
                self.assertEqual('203.0.113.7:8554' in shown, on)
                self.assertNotIn('example', shown)

    def test_form_registers_single_label_hosts_and_ports_before_start(self):
        from unittest.mock import patch
        from robot import privacy
        self.addCleanup(privacy.reset)
        form = self.form = ToolForm('rtsp_check', 'перевірка')
        form.positional['url'].setText('rtsp://standcam:18654/test')
        with patch('ui.tool_runner.QProcess.start') as start:
            start.side_effect = lambda *_: self.assertEqual(privacy.mask('standcam 18654'), '*** ****')
            dialog = form.run()
            self.addCleanup(dialog.done, 0)
            start.assert_called_once()

    def test_rtsp_check_runs_in_a_dialog_without_the_password_on_its_command_line(self):
        page = self.page = video_check.VideoCheckPage(lambda: video_check.Source(options={'capture_backend': 'ffmpeg'}))
        page.other_address.setChecked(True)          # S14 C3: the cameras of the profile come first
        form = page.forms['rtsp_check']
        page.tabs.setCurrentWidget(form)
        form.positional['url'].setText(SECRET_URL)
        form.options.set_values({'seconds': '1', 'open_timeout': '2'})
        dialog = form.run()
        self.addCleanup(dialog.done, 0)
        runner = dialog.runner
        arguments = ' '.join(runner.process.arguments())
        self.assertNotIn('Sekret42', arguments)
        self.assertIn('env:FRAMEGUARD_TOOL_SECRET_1', arguments)
        self.assertTrue(wait(lambda: not runner.running, 60))
        text = runner.output.toPlainText()
        self.assertNotIn('Sekret42', text)
        self.assertIn('OPEN FAILED', text)
        self.assertNotEqual(runner.exit_code, 0, text)                    # nothing listens on port 9
        self.assertIn('rtsp_check', text)

    def test_a_second_run_ends_the_first(self):
        form = self.form = ToolForm('rtsp_check', 'перевірка')
        form.positional['url'].setText('rtsp://127.0.0.1:9/a')
        form.options.set_values({'seconds': '30', 'open_timeout': '20'})
        first = form.run()
        self.assertTrue(first.runner.running)
        second = form.run()
        self.addCleanup(second.done, 0)
        self.assertFalse(first.runner.running)
        self.assertIs(form.dialog, second)

    def test_the_mtu_form_takes_several_targets_and_hides_a_password(self):
        form = ToolForm('path_mtu_check', 'mtu')
        form.positional['targets'].setText('{} 10.0.0.6'.format(SECRET_URL))
        argv, env = form.command()
        self.assertEqual(argv, ['env:FRAMEGUARD_TOOL_SECRET_1', '10.0.0.6'])
        self.assertEqual(env, {'FRAMEGUARD_TOOL_SECRET_1': SECRET_URL})
        self.assertEqual(form.positional['targets'].echoMode(), form.positional['targets'].EchoMode.PasswordEchoOnEdit)

    def test_the_four_check_tools_have_their_forms(self):
        page = video_check.VideoCheckPage()
        self.assertEqual(sorted(page.forms), ['onvif_read', 'path_mtu_check', 'rtsp_check', 'video_link_check'])
        self.assertIn('--onvif', ' '.join(page.forms['video_link_check'].options.argv({'onvif': True})))


class WindowSettingsTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.window = app.MainWindow(None, None)
        self.addCleanup(self.close)

    def close(self):
        self.window.close()
        QApplication.processEvents()
        self.window.settings_store.remove(settings_pages.PRIVACY_KEY)

    def test_status_masks_addresses_in_both_labels(self):
        self.window._set_status('Збій 203.0.113.7:18554')
        for label in (self.window.live_status, self.window.event_label):
            self.assertEqual(label.text(), 'Збій 203.0.*.*:****')

    def test_the_settings_tabs(self):
        tabs = self.window.ip_page.settings_tabs
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())],
                         ['Відео', 'Вивід', 'Перевірка відео', 'Конфіденційність', 'Файли', 'Сервіс'])

    def test_show_addresses_opens_the_eye_buttons_and_is_saved(self):
        privacy = self.window.privacy_page
        self.assertFalse(privacy.show_addresses.isChecked())
        self.assertIn('[NEW]', privacy.show_addresses.toolTip())
        privacy.show_addresses.setChecked(True)
        self.assertTrue(self.window.ip_page.camera_editor.show_button.isChecked())
        self.assertTrue(self.window.robot_pages.pages['profile'].eye.isChecked())
        again = app.MainWindow(None, None)
        self.addCleanup(again.close)
        self.assertTrue(again.privacy_page.show_addresses.isChecked())
        self.assertTrue(again.ip_page.camera_editor.show_button.isChecked())
        again._load_cameras('')                                   # a new camera list keeps the choice
        self.assertTrue(again.ip_page.camera_editor.show_button.isChecked())
        again.privacy_page.show_addresses.setChecked(False)
        again._load_cameras('')
        self.assertFalse(again.ip_page.camera_editor.show_button.isChecked())

    def test_output_fps_reaches_the_annotated_video(self):
        started = []
        self.window._start_worker = lambda *args, **kwargs: started.append(args)
        source = os.path.abspath(__file__)                   # any existing file: the worker is replaced
        self.window.output_path.setText(os.path.join(tempfile.gettempdir(), 'fps_test.avi'))
        self.window._start_video(source)
        self.assertIsNone(started[-1][3])                    # 0 = the source's rate
        self.window.output_fps_spin.setValue(12.5)
        self.window._start_video(source)
        self.assertEqual(started[-1][3], 12.5)
        self.window._start_video(source, fps=7.0)            # app --fps: shown in the window too
        self.assertEqual((started[-1][3], self.window.output_fps_spin.value()), (7.0, 7.0))
        self.assertIn('[NEW]', self.window.output_fps_spin.toolTip())


class FilesAndServiceTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_files_lists_and_opens_folders(self):
        opened = []
        here = os.path.dirname(os.path.abspath(__file__))
        page = FilesPage([('тести', here)], open_url=opened.append)
        self.assertNotIn('файлів', page.list.item(0).text())                # counted only when shown
        page.show()
        QApplication.processEvents()
        self.addCleanup(page.close)
        self.assertIn('тести: ', page.list.item(0).text())
        self.assertRegex(page.list.item(0).text(), r'файлів \d+, \d+\.\d МБ')
        page.open_button.click()
        self.assertEqual(opened, [here])

    def test_service_reveals_for_editing_but_always_launches_the_original(self):
        from unittest.mock import patch
        from robot import privacy
        page = ServicePage()
        self.addCleanup(privacy.reset)
        self.assertTrue(page.args.isReadOnly())
        page.tool.setCurrentIndex(page.tool.findData('rtsp_impair_proxy'))
        page.eye.click()
        self.assertFalse(page.args.isReadOnly())
        url = 'rtsp://user:example@203.0.113.7:18554/stream'
        words = '--upstream=' + url + ' --listen 18654'
        page.args.setText(words)
        page.eye.click()
        self.assertTrue(page.args.isReadOnly())
        self.assertEqual(page.args.text(), '--upstream=rtsp://***@203.0.*.*:****/stream --listen ****')
        with patch.object(page.runner, 'run_program') as run:
            page.start()
            self.assertEqual(run.call_args.args[2][-3:], ['--upstream=env:FRAMEGUARD_TOOL_SECRET_1', '--listen', '18654'])
            self.assertEqual(run.call_args.kwargs['env'], {'FRAMEGUARD_TOOL_SECRET_1': url})
        page.eye.click()                                       # S16 B3: the eye never shows a password
        self.assertEqual(page.args.text(), words.replace(':example@', ':***@'))

    def test_a_simulator_runs_as_a_process_and_stop_ends_it(self):
        page = ServicePage()
        self.addCleanup(page.shutdown)
        page.tool.setCurrentIndex(page.tool.findData('fake_robot'))
        page.args.setText('--listen udp:127.0.0.1:{}'.format(free_udp_port()))
        self.assertTrue(page.start())
        runner = page.runner
        self.assertTrue(runner.running)
        self.assertTrue(wait(lambda: runner.output.toPlainText().count('\n') >= 1, 30), runner.output.toPlainText())
        time.sleep(1.0)
        QApplication.processEvents()
        self.assertTrue(runner.running, runner.output.toPlainText())        # a server: it keeps running
        started = time.monotonic()
        runner.stop()
        self.assertTrue(wait(lambda: not runner.running, 10))
        self.assertLess(time.monotonic() - started, 10)

    def test_a_service_url_with_a_password_goes_by_env(self):
        page = ServicePage()
        self.addCleanup(page.shutdown)
        page.tool.setCurrentIndex(page.tool.findData('rtsp_impair_proxy'))
        page.args.setText('--upstream {} --listen 8654'.format(SECRET_URL))
        name, _program, args, env = page.command()
        self.assertEqual(name, 'rtsp_impair_proxy')
        self.assertNotIn(SECRET_URL, args)
        self.assertIn('env:FRAMEGUARD_TOOL_SECRET_1', args)
        self.assertEqual(env, {'FRAMEGUARD_TOOL_SECRET_1': SECRET_URL})

    def test_sim_profile_keeps_what_an_existing_profile_has(self):
        from robot.cameras import Camera
        store = ProfileStore()
        if 'sim' in store.names():
            self.skipTest('a real «sim» profile exists in this settings folder')
        self.addCleanup(lambda: 'sim' in ProfileStore().names() and ProfileStore().remove('sim'))
        from robot.robot_profiles import RobotProfile
        store.add(RobotProfile('sim', 'tcp_client', '10.1.1.1', 5760,
                               cameras=(Camera('front', hd_url='rtsp://10.0.0.5/hd'),)), overwrite=True)
        ServicePage().sim_buttons['sim'].click()
        profile = ProfileStore().get('sim')
        self.assertEqual((profile.transport, profile.host, profile.port), ('udp_client', '127.0.0.1', 14560))
        self.assertEqual([c.name for c in profile.cameras], ['front'])          # not dropped

    def test_sim_profile_helper(self):
        store = ProfileStore()
        existed = 'sim' in store.names()
        if not existed:
            self.addCleanup(lambda: 'sim' in ProfileStore().names() and ProfileStore().remove('sim'))
        page = ServicePage()
        added = []
        page.profile_added.connect(added.append)
        page.sim_buttons['sim'].click()
        profile = ProfileStore().get('sim')
        self.assertEqual((profile.transport, profile.host, profile.port), ('udp_client', '127.0.0.1', 14560))
        self.assertEqual(added, ['sim'])


if __name__ == '__main__':
    unittest.main()
