"""P2.3: app.py --rtsp URL [--transport tcp|udp] opens the RTSP source like the start form."""

import os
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
