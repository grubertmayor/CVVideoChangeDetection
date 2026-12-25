"""S10 U2: start window with three sources, the IP-camera window (top bar + tabs), STOP from Space / button / Pause."""
import ctypes
import os
import sys
import unittest
from unittest.mock import patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton, QWidget  # noqa: E402

import app  # noqa: E402
from app import MainWindow  # noqa: E402
from params import PARAM_SPECS  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from ui.main_window import TAB_TITLES  # noqa: E402


def contains(ancestor, widget):
    current = widget
    while current is not None:
        if current is ancestor:
            return True
        current = current.parentWidget()
    return False


class IpModeTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.window = MainWindow(None, None)
        self.window.show()

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()
        super().tearDown()

    def choose(self, source, profile=None):
        combo = self.window.source_type_combo
        combo.setCurrentIndex(combo.findData(source))
        self.window._confirm_selection()
        if profile is not None:
            self.window._ip_profile_chosen(profile)
        QApplication.processEvents()

    def journal_text(self):
        return '\n'.join(entry.line() for entry in self.window.journal.entries())

    def test_start_window_offers_three_sources_and_the_robot_choice(self):
        combo = self.window.source_type_combo
        self.assertEqual([combo.itemData(i) for i in range(combo.count())], ['camera', 'video', 'rtsp'])
        self.assertEqual(combo.itemText(2), 'IP-камери і робот')
        self.assertFalse(hasattr(self.window, 'ip_profile_combo'))
        self.choose('rtsp', '')
        page = self.window.ip_page
        self.assertFalse(hasattr(page.top_bar, 'profile_combo'))
        self.assertEqual(page.top_bar.profile_label.text(), 'без робота')
        page.show_robot_step('wheels')
        QTest.mouseClick(page.top_bar.profile_label, Qt.MouseButton.LeftButton)
        profiles = self.window.robot_pages.profile_page.profile_combo
        self.assertTrue(profiles.isVisible())
        self.assertEqual(profiles.itemData(0), '')
        self.assertIn('без робота', profiles.itemText(0))

    def test_saved_profiles_are_listed_and_the_last_choice_is_shown(self):
        ProfileStore().add(RobotProfile('robot7', 'tcp_client', '127.0.0.1', 5760), overwrite=True)
        self.addCleanup(lambda: ProfileStore().remove('robot7'))
        window = MainWindow(None, None)
        try:
            window.source_type_combo.setCurrentIndex(2)
            window._confirm_selection()
            profiles = window.robot_pages.profile_page.profile_combo
            self.assertGreaterEqual(profiles.findData('robot7'), 1)
            profiles.setCurrentIndex(profiles.findData('robot7'))
            profiles.activated.emit(profiles.currentIndex())
            self.assertEqual(window.ip_page.top_bar.profile_label.text(), 'robot7')
        finally:
            window.close()
        again = MainWindow(None, None)
        try:
            self.assertIn('robot7', again.last_choice_label.text())
            self.assertEqual(again.source_type_combo.currentData(), 'rtsp')
            again._confirm_selection()
            self.assertEqual(again.robot_pages.profile_page.profile_combo.currentData(), 'robot7')
        finally:
            again.close()

    def test_ip_mode_opens_the_tabbed_window_with_all_panels(self):
        self.choose('rtsp', '')
        page = self.window.ip_page
        self.assertIs(self.window.page_stack.currentWidget(), page)
        self.assertEqual([page.tabs.tabText(i) for i in range(page.tabs.count())], list(TAB_TITLES))
        self.assertTrue(contains(page.detector_tab, self.window.params_panel))
        self.assertTrue(contains(page.detector_tab, self.window.start_detection_button))
        self.assertTrue(contains(page.detector_tab, self.window.save_parameters_button))
        self.assertTrue(contains(page.detector_tab, self.window.screenshot_card))
        self.assertFalse(contains(page.settings_tab, self.window.rtsp_url))
        self.assertTrue(contains(page.robot_tab, page.camera_editor))
        self.assertTrue(contains(page.settings_tab, self.window.capture_backend))
        self.assertTrue(contains(page.control_tab, self.window.canvas))
        self.assertTrue(contains(page, self.window.confirm_change_button))       # the alert lies over the picture (S13 U1)
        # nothing lost: every registered parameter control is in the IP window
        for key, spec in PARAM_SPECS.items():
            if spec.ui:
                with self.subTest(key=key):
                    self.assertTrue(contains(page, self.window._param_controls[key]))

    def test_returning_to_the_webcam_window_puts_the_panels_back(self):
        self.choose('rtsp', '')
        self.window._show_selection_page()
        self.choose('camera')
        classic = self.window.configuration_page
        self.assertIs(self.window.page_stack.currentWidget(), classic)
        for widget in (self.window.params_panel, self.window.canvas, self.window.start_detection_button,
                       self.window.screenshot_card, self.window.camera_index):
            self.assertTrue(contains(classic, widget))
            self.assertFalse(contains(self.window.ip_page, widget))
        self.assertTrue(self.window.rtsp_controls.isHidden())

    def test_connect_and_disconnect_buttons_drive_the_rtsp_source(self):
        self.choose('rtsp', '')
        with patch.object(MainWindow, '_start_rtsp') as start, patch.object(MainWindow, '_stop_source') as stop:
            self.window.ip_page.connect_video_button.click()
            self.window.ip_page.disconnect_video_button.click()
        start.assert_called_once()
        stop.assert_called_once()

    def test_space_is_stop_on_every_tab_and_never_clicks_a_button(self):
        self.choose('rtsp', '')
        page = self.window.ip_page
        clicked = []
        page.connect_video_button.clicked.connect(lambda: clicked.append(1))
        for index in range(page.tabs.count()):
            page.tabs.setCurrentIndex(index)
            QApplication.processEvents()
            QTest.keyClick(self.window, Qt.Key.Key_Space)
        self.assertEqual(self.window.actions.stop_count, page.tabs.count())
        self.assertEqual(self.journal_text().count('Клавіатура: Пробіл → СТОП'), page.tabs.count())
        page.tabs.setCurrentIndex(0)
        page.connect_video_button.setFocus()
        QTest.keyClick(page.connect_video_button, Qt.Key.Key_Space)
        self.assertEqual(clicked, [])
        self.assertEqual(self.window.actions.stop_count, page.tabs.count() + 1)

    def test_space_in_a_text_field_types_and_still_stops(self):
        self.choose('rtsp', '')
        page = self.window.ip_page
        page.tabs.setCurrentWidget(page.settings_tab)
        page.settings_tabs.setCurrentIndex(page.settings_tabs.count() - 1)
        self.window.service_page.eye.setChecked(True)
        field = self.window.service_page.args
        field.setText('ab')
        field.setFocus()
        field.end(False)
        QTest.keyClick(field, Qt.Key.Key_Space)
        self.assertEqual(field.text(), 'ab ')
        self.assertEqual(self.window.actions.stop_count, 1)

    def test_space_in_a_message_box_over_the_window_is_stop(self):
        from PySide6.QtWidgets import QMessageBox
        self.choose('rtsp', '')
        box = QMessageBox(QMessageBox.Icon.Warning, 'x', 'y', QMessageBox.StandardButton.Ok, self.window)
        box.setModal(True)
        box.show()
        QApplication.processEvents()
        QTest.keyClick(box, Qt.Key.Key_Space)
        self.assertEqual(self.window.actions.stop_count, 1)
        box.close()

    def test_a_cancelled_close_keeps_the_keyboard_stop(self):
        from unittest.mock import Mock
        self.choose('rtsp', '')
        worker = Mock()
        worker.isRunning.return_value = True
        worker.wait.return_value = False                     # the source does not stop: the close is cancelled
        self.window.worker = worker
        with patch.object(app.QMessageBox, 'warning'):
            self.window.close()
        self.window.worker = None
        QApplication.processEvents()
        QTest.keyClick(self.window, Qt.Key.Key_Space)
        self.assertEqual(self.window.actions.stop_count, 1)

    def test_the_detection_chip_follows_the_detector_not_the_link_state(self):
        from unittest.mock import Mock
        self.choose('rtsp', '')
        worker = Mock()
        worker.isRunning.return_value = True
        worker.link_numbers.return_value = None
        worker.take_metrics.return_value = {'stream_lag_ms': 40.0}
        self.window.worker = worker
        self.window.worker_source_type = 'rtsp'
        self.window.start_detection_button.setText(app.S.DETECTION_ACTIVE)
        self.window.status_chip.setText(app.S.CHIP_SIGNAL_DEGRADED)
        self.window._update_top_bar()
        self.window.worker = None
        self.assertEqual(self.window.ip_page.top_bar.detection_chip.text(), 'Детекція: увімк')

    def test_space_does_nothing_in_the_webcam_window(self):
        self.choose('camera')
        QTest.keyClick(self.window, Qt.Key.Key_Space)
        self.assertEqual(self.window.actions.stop_count, 0)

    def test_top_bar_stop_button(self):
        self.choose('rtsp', '')
        self.window.ip_page.top_bar.stop_button.click()
        self.assertIn('Екран: кнопка СТОП → СТОП', self.journal_text())
        self.assertIn('робота не підключено', self.journal_text())

    def test_webcam_and_video_keep_the_classic_window(self):
        for source in ('camera', 'video'):
            with self.subTest(source=source):
                self.choose(source)
                self.assertIs(self.window.page_stack.currentWidget(), self.window.configuration_page)
                self.assertTrue(contains(self.window.configuration_page, self.window.params_panel))
                self.window._show_selection_page()

    def test_rtsp_argument_opens_the_ip_window_with_a_session_camera(self):
        calls = []
        with patch.object(MainWindow, '_start_worker', lambda self, *a, **k: calls.append(a)), \
                patch.object(MainWindow, '_ensure_stopped', return_value=True):
            window = MainWindow(app.parse_arguments(['--rtsp', 'rtsp://cam.example/live']), None)
            try:
                for _ in range(50):
                    if calls:
                        break
                    QApplication.processEvents()
                self.assertIs(window.page_stack.currentWidget(), window.ip_page)
                self.assertEqual(window.ip_page.top_bar.profile_label.text(), 'без робота')
            finally:
                window.close()
        self.assertEqual(calls[0][:2], ('rtsp', 'rtsp://cam.example/live'))


