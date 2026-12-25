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


class RtspSourceBlockTests(WatchdogTestCase):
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
        QApplication.processEvents()

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()

    def test_video_exposes_timeout_while_cli_inputs_stay_hidden(self):
        url = self.window.findChild(QLineEdit, 'sourceRtspUrl')
        transport = self.window.findChild(QComboBox, 'sourceRtspTransport')
        timeout = self.window.findChild(QDoubleSpinBox, 'sourceRtspOpenTimeout')

        self.assertIsNotNone(url)
        self.assertIsNotNone(transport)
        self.assertIsNotNone(timeout)
        for widget in (url, transport):
            self.assertFalse(widget.isVisibleTo(self.window))
            self.assertTrue(widget.isEnabled(), widget.objectName())
        self.assertTrue(self.window.rtsp_controls.isAncestorOf(timeout))
        self.assertFalse(timeout.isHidden())
        self.assertTrue(timeout.isEnabled())
        self.assertIn('rtsp://user:password@host:554/path', url.toolTip())
        self.assertEqual([transport.itemData(i) for i in range(transport.count())],
                         ['tcp', 'udp'])
        self.assertEqual(timeout.value(), 10.0)

    def test_typing_url_and_starting_passes_exact_url_to_factory(self):
        url = self.window.findChild(QLineEdit, 'sourceRtspUrl')
        self.assertIsNotNone(url)
        url.setText(RTSP_URL)

        FakeCaptureWorker.calls = []
        with patch.object(app, 'CaptureWorker', FakeCaptureWorker), \
                patch.object(app.QMessageBox, 'critical', return_value=None), \
                patch('builtins.print') as printed:
            self.window.connect_rtsp_button.click()

        self.assertEqual(len(FakeCaptureWorker.calls), 1)
        self.assertEqual(FakeCaptureWorker.calls[0][0], 'rtsp')
        self.assertEqual(FakeCaptureWorker.calls[0][1], RTSP_URL)
        masked = app.rtsp_connection_error('tcp', '461', RTSP_URL)
        self.assertNotIn('password', self.window.event_label.text())
        self.assertIn('Камера: rtsp://camera.*:****/…', self.window.event_label.text())     # S7 V3: masked
        with self.assertLogs('app', 'WARNING') as logged:
            self.window._show_alert(masked)
        joined = ' | '.join(logged.output)
        self.assertNotIn('password', joined)
        self.assertIn('Камера: rtsp://camera.*:****/…', joined)         # S7 V3: the error names the camera masked


LEGACY_ROW_KEYS = tuple(
    key for key in PARAM_SPECS
    if key not in ('rtsp_transport', 'rtsp_open_timeout_s', 'alert_cooldown_s')
)

