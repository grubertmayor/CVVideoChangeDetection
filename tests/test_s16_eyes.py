"""S16 B3: every «👁» of the program: open, the address can be read; closed, it is masked; it stays open when the page is
refreshed. The passwords are never shown, and the journal, the console and the files stay masked."""
import contextlib
import io
import json
import os
import queue
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QToolButton  # noqa: E402

import app  # noqa: E402
from robot import privacy, tool_host  # noqa: E402
from robot.cameras import Camera  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from ui import robot_view as view  # noqa: E402
from ui.coverage import tool_parser  # noqa: E402
from ui.robot_pages import ConnectionDialog  # noqa: E402
from ui.settings_pages import ServicePage  # noqa: E402
from ui.tool_runner import ToolRunner  # noqa: E402
from ui.video_check import CheckDialog  # noqa: E402

HOST, PORT, PASSWORD = '198.51.100.7', 18554, 'hunter2'
URL = 'rtsp://admin:{}@{}:{}/live'.format(PASSWORD, HOST, PORT)


class PrivacyCase(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        privacy.reset()
        self.addCleanup(privacy.reset)


class ToolLineTests(PrivacyCase):
    """What a tool gives the window: 'text' is masked, 'real' has the address; no password in either."""

    def run_tool(self, tool, argv):
        events, printed = [], io.StringIO()
        with contextlib.redirect_stderr(printed):
            tool_host.run(tool, argv, events.append, queue.Queue())
        self.assertNotIn(HOST, printed.getvalue())
        return [event for event in events if event['ev'] in ('say', 'ask')]

    def check(self, events, *real):
        masked = '\n'.join(e.get('text', e.get('prompt', '')) for e in events)
        shown = '\n'.join(e.get('real', e.get('text', e.get('prompt', ''))) for e in events)
        for word in real:
            self.assertNotIn(word, masked)
            self.assertIn(word, shown)
        self.assertNotIn(PASSWORD, masked + shown)

    def test_the_video_check_and_its_json_stays_masked(self):
        path = os.path.join(tempfile.mkdtemp(), 'out.json')
        found = {'error': 'немає відповіді від {}'.format(URL), 'frames': {'frames': PORT}}
        with patch('tools.video_link_check.run_app', return_value=found), patch('tools.video_link_check.extra_checks'), \
                self.printed_to_events() as events:
            tool_host.run('video_link_check', [URL, '--backend', 'ffmpeg', '--analyze-s', '0', '--name', 'front',
                                               '--settings', 'defaults', '--json', path], events.append, queue.Queue())
        self.check(events, HOST, str(PORT))
        with open(path, encoding='utf-8') as handle:
            text = handle.read()
        self.assertNotIn(HOST, text)
        self.assertNotIn(PASSWORD, text)
        self.assertEqual(json.loads(text)['frames']['frames'], PORT)          # a number is a number, not a port

    @contextlib.contextmanager
    def printed_to_events(self):
        """The tool prints: as in robot.tool_host.main, its lines go over the channel."""
        events = []
        with contextlib.redirect_stdout(tool_host.Printed(events.append)):
            yield events

    def test_onvif_and_mtu(self):
        from tools import onvif_read, path_mtu_check
        with patch.object(onvif_read.OnvifReader, 'read_all', side_effect=onvif_read.OnvifError('немає ' + HOST)), \
                self.printed_to_events() as events:
            tool_host.run('onvif_read', [URL], events.append, queue.Queue())
        self.check(events, HOST)
        with patch.object(path_mtu_check, 'measure', side_effect=lambda host, name: path_mtu_check.Result(name, 1400)), \
                self.printed_to_events() as events:
            tool_host.run('path_mtu_check', [URL], events.append, queue.Queue())
        self.check(events, HOST)

    def test_robot_profiles_even_with_a_host_that_does_not_look_like_an_address(self):
        ProfileStore().add(RobotProfile('eyes', 'tcp_client', 'benchtunnel', 18347, detected=True,
                                        typed='benchtunnel 18347'), overwrite=True)
        self.addCleanup(ProfileStore().remove, 'eyes')
        for argv in (['list'], ['show', 'eyes']):
            with self.subTest(argv=argv):
                privacy.reset()
                self.check(self.run_tool('robot_profile', argv), 'benchtunnel', '18347')

    def test_a_probe_of_the_robot_link(self):
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            port = free.getsockname()[1]
        self.check(self.run_tool('mav_probe', ['tcp_client', '127.0.0.1', str(port), '--seconds', '1']), str(port))

    def test_every_tool_that_can_show_addresses_does_it_for_the_window(self):
        import importlib
        able = {tool for tool in tool_host.TOOLS
                if any('--show-addresses' in action.option_strings for action in tool_parser(tool)._actions)}
        self.assertEqual(set(tool_host.SHOWS_ADDRESSES), able)
        self.assertLessEqual({'video_link_check', 'onvif_read', 'path_mtu_check', 'mav_probe', 'robot_audit', 'robot_setup',
                              'robot_aux', 'robot_profile'}, able)
        for tool in able:
            with self.subTest(tool=tool), patch.object(importlib.import_module('tools.' + tool), 'main') as main:
                main.return_value = 0
                tool_host.run(tool, ['x'], Mock(), queue.Queue())
                self.assertEqual(main.call_args.args[0], ['--show-addresses', 'x'])

    def test_the_console_stays_masked(self):
        from tools import path_mtu_check
        out = io.StringIO()
        with patch.object(path_mtu_check, 'measure', side_effect=lambda host, name: path_mtu_check.Result(name, 1400)), \
                contextlib.redirect_stdout(out):
            path_mtu_check.main([URL])
        self.assertIn('198.51.*.*', out.getvalue())
        self.assertNotIn(HOST, out.getvalue())


def feed(runner, *events):
    raw = ''.join(json.dumps(event) + '\n' for event in events).encode()
    before, runner.process = runner.process, Mock(readAll=lambda: raw)
    runner._read()
    runner.process = before


SAY = {'ev': 'say', 'text': 'камера front: немає відповіді', 'real': 'камера {}: немає відповіді'.format(URL)}


class RunnerTests(PrivacyCase):
    def check_runner(self, runner, eye=None):
        eye, lines = eye or runner.eye, []
        eye.setChecked(False)
        runner.lineAdded.connect(lines.append)
        feed(runner, SAY, {'ev': 'ask', 'prompt': 'Підключити?', 'real': 'Підключити {}?'.format(HOST)})
        for on in (False, True, False, True):
            eye.setChecked(on)
            for text in (runner.output.toPlainText(), runner.prompt.text()):
                self.assertEqual(HOST in text, on)
                self.assertNotIn(PASSWORD, text)
        self.assertNotIn(HOST, ''.join(lines))                                 # the journal's copy
        feed(runner, SAY)                                                      # a new line under an open eye
        self.assertEqual(runner.output.toPlainText().count(HOST), 3)
        eye.setChecked(False)

    def test_lines_and_questions_of_a_tool(self):
        self.check_runner(ToolRunner())

    def test_the_first_line_names_the_camera_and_never_a_password(self):
        runner = ToolRunner()
        env = {'FRAMEGUARD_TOOL_SECRET_1': URL, 'FRAMEGUARD_TOOL_SECRET_PASSWORD': 'topsecret'}
        with patch('ui.tool_runner.QProcess.start'):
            runner.run('onvif_read', ['env:FRAMEGUARD_TOOL_SECRET_1', '--password', 'env:FRAMEGUARD_TOOL_SECRET_PASSWORD'],
                       env=env)
        self.assertIn('▶ pixi run onvif_read env:FRAMEGUARD_TOOL_SECRET_1', runner.output.toPlainText())
        runner.eye.setChecked(True)
        text = runner.output.toPlainText()
        self.assertIn('{}:{}/live'.format(HOST, PORT), text)
        self.assertIn('--password env:FRAMEGUARD_TOOL_SECRET_PASSWORD', text)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn('topsecret', text)

    def test_a_password_with_a_slash_is_not_shown_in_parts(self):
        for password in ('QQ/ZZ', 'QQ@WW/ZZ', 'QQ/WW@ZZ', '12/ZZ'):
            with self.subTest(password=password), patch('ui.tool_runner.QProcess.start'):
                runner, url = ToolRunner(), 'rtsp://admin:{}@{}/1'.format(password, HOST)
                runner.run('rtsp_check', ['env:FRAMEGUARD_TOOL_SECRET_1'], env={'FRAMEGUARD_TOOL_SECRET_1': url})
                runner.eye.setChecked(True)
                feed(runner, {'ev': 'say', 'text': privacy.mask('opening ' + url), 'real': 'opening ' + url})
                text = runner.output.toPlainText() + privacy.mask('opening ' + url)
                for part in password.replace('@', '/').split('/'):
                    self.assertNotIn(part, text.replace('env:FRAMEGUARD_TOOL_SECRET_1', '').replace('rtsp_check', ''))


class EveryEyeTests(PrivacyCase):
    """Walks through the window: each eye there is must be known here."""

    def setUp(self):
        super().setUp()
        store = ProfileStore()
        self.cameras = (Camera('front', 'rtsp://admin@{}:{}/live'.format(HOST, PORT)),)
        for name in ('eyes', 'other'):
            store.add(RobotProfile(name, 'tcp_client', HOST, PORT, cameras=self.cameras), overwrite=True)
            self.addCleanup(ProfileStore().remove, name)
        self.window = app.MainWindow(None, None)
        self.addCleanup(self.window.close)
        combo = self.window.source_type_combo
        combo.setCurrentIndex(combo.findData('rtsp'))
        self.window._confirm_selection()
        self.window._ip_profile_chosen('eyes')
        QApplication.processEvents()

    def eyes(self):
        return [button for button in self.window.findChildren(QToolButton) if button.isCheckable() and '👁' in button.text()]

    def known(self):
        pages, editor = self.window.robot_pages.pages, self.window.ip_page.camera_editor
        profile, service = pages[view.STEP_PROFILE], self.window.service_page
        return {editor.show_button: lambda: editor.table.item(0, 1).text(),
                profile.eye: profile.live.text,
                service.eye: service.args.text,
                service.runner.eye: service.runner.output.toPlainText,
                **{page.runner.eye: page.runner.output.toPlainText for page in pages.values()}}

    def test_every_eye_shows_and_hides(self):
        known = self.known()
        self.assertEqual({id(eye) for eye in self.eyes()}, {id(eye) for eye in known})
        service = self.window.service_page
        service.eye.setChecked(True)
        service.args.setText('--upstream=' + URL)
        service.eye.setChecked(False)
        for page in self.window.robot_pages.pages.values():
            feed(page.runner, SAY)
        feed(service.runner, SAY)
        for eye, text in known.items():
            with self.subTest(eye=eye.objectName(), text=eye.text(), parent=type(eye.parent()).__name__):
                for on in (True, False, True):
                    eye.setChecked(on)
                    self.assertEqual(HOST in text(), on, text())
                    self.assertNotIn(PASSWORD, text())

    def test_an_open_eye_stays_open_until_another_profile(self):
        window, known = self.window, self.known()
        for eye in known:
            eye.setChecked(True)
        window._load_cameras('eyes')                                           # the same profile again
        window._camera_list_saved(list(self.cameras))
        window.robot_pages.profiles_changed()
        window.robot_pages.pages[view.STEP_PROFILE].refresh()
        window.video_check_page.refresh()
        QApplication.processEvents()
        for eye in known:
            self.assertTrue(eye.isChecked(), (eye.objectName(), eye.text(), type(eye.parent()).__name__))
        self.assertIn(HOST, window.ip_page.camera_editor.table.item(0, 1).text())
        window._ip_profile_chosen('other')
        for eye in known:
            self.assertFalse(eye.isChecked(), (eye.objectName(), eye.text(), type(eye.parent()).__name__))
        self.assertNotIn(HOST, window.ip_page.camera_editor.table.item(0, 1).text())

    def test_the_check_dialog(self):
        dialog = CheckDialog('video_link_check', [('front', ['env:X'], {'X': URL})])
        self.addCleanup(dialog.done, 0)
        feed(dialog.runner, SAY)
        for on in (False, True, False):
            dialog.runner.eye.setChecked(on)
            self.assertEqual(HOST in dialog.runner.output.toPlainText(), on)
            self.assertNotIn(PASSWORD, dialog.runner.output.toPlainText())

    def test_the_connection_dialog(self):
        dialog = ConnectionDialog(None, ProfileStore().get('eyes'))
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        for on in (False, True, False):
            dialog.eye.setChecked(on)
            self.assertEqual((dialog.tcp_host.isVisibleTo(dialog), dialog.tcp_port.isVisibleTo(dialog)), (on, on))
            dialog.camera_editor.show_button.setChecked(on)
            self.assertEqual(HOST in dialog.camera_editor.table.item(0, 1).text(), on)
        self.assertEqual(dialog.tcp_host.text(), HOST)


class ServiceArgumentsTests(PrivacyCase):
    """The arguments can hold a password: the eye shows «***», the program still starts with the real one."""

    def setUp(self):
        super().setUp()
        self.page = ServicePage()
        self.addCleanup(self.page.shutdown)
        self.page.tool.setCurrentIndex(self.page.tool.findData('rtsp_impair_proxy'))
        self.page.eye.setChecked(True)

    def started(self):
        with patch.object(self.page.runner, 'run_program') as run:
            self.page.start()
        return run.call_args.args[2], run.call_args.kwargs['env']

    def type(self, text):
        self.page.args.setText(text)
        self.page.args.editingFinished.emit()

    def test_a_typed_password_is_hidden_at_once_and_kept(self):
        self.type('--upstream={} --listen 18654'.format(URL))
        shown = '--upstream=rtsp://admin:***@{}:{}/live --listen 18654'.format(HOST, PORT)
        self.assertEqual(self.page.args.text(), shown)
        self.assertEqual(self.started()[1], {'FRAMEGUARD_TOOL_SECRET_1': URL})
        self.page.eye.setChecked(False)
        self.assertNotIn(HOST, self.page.args.text())
        self.page.eye.setChecked(True)
        self.assertEqual(self.page.args.text(), shown)

    def test_editing_the_rest_keeps_the_password_and_a_new_one_replaces_it(self):
        self.type('--upstream={}'.format(URL))
        self.type(self.page.args.text().replace('/live', '/sub') + ' --listen 18655')
        self.assertEqual(self.started()[1], {'FRAMEGUARD_TOOL_SECRET_1': URL.replace('/live', '/sub')})
        self.type(self.page.args.text().replace(':***@', ':other@'))
        self.assertEqual(self.started()[1], {'FRAMEGUARD_TOOL_SECRET_1': URL.replace('/live', '/sub').replace(PASSWORD, 'other')})
        self.assertNotIn('other', self.page.args.text())

    def test_a_second_address_does_not_lose_the_first_password(self):
        self.type('--upstream={}'.format(URL))
        self.type('--also=rtsp://b:second@198.51.100.8/x ' + self.page.args.text())
        self.assertEqual(sorted(self.started()[1].values()), sorted(['rtsp://b:second@198.51.100.8/x', URL]))
        self.assertNotIn('second', self.page.args.text())

    def test_a_password_with_a_slash_never_stands_on_the_command_line(self):
        for url in ('rtsp://admin:pa/ss@{}/live'.format(HOST), 'rtsp://admin:p@a/ss@{}/live'.format(HOST)):
            for word in (url, '--upstream=' + url):
                with self.subTest(word=word):
                    self.type(word)
                    args, env = self.started()
                    self.assertEqual(env, {'FRAMEGUARD_TOOL_SECRET_1': url})
                    self.assertNotIn('ss@', ' '.join(args))

    def test_a_deleted_address_leaves_the_password_of_the_other(self):
        second = 'rtsp://b:second@198.51.100.8/x'
        for kept, gone in ((URL, second), (second, URL)):
            with self.subTest(kept=kept):
                self.type('--a={} --b={}'.format(gone, kept))
                self.type(self.page.args.text().split(' ')[1])
                self.assertEqual(self.started()[1], {'FRAMEGUARD_TOOL_SECRET_1': kept})

    def test_the_host_typed_anew_key_by_key_keeps_the_password(self):
        self.type('--upstream={}'.format(URL))
        start = self.page.args.text().split('@')[0]
        for text in (start + '@', start, start[:-1], start, start + '@1', start + '@198.51.100.9:554/live'):
            self.page.args.setText(text)
        self.page.args.editingFinished.emit()
        self.assertEqual(self.started()[1], {'FRAMEGUARD_TOOL_SECRET_1': 'rtsp://admin:{}@198.51.100.9:554/live'.format(PASSWORD)})

    def test_a_password_never_goes_to_another_address(self):
        """Which of the two passwords belongs to the new address cannot be told: nothing starts and the page says why."""
        self.type('--a={} --b=rtsp://b:second@198.51.100.8/x'.format(URL))
        self.type('--a=rtsp://c:***@198.51.100.9/y')
        with patch.object(self.page.runner, 'run_program') as run:
            self.assertFalse(self.page.start())
        run.assert_not_called()
        text = self.page.runner.output.toPlainText()
        self.assertIn('пароль', text)
        self.assertNotIn(PASSWORD, text + self.page.args.text())
        self.type('--a=rtsp://c:third@198.51.100.9/y')
        self.assertEqual(self.started()[1], {'FRAMEGUARD_TOOL_SECRET_1': 'rtsp://c:third@198.51.100.9/y'})


if __name__ == '__main__':
    unittest.main()