@unittest.skipUnless(sys.platform == 'win32', 'RegisterHotKey is Windows only')
class GlobalStopTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_pause_hotkey_message_stops_and_is_unregistered_on_close(self):
        from ui import global_hotkey
        with patch.dict(os.environ, {'FRAMEGUARD_GLOBAL_HOTKEY': '1'}):
            window = MainWindow(None, None)
        try:
            window.source_type_combo.setCurrentIndex(2)
            window._confirm_selection()
            hotkey = window.global_hotkey
            if not hotkey.registered:
                self.skipTest('Pause is held by another program: ' + hotkey.error)
            thread = ctypes.windll.kernel32.GetCurrentThreadId()
            ctypes.windll.user32.PostThreadMessageW(thread, global_hotkey.WM_HOTKEY, hotkey.hotkey_id, 0)
            for _ in range(20):
                QApplication.processEvents()
            self.assertEqual(window.actions.stop_count, 1)
            self.assertIn('Клавіатура: Pause (глобально) → СТОП',
                          '\n'.join(e.line() for e in window.journal.entries()))
        finally:
            window.close()
            QApplication.processEvents()
        self.assertFalse(hotkey.registered)
        again = global_hotkey.GlobalHotkey(lambda: None)
        self.assertTrue(again.register(), again.error)          # the key was given back
        again.unregister()

    def test_a_window_handle_windows_refuses_falls_back_to_the_thread(self):
        from ui import global_hotkey
        hotkey = global_hotkey.GlobalHotkey(lambda: None)
        try:
            if not hotkey.register(0x7FFF0001):              # no such window
                self.skipTest('Pause is held by another program: ' + hotkey.error)
            self.assertIsNone(hotkey.hwnd)
        finally:
            hotkey.unregister()

    def test_tests_do_not_take_the_key_by_default(self):
        window = MainWindow(None, None)
        try:
            window.source_type_combo.setCurrentIndex(2)
            window._confirm_selection()
            self.assertFalse(window.global_hotkey.registered)
        finally:
            window.close()


if __name__ == '__main__':
    unittest.main()
