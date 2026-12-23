"""S10 U10: the window end to end, offscreen, without hardware: fake_robot (ArduPilot-like, pass-through outputs) and
a bench camera (MediaMTX + an FFmpeg-encoded clock stream).

Робот → Профіль → «Створити профіль…», Схема коліс → «З параметрів робота» → «Прийняти» → «Зберегти»,
Функції → «Додати функцію» (лампа on RC 9), the camera, «Підключити відео» + «Підключити робота», ARM with
the remote (a scripted remote: FRAMEGUARD_TEST_JOYSTICK_FILE), «лампа» from the screen, «Запис відео» for 20 s,
СТОП, Журнал → Поїздки → «Звіт поїздки».
"""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import WatchdogTestCase
from tests.test_control_input import ARM, ESTOP, GUID, MODE, STR, THR, TX12, buttons_mapping

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MEDIAMTX = ROOT / '.bench' / 'mediamtx' / 'mediamtx.exe'
RTSP_PORT, SRT_PORT, RTP_PORT = 8774, 8810, 8720
SF_UP, SF_DOWN = -1.0, 1.0
RECORD_S = 20.0


def wait(predicate, seconds, step=0.02):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(step)
    QApplication.processEvents()
    return bool(predicate())


class ScriptedRemote:
    """The TX12 of the robot process: a JSON file it reads again on each change (robot.joystick.FileJoystickSource)."""

    def __init__(self, path):
        self.path = path
        self.axes = {ARM: SF_UP, MODE: -1.0, ESTOP: -1.0, THR: 0.0, STR: 0.0}
        self.write()

    def write(self, buttons=None):
        data = {'device': TX12, 'axes': {str(k): v for k, v in self.axes.items()}, 'buttons': buttons or {}}
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        for _ in range(100):                    # the robot process may have it open this instant (Windows)
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                time.sleep(0.01)
        os.replace(tmp, self.path)

    def axis(self, index, value):
        self.axes[index] = value
        self.write()


def start_bench_camera(case, folder):
    from tools.sim import bench_camera
    server = bench_camera.start_mediamtx(str(MEDIAMTX), RTSP_PORT, SRT_PORT, RTP_PORT, Path(folder, 'mediamtx'))
    case.addCleanup(lambda: (server.kill(), server.wait(5)))
    camera = bench_camera.Camera('weak', bench_camera.PROFILES['weak'], RTSP_PORT, seconds=600)
    time.sleep(1.0)
    camera.start()
    case.addCleanup(lambda: (camera.stop_event.set(), camera.join(10)))
    return 'rtsp://127.0.0.1:{}/weak'.format(RTSP_PORT)


class CameraSwapProcessTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        import app
        from tests.robot_helpers import start_robot
        from tests.test_robot_link import free_port
        from robot.robot_profiles import ProfileStore, RobotProfile
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(folder, 'remote.json')
        self.enterContext(mock.patch.dict(os.environ, FRAMEGUARD_TEST_JOYSTICK_FILE=path,
                                          FRAMEGUARD_ROBOT_SETTINGS_DIR=folder, FRAMEGUARD_RUNS_DIR=folder))
        self.remote = ScriptedRemote(path)
        robot = start_robot('--prearm-seconds', '0')
        self.addCleanup(robot.stop)
        ProfileStore().add(RobotProfile('swap', 'udp', '127.0.0.1', robot.port, local_port=free_port()))
        w = self.window = app.MainWindow(None, None)
        self.addCleanup(w.close)
        w.show()
        w.source_type_combo.setCurrentIndex(w.source_type_combo.findData('rtsp'))
        w._confirm_selection()
        w._ip_profile_chosen('swap')
        self.controller = w.robot_ui.controller
        self.addCleanup(self.controller.disconnect_robot)

    def connect(self, count, button=0):
        from robot.cameras import Camera
        from robot.control_input import MappingStore
        from robot.settings import default_robot_settings_dir
        from tests.test_control_input import mapping
        entry = dict(source=dict(kind='button', index=button), on=[1], label='SA')
        MappingStore(default_robot_settings_dir()).save(mapping(aux={'camera_swap': entry}))
        w = self.window
        w.cameras.set_cameras([Camera(name, hd_url='rtsp://localhost/' + name, role='extra' if i else 'main')
                               for i, name in enumerate(('front', 'rear', 'side')[:count])])
        w._load_cameras('swap')
        self.view = w.ip_page.cameras_view
        w.ip_page.connect_robot_button.click()
        self.assertTrue(wait(lambda: (w.robot_ui.status or {}).get('joystick') and
                             w.robot_ui.status.get('link') == 'CONNECTED', 20), self.journal())
        self.client = self.controller.client
        self.extras = dict(w.cameras.extras)
        self.start = self.enterContext(mock.patch.object(w, '_start_worker'))
        self.extra_start = self.enterContext(mock.patch('ui.extra_camera.ExtraCamera.start'))
        w._connect_cameras()
        self.start.assert_called_once()
        self.assertEqual(self.extra_start.call_count, count - 1)
        self.start.reset_mock()
        self.extra_start.reset_mock()

    def journal(self):
        return '\n'.join(e.line() for e in self.window.journal.entries())

    def press(self, buttons, expected):
        before = self.journal().count('Пульт: SA →')
        changes = self.journal().count('основна камера:')
        self.remote.write(dict.fromkeys(buttons, True))
        self.assertTrue(wait(lambda: self.journal().count('Пульт: SA →') > before, 3), self.journal())
        wait(lambda: False, 0.65)
        self.assertEqual(self.view.main, expected)
        self.remote.write(dict.fromkeys(buttons, False))
        wait(lambda: False, 0.25)
        self.assertEqual(self.view.main, expected)
        self.assertEqual(self.journal().count('Пульт: SA →'), before + 1)
        self.assertEqual(self.journal().count('основна камера:'), changes + int(bool(self.extras)))
        self.assertEqual(self.window.cameras.setup.detector().name, 'front')
        self.assertEqual(self.window.cameras.extras, self.extras)
        self.assertIs(self.controller.client, self.client)
        self.assertTrue(self.controller.connected)
        self.start.assert_not_called()
        self.extra_start.assert_not_called()

    def test_two_presses_and_hold(self):
        self.connect(2)
        self.press([0], 'rear')
        self.assertIn('Пульт: SA → основна камера: rear', self.journal())
        self.press([0], 'front')

    def test_three_cameras_remapped(self):
        self.connect(3, button=7)
        for name in ('rear', 'side', 'front'):
            self.press([7], name)

    def test_single_camera_reason(self):
        self.connect(1)
        self.press([0], 'front')
        self.assertIn('потрібні дві камери', self.journal())

    def test_duplicate_bindings_and_tx12_mirror(self):
        from ui.bindings import Binding
        self.connect(2)
        for button in ('B0', 'B4'):
            self.window.action_bindings.bindings = [Binding('joy:' + button, 'press', 'video.swap')]
            self.press([0, 4], 'rear' if button == 'B0' else 'front')


class FileJoystickTests(WatchdogTestCase):
    def test_the_robot_process_reads_its_remote_from_the_file(self):
        from robot.joystick import FileJoystickSource
        folder = tempfile.mkdtemp(prefix='joyfile_')
        self.addCleanup(shutil.rmtree, folder, True)
        remote = ScriptedRemote(os.path.join(folder, 'remote.json'))
        source = FileJoystickSource(remote.path)
        self.assertIsNotNone(source.open(None))
        self.assertEqual(source.read().axes[ARM], SF_UP)
        remote.axis(ARM, SF_DOWN)                          # at once: no new mtime needed
        self.assertEqual(source.read().axes[ARM], SF_DOWN)
        with open(os.path.join(folder, 'bad.json'), 'w', encoding='utf-8') as f:
            f.write('{"axes": {}}')
        bad = FileJoystickSource(os.path.join(folder, 'bad.json'))
        self.assertEqual(bad.devices(), [])                # no device: no remote, no crash


