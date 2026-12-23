import os
import tempfile
import unittest

from tests import WatchdogTestCase
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QLabel,
    QLineEdit,
    QWidget,
)

import app
from app import MainWindow
from params import PARAM_SPECS


RTSP_URL = 'rtsp://user:password@camera.example:554/live'

FORBIDDEN_CARD_TITLES = (
    'MOG2 PARAMETERS',
    'GSOC PARAMETERS',
)

FORBIDDEN_SECTION_TITLES = (
    'PREPROCESSING',
    'MOTION COMPENSATION',
    'BACKGROUND MODEL',
    'VARIANCE THRESHOLDS',
    'SHADOWS',
    'LEARNING',
    'MORPHOLOGY',
    'THRESHOLDS',
    'BLINKING SUPPRESSION',
    'NOISE REMOVAL',
)


class FakeSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot, *args, **kwargs):
        self.slots.append(slot)
        return None

    def emit(self, *args, **kwargs):
        for slot in tuple(self.slots):
            slot(*args)


class FakeCaptureWorker:
    calls = []

    statusChanged = FakeSignal()
    errorOccurred = FakeSignal()
    alertRaised = FakeSignal()
    finished = FakeSignal()

    def __init__(self, *args, **kwargs):
        self.__class__.calls.append(args)

    def start(self):
        self.errorOccurred.emit(
            app.rtsp_connection_error('tcp', '461 Unsupported Transport', RTSP_URL)
        )

    def isRunning(self):
        return False

    def take_display_frame(self):
        return None


class LegacyAlgorithmCardRemovalTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        cls.settings_directory = tempfile.TemporaryDirectory()
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            cls.settings_directory.name,
        )

    @classmethod
    def tearDownClass(cls):
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            '',
        )
        cls.settings_directory.cleanup()

    def setUp(self):
        self.window = MainWindow(None, None)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()

    def test_empty_algorithm_cards_and_sections_are_removed(self):
        for name in ('legacyCard:mog2', 'legacyCard:gsoc'):
            with self.subTest(name=name):
                self.assertIsNone(self.window.findChild(QWidget, name))

        headings = [
            label.text()
            for label in self.window.findChildren(QLabel)
            if label.objectName() in ('cardHeading', 'sectionHeading')
        ]
        for title in FORBIDDEN_CARD_TITLES + FORBIDDEN_SECTION_TITLES:
            with self.subTest(title=title):
                self.assertNotIn(title, headings)

    def test_generated_algorithm_parameters_still_follow_selection(self):
        controls = self.window._parameter_controls()
        for key in (
            'mog2_history',
            'mog2_detect_shadows',
            'gsoc_samples',
            'gsoc_motion_compensation',
            'preprocessing_blur_size',
            'morph_open_size',
            'morph_close_size',
        ):
            with self.subTest(key=key):
                self.assertIn(key, controls)

        subsections = {
            widget.objectName(): widget
            for widget in self.window.params_panel.findChildren(QWidget)
            if widget.objectName().startswith('paramSubsection:')
        }
        self.assertIn('paramSubsection:MOG2', subsections)
        self.assertIn('paramSubsection:GSOC', subsections)

        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('mog2')
        )
        self.window._confirm_selection()
        self.assertFalse(subsections['paramSubsection:MOG2'].isHidden())
        self.assertTrue(subsections['paramSubsection:GSOC'].isHidden())

        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('gsoc')
        )
        self.window._confirm_selection()
        self.assertTrue(subsections['paramSubsection:MOG2'].isHidden())
        self.assertFalse(subsections['paramSubsection:GSOC'].isHidden())


class RtspSourceOwnershipTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        cls.settings_directory = tempfile.TemporaryDirectory()
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            cls.settings_directory.name,
        )

    @classmethod
    def tearDownClass(cls):
        QSettings.setPath(
            QSettings.Format.IniFormat,
            QSettings.Scope.UserScope,
            '',
        )
        cls.settings_directory.cleanup()

    def setUp(self):
        self.window = MainWindow(None, None)
        self.window.source_type_combo.setCurrentIndex(
            self.window.source_type_combo.findData('rtsp')
        )
        self.window._confirm_selection()
        self.window.rtsp_transport.setCurrentIndex(
            self.window.rtsp_transport.findData('tcp')
        )
        self.window.rtsp_open_timeout.setValue(5.0)
        QApplication.processEvents()

    def tearDown(self):
        self.window.rtsp_open_timeout.setValue(5.0)
        self.window.rtsp_transport.setCurrentIndex(
            self.window.rtsp_transport.findData('tcp')
        )
        self.window.close()
        QApplication.processEvents()

    def test_parameters_panel_has_no_rtsp_source_duplicates(self):
        headings = [
            label.text()
            for label in self.window.params_panel.findChildren(QLabel)
            if label.objectName() == 'paramSectionHeading'
        ]
        self.assertNotIn('Джерело та захоплення', headings)

        for key in ('rtsp_transport', 'rtsp_open_timeout_s'):
            with self.subTest(key=key):
                self.assertIn(key, PARAM_SPECS)
                self.assertFalse(PARAM_SPECS[key].ui)
                self.assertNotIn(key, self.window._parameter_controls())
                self.assertIsNone(
                    self.window.params_panel.findChild(QWidget, 'paramLabel:' + key)
                )
                self.assertIsNone(
                    self.window.params_panel.findChild(QWidget, 'paramControl:' + key)
                )

    def test_only_timeout_belongs_to_video_and_transport_remains_available_to_cli(self):
        transport = self.window.findChild(QComboBox, 'sourceRtspTransport')
        timeout = self.window.findChild(QDoubleSpinBox, 'sourceRtspOpenTimeout')
        url = self.window.findChild(QLineEdit, 'sourceRtspUrl')

        for widget in (url, transport, timeout):
            with self.subTest(widget=widget.objectName()):
                self.assertIsNotNone(widget)
                self.assertEqual(self.window.rtsp_controls.isAncestorOf(widget), widget is timeout)
                self.assertTrue(widget.isEnabled())
        self.assertEqual(
            [transport.itemData(i) for i in range(transport.count())],
            ['tcp', 'udp'],
        )
        self.assertEqual(timeout.value(), 5.0)

    def test_ip_camera_transport_and_timeout_reach_capture_worker(self):
        transport = self.window.findChild(QComboBox, 'sourceRtspTransport')
        timeout = self.window.findChild(QDoubleSpinBox, 'sourceRtspOpenTimeout')
        url = self.window.findChild(QLineEdit, 'sourceRtspUrl')
        url.setText(RTSP_URL)
        transport.setCurrentIndex(transport.findData('udp'))
        timeout.setValue(7.5)

        FakeCaptureWorker.calls = []
        with patch.object(app, 'CaptureWorker', FakeCaptureWorker), \
                patch.object(app.QMessageBox, 'critical', return_value=None), \
                patch('builtins.print'):
            self.window.connect_rtsp_button.click()

        self.assertEqual(len(FakeCaptureWorker.calls), 1)
        call = FakeCaptureWorker.calls[0]
        self.assertEqual(call[0], 'rtsp')
        self.assertEqual(call[1], RTSP_URL)
        self.assertEqual(call[3]['rtsp_open_timeout_s'], 7.5)
        self.assertEqual(call[7], 'udp')
        self.assertEqual(self.window.settings_values['rtsp_transport'], 'udp')


if __name__ == '__main__':
    unittest.main()
