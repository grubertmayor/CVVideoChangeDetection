"""P2.3: app.py --rtsp URL [--transport tcp|udp] opens the RTSP source like the start form."""

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

import app
from tests import WatchdogTestCase

URL = 'rtsp://user:pw@camera.example:554/live'


class CliRtspTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_arguments_parse(self):
        args = app.parse_arguments(['--rtsp', URL, '--transport', 'udp'])
        self.assertEqual((args.rtsp, args.transport), (URL, 'udp'))
        self.assertIsNone(app.parse_arguments(['--rtsp', URL]).transport)
        with self.assertRaises(SystemExit):
            app.parse_arguments(['--rtsp', URL, '--transport', 'http'])

    def test_rtsp_with_another_source_is_rejected(self):
        for extra in (['-i', 'clip.avi'], ['-w', '0']):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                app.main(['--rtsp', URL] + extra)

    def test_the_window_starts_the_rtsp_source_with_the_given_transport(self):
        calls = []
        with patch.object(app.MainWindow, '_start_worker', lambda self, *a: calls.append(a)), \
                patch.object(app.MainWindow, '_ensure_stopped', return_value=True):
            window = app.MainWindow(app.parse_arguments(['--rtsp', URL, '--transport', 'udp']), None)
            try:
                deadline = 50
                while not calls and deadline:
                    QApplication.processEvents()
                    deadline -= 1
                self.assertEqual(window.selected_source_type, 'rtsp')
                self.assertEqual(window.rtsp_url.text(), URL)
                self.assertEqual(window.rtsp_transport.currentData(), 'udp')
            finally:
                window.close()
                QApplication.processEvents()
        self.assertEqual(calls, [('rtsp', URL, '', None, 'udp')])

    def test_with_gstreamer_still_probing_the_start_waits_for_the_probe(self):
        calls = []
        with patch.object(app.MainWindow, '_start_worker', lambda self, *a: calls.append(a)),                 patch.object(app.MainWindow, '_ensure_stopped', return_value=True),                 patch.object(app.QMessageBox, 'warning') as warning:
            window = app.MainWindow(None, None)
            try:
                window._gstreamer_status = None
                blocked = window.capture_backend.blockSignals(True)
                window.capture_backend.setCurrentIndex(window.capture_backend.findData('gstreamer'))
                window.capture_backend.blockSignals(blocked)
                window._start_rtsp_from_arguments(URL, 'tcp')
                self.assertEqual(calls, [])
                warning.assert_not_called()
                window.gstreamerProbed.emit(app.gst_support.GstStatus(True, 'ok'))
                QApplication.processEvents()
                self.assertEqual(calls, [('rtsp', URL, '', None, 'tcp')])
                window.gstreamerProbed.emit(app.gst_support.GstStatus(True, 'ok'))
                QApplication.processEvents()
                self.assertEqual(len(calls), 1)                  # one start only
            finally:
                window.close()
                QApplication.processEvents()

    def rtsp_session_window(self, transport):
        patches = (patch.object(app.MainWindow, '_start_worker', lambda self, *a: None),
                   patch.object(app.MainWindow, '_ensure_stopped', return_value=True))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        window = app.MainWindow(app.parse_arguments(['--rtsp', URL, '--transport', transport]), None)
        self.addCleanup(lambda: (window.close(), QApplication.processEvents()))
        window.settings_store.setValue('rtsp_transport', 'tcp')
        window.settings_values['rtsp_transport'] = 'tcp'
        window._start_rtsp_from_arguments(URL, transport)
        self.assertEqual(window.rtsp_transport.currentData(), transport)
        return window

    def test_reset_keeps_the_command_line_transport(self):
        window = self.rtsp_session_window('udp')
        window.settings_values['min_area_px'] = 90
        window._reset_parameters()
        window.detector_apply.apply.click()                          # S16 B5
        self.assertEqual(window.settings_values['min_area_px'], app.DEFAULT_SETTINGS['min_area_px'])
        self.assertEqual(window.rtsp_transport.currentData(), 'udp')
        # the command-line transport is never saved
        self.assertEqual(window.settings_store.value('rtsp_transport'), app.DEFAULT_SETTINGS['rtsp_transport'])

    def test_load_keeps_the_command_line_transport(self):
        window = self.rtsp_session_window('udp')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'params.json'
            path.write_text(json.dumps({'rtsp_transport': 'tcp', 'min_area_px': 90}), encoding='utf-8')
            with patch.object(app.QFileDialog, 'getOpenFileName', return_value=(str(path), '')):
                window._load_parameters()
                self.assertNotEqual(window.settings_values['min_area_px'], 90)
                window.detector_apply.apply.click()
        self.assertEqual(window.settings_values['min_area_px'], 90)
        self.assertEqual(window.rtsp_transport.currentData(), 'udp')
        self.assertEqual(window.settings_store.value('rtsp_transport'), 'tcp')      # the file's value

    def test_a_transport_picked_in_the_form_ends_the_command_line_choice(self):
        window = self.rtsp_session_window('udp')
        window.rtsp_transport.setCurrentIndex(window.rtsp_transport.findData('tcp'))   # the user's choice
        window._reset_parameters()
        self.assertEqual(window.rtsp_transport.currentData(), app.DEFAULT_SETTINGS['rtsp_transport'])