@unittest.skipUnless(MEDIAMTX.is_file() and importlib.util.find_spec('av'), 'needs .bench/mediamtx and PyAV')
class FirstRobotEndToEndTest(WatchdogTestCase):
    WATCHDOG_SECONDS = 240

    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        from robot.control_input import MappingStore
        from robot.settings import default_robot_settings_dir
        from tests.robot_helpers import start_robot
        self.folder = tempfile.mkdtemp(prefix='e2e_s10_')
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.runs = os.path.join(self.folder, 'runs')
        os.makedirs(self.runs)
        for name, value in (('FRAMEGUARD_RUNS_DIR', self.runs),
                            ('FRAMEGUARD_TEST_JOYSTICK_FILE', os.path.join(self.folder, 'remote.json'))):
            os.environ[name] = value
            self.addCleanup(os.environ.pop, name, None)
        self.remote = ScriptedRemote(os.environ['FRAMEGUARD_TEST_JOYSTICK_FILE'])
        MappingStore(default_robot_settings_dir()).save(buttons_mapping())   # the remote's mapping (Робот → Пульт, done once)
        self.robot = start_robot('--outputs', 'passthrough', '--prearm-seconds', '0',
                                 '--param', 'SERVO1_FUNCTION=51', '--param', 'SERVO2_FUNCTION=53',
                                 '--param', 'SERVO3_FUNCTION=55', '--param', 'SERVO4_FUNCTION=56')
        self.addCleanup(self.robot.stop)
        self.camera_url = start_bench_camera(self, self.folder)
        import app
        self.window = app.MainWindow(None, None)
        self.addCleanup(self.close)
        self.window.resize(1400, 860)
        if os.environ.get('FRAMEGUARD_E2E_SHOTS'):        # real fonts (platform windows), never on the screen
            from PySide6.QtCore import Qt
            self.window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.window.show()
        self.addCleanup(self.forget_profile)

    def close(self):
        self.window.close()
        QApplication.processEvents()
        for key in ('recording/enabled', 'recording/folder'):
            self.window.settings_store.remove(key)

    def forget_profile(self):
        from robot.robot_profiles import ProfileStore
        if 'e2e' in ProfileStore().names():
            ProfileStore().remove('e2e')

    # -- helpers ------------------------------------------------------------------------------------------------
    def journal(self):
        return '\n'.join(entry.line() for entry in self.window.journal.entries())

    def run_page_tool(self, page, click, answers=()):
        """Click a page's button and wait for its tool; «Так» to each question."""
        codes = []
        page.runner.finished.connect(codes.append)
        click()
        answers = list(answers)
        deadline = time.monotonic() + 90
        while not codes and time.monotonic() < deadline:
            QApplication.processEvents()
            if not page.runner.ask_row.isHidden() and answers:
                answer = answers.pop(0)
                if answer == 'candidate':
                    self.assertGreater(page.candidates.count(), 0)
                    page.accept_button.click()
                    page.save_button.click()
                else:
                    page.runner.yes.click() if answer == 'так' else page.runner.reply(answer)
            time.sleep(0.02)
        QApplication.processEvents()
        page.runner.finished.disconnect(codes.append)
        self.assertEqual(codes[:1], [0], page.runner.output.toPlainText())
        return page.runner.output.toPlainText()

    def button(self, page, text):
        return next(b for b in page.findChildren(QPushButton) if b.text() == text)

    def status(self):
        return self.window.robot_ui.status or {}

    def shot(self, name, tab=None):
        """docs/ui_screens/U10_<name>.png when FRAMEGUARD_E2E_SHOTS names the folder (the report; not in test runs)."""
        folder = os.environ.get('FRAMEGUARD_E2E_SHOTS')
        if not folder:
            return
        from PySide6.QtCore import Qt
        if tab is not None:
            self.window.ip_page.tabs.setCurrentIndex(tab)
        wait(lambda: False, 0.5)
        image = self.window.grab().toImage().scaledToWidth(1100, Qt.TransformationMode.SmoothTransformation)
        image.save(os.path.join(folder, 'U10_{}.png'.format(name)), 'PNG', 9)

    # -- the path of a first robot ----------------------------------------------------------------------------
    def test_first_robot_from_profile_to_ride_report(self):
        window, pages = self.window, self.window.robot_pages
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
        window._confirm_selection()

        # 1. Save a UDP profile through the same tool as the console, without probing on save.
        from ui.robot_pages import ConnectionDialog
        from robot.robot_profiles import ProfileStore
        profile_page = pages.profile_page

        def fill(dialog):
            dialog.name.setText('e2e')
            dialog.remote.setText('127.0.0.1')
            dialog.remote_port.setValue(self.robot.port)
            dialog.save.click()
            return dialog.result()

        with mock.patch.object(ConnectionDialog, 'exec', fill):
            out = self.run_page_tool(profile_page, profile_page.add)
        self.assertIn('Профіль «e2e» збережено', out)
        self.assertNotIn(str(self.robot.port), out)
        profile = ProfileStore().get('e2e')
        self.assertEqual((profile.transport, profile.local_port, profile.host, profile.port),
                         ('udp', 14550, '127.0.0.1', self.robot.port))
        combo = profile_page.profile_combo
        index = combo.findData('e2e')
        self.assertGreaterEqual(index, 0, [combo.itemText(i) for i in range(combo.count())])
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        self.assertEqual(pages.profile, 'e2e')

        # 2. Select and save the first candidate from the robot's parameters.
        wheels = pages.pages['wheels']
        out = self.run_page_tool(wheels, wheels.read_button.click, answers=['candidate'])
        self.assertIn('direct: газ RC3; кермо RC1', out)

        # 3. Функції → «Додати функцію…»: «лампа» on RC 9
        functions = pages.pages['functions']
        functions.action.setCurrentIndex(functions.action.findData('add'))
        functions.function_name.setText('лампа')
        functions.output_type.setCurrentIndex(functions.output_type.findData('rc'))
        functions.number.setValue(9)
        functions.pwm.setText('1100 1900')
        self.run_page_tool(functions, functions.execute.click, answers=['так', 'так'])

        # 4. the camera of the robot, and the video settings: recording allowed, into the test folder
        from robot.cameras import Camera
        window.cameras.set_cameras([Camera('front', hd_url=self.camera_url, sd_url=self.camera_url, transport='tcp')])
        window._load_cameras('e2e')
        record = window.video_record.settings_widget.controls
        record['enabled'].setChecked(True)
        record['folder'].setText(self.runs)
        record['folder'].editingFinished.emit()
        window.ip_page.journal_tab.runs.folder = self.runs

        # 5. «Підключити відео» and «Підключити робота»
        page = window.ip_page
        page.connect_video_button.click()
        self.assertTrue(wait(lambda: window.worker is not None and window.worker.take_metrics().get('processing_fps', 0)
                             > 0, 30), self.journal())
        page.connect_robot_button.click()
        self.assertTrue(wait(lambda: self.status().get('link') == 'CONNECTED' and self.status().get('joystick'), 30),
                        self.journal())
        import ctypes                                   # the control loop runs above the window's priority
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, window.robot_ui.controller.client.process.pid)
        self.addCleanup(ctypes.windll.kernel32.CloseHandle, handle)
        self.assertEqual(ctypes.windll.kernel32.GetPriorityClass(handle), 0x8000)       # ABOVE_NORMAL
        self.assertTrue(wait(lambda: self.status().get('p50_ms') is not None, 10))
        self.assertLessEqual(self.status()['p50_ms'], self.status()['max_ms'])       # the send period of 10 s

        # 6. ARM with the remote (SF: DISARM -> ARM). The robot process asks its questions (RC override arms in
        # software) as dialogs over the video: «Так» to each; an ARM edge while one is open is refused, so the
        # operator flips SF again
        answered = []

        def answer_dialogs():
            dialog = window.robot_ui.dialog
            if dialog is not None and not dialog.isHidden():
                answered.append(dialog.windowTitle())
                dialog.yes.click()
            return False

        from robot.teleop_process import control_armed

        def armed():                    # RC override: a software ARM (the sticks drive, the autopilot disarmed)
            answer_dialogs()
            return control_armed(self.status())
        for _attempt in range(3):
            wait(answer_dialogs, 2.0)                           # questions of the connect first
            self.remote.axis(ARM, SF_UP)
            wait(lambda: False, 0.3)
            self.remote.axis(ARM, SF_DOWN)
            if wait(armed, 8):
                break
        self.assertTrue(armed(), '{}\n{}'.format(self.status().get('why'), self.journal()))
        self.assertTrue(wait(lambda: self.status().get('why') == '', 5), self.status().get('why'))   # HUD: moves
        self.assertIn('ПРОГРАМНИЙ ARM', page.top_bar.arm_chip.text())

        # 7. «лампа» from the screen: RC 9 goes to 1900 µs on the robot
        self.assertTrue(wait(lambda: 'лампа' in page.functions_bar.controls, 10), self.status().get('aux_rows'))
        page.functions_bar.controls['лампа'].click()
        self.assertTrue(wait(lambda: self.robot.rc_in[9] == 1900, 10), self.robot.rc_in)
        self.assertIn('лампа', self.journal())

        # 8. «Запис поїздки» and «Запис відео» for 20 s
        page.record_ride_button.click()
        self.assertTrue(wait(lambda: bool(self.status().get('recording')), 10), self.journal())
        page.record_video_button.click()
        self.assertTrue(window.video_record.recording.recording)
        writer = window.video_record.recording.writer
        wait(lambda: False, RECORD_S)
        self.shot('control_ride', tab=0)                 # armed (software), «лампа» on, ride and video recording
        page.record_video_button.click()
        self.assertFalse(window.video_record.recording.recording)
        self.assertGreater(writer.frames, RECORD_S * 15 * 0.5, self.journal())
        self.assertEqual(os.path.normcase(os.path.dirname(os.path.abspath(writer.path))),
                         os.path.normcase(os.path.abspath(self.runs)))          # next to the ride's journal
        page.record_ride_button.click()

        # 9. СТОП: control ends (neutral until a new ARM)
        page.top_bar.stop_button.click()
        self.assertTrue(wait(lambda: not control_armed(self.status()), 10), self.journal())
        self.assertIn('СТОП', self.journal())

        # 10. Журнал → Поїздки: journal + CSV + video of the ride in one row, «Звіт поїздки» runs ride_report
        window.robot_ui.disconnect()
        self.assertTrue(wait(lambda: window.robot_ui.controller.client is None, 15))
        runs = page.journal_tab.runs
        self.assertTrue(wait(lambda: (runs.refresh(), any(r['journal'] and r['csv'] and r['video']
                                                          for r in runs.runs))[1], 10), os.listdir(self.runs))
        row = next(i for i, r in enumerate(runs.runs) if r['journal'] and r['csv'] and r['video'])
        runs.table.selectRow(row)
        dialog = runs.report()
        self.addCleanup(runs.shutdown)
        self.assertTrue(wait(lambda: not dialog.runner.running, 60))
        report = dialog.runner.output.toPlainText()
        self.assertEqual(dialog.runner.exit_code, 0, report)
        self.assertIn('ride_report', report)
        page.tabs.setCurrentIndex(page.tabs.count() - 1)
        page.journal_tab.tabs.setCurrentIndex(1)
        self.shot('journal_rides')
        if os.environ.get('FRAMEGUARD_E2E_SHOTS'):
            from PySide6.QtCore import Qt
            dialog.resize(900, 600)
            dialog.grab().toImage().scaledToWidth(900, Qt.TransformationMode.SmoothTransformation).save(
                os.path.join(os.environ['FRAMEGUARD_E2E_SHOTS'], 'U10_ride_report.png'), 'PNG', 9)


if __name__ == '__main__':
    unittest.main()