HIDDEN_BY_DESIGN = {
    'page:selection': 'The start form is hidden after a source is chosen.',
    'page:configuration': 'The configuration page is hidden while the start form is shown.',
    'sourceControls:camera': 'Only the selected source block is shown.',
    'sessionCameraArguments': 'S11 E6: CLI-only values outside the profile editor.',
    'sourceControls:video': 'Only the selected source block is shown.',
    'card:videoOutput': 'Video output belongs only to video-file sessions.',
    'alarmMutedLabel': 'P1.11: shown in the status bar only while the alarm sound is muted.',
    'screenshotDroppedLabel': 'P1.10: shown only once an event set was dropped (writer queue full).',
    'legacyCard:background': 'B: obsolete BACKGROUND & ALERTS card removed from the form.',
    'legacyCard:artifact': 'B: obsolete false-alarm card removed from the form.',
    'legacyCard:processing': 'B: obsolete PROCESSING card removed from the form.',
    'legacyCard:mog2': 'Only the selected algorithm card is shown.',
    'legacyCard:gsoc': 'Only the selected algorithm card is shown.',
    'legacyCard:subsense': 'Only the selected algorithm card is shown.',
    'legacyControl:backgroundFrames': 'B/C: legacy warm-up row replaced by shared warm-up.',
    'legacyControl:simpleTracker': 'F: only the selected tracker group is shown.',
    'legacyControl:ocsortTracker': 'F: only the selected tracker group is shown.',
    'paramSubsection:MOG2': 'Only the selected algorithm subsection is shown.',
    'paramSubsection:GSOC': 'Only the selected algorithm subsection is shown.',
    'paramSubsection:SuBSENSE': 'Only the selected algorithm subsection is shown.',
    'paramSubsection:Simple': 'F: only the selected tracker subsection is shown.',
    'paramSubsection:OC-SORT': 'F: only the selected tracker subsection is shown.',
    'mutedLabel': 'Placeholder labels are hidden once their state is set.',
    # S10 U2: the IP-camera window shows one tab at a time; the robot chips come with the robot (U4/U7)
    'tab:robot': 'S10 U2: only the current tab of the IP-camera window is shown.',
    'tab:detector': 'S10 U2: only the current tab of the IP-camera window is shown.',
    'tab:settings': 'S10 U2: only the current tab of the IP-camera window is shown.',
    'tab:journal': 'S10 U2: only the current tab of the IP-camera window is shown.',
    'topBattery': 'S10 U2: the battery chip appears once a robot reports its battery.',
    'topRecord': 'S10 U2: the record chip appears while a ride is recorded.',
    'hudMenu': 'S10 U4: the «HUD ▾» popup menu opens on its button.',
    'readinessPanel': 'S10 U4: the readiness side panel opens with «Готовність» / G or a readiness problem.',
    'redetectButton': 'S10 U4: «Визначити знову» appears after 10 s without the robot.',
}
for _key in LEGACY_ROW_KEYS:
    HIDDEN_BY_DESIGN['legacyRow:' + _key] = (
        'P0.P generated sidebar row is authoritative; this old duplicate row is hidden.'
    )
    HIDDEN_BY_DESIGN['legacyLabel:' + _key] = (
        'P0.P generated sidebar label is authoritative; this old duplicate label is hidden.'
    )
    HIDDEN_BY_DESIGN['legacyControl:' + _key] = (
        'P0.P generated sidebar control is authoritative; this old duplicate control is hidden.'
    )

for _name, _why in (('cameraAreaMessage', 'S13 U3: «Розкладку збережено», shown for a few seconds'),
                    ('cameraTileAlert', 'S13 U1: the alert over the picture, only while there is one'),
                    ('cameraTileHint', 'S13 U1: ROI help, only while zones are edited'),
                    ('drivingLine', 'S13 U4: the line of «Режим їзди»'),
                    ('rowArrow', 'S13 A6: only when a row is wider than the window')):
    HIDDEN_BY_DESIGN[_name] = _why


def top_level_hidden_widgets(window):
    widgets = [window] + window.findChildren(QWidget)
    for widget in widgets:
        if not widget.isHidden():
            continue
        class_name = widget.metaObject().className()
        if (
            widget is window
            or 'Private' in class_name
            or class_name.startswith('qt_')
            or widget.objectName().startswith('qt_')
        ):
            continue
        parent = widget.parentWidget()
        hidden_ancestor = False
        while parent is not None and parent is not window:
            if parent.isHidden():
                hidden_ancestor = True
                break
            parent = parent.parentWidget()
        if not hidden_ancestor:
            yield widget


class HiddenWidgetSmokeTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_no_undocumented_hidden_widgets(self):
        window = MainWindow(None, None)
        try:
            window.source_type_combo.setCurrentIndex(
                window.source_type_combo.findData('rtsp')
            )
            window._confirm_selection()
            QApplication.processEvents()
            names = sorted(
                widget.objectName() or '<unnamed:{}>'.format(
                    widget.metaObject().className()
                )
                for widget in top_level_hidden_widgets(window)
            )
            undocumented = [name for name in names if name not in HIDDEN_BY_DESIGN]
            self.assertEqual(undocumented, [], names)
        finally:
            window.close()
            QApplication.processEvents()


if __name__ == '__main__':
    unittest.main()
