"""Tests never touch the user's real settings store (the registry on Windows)."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import app
import tests
from tests import WatchdogTestCase


class SettingsIsolationTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_the_app_store_is_a_temporary_ini_file_during_tests(self):
        store = app.open_settings_store()
        self.assertEqual(store.format(), QSettings.Format.IniFormat)
        self.assertTrue(Path(store.fileName()).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))

    def test_a_window_saving_settings_leaves_the_real_store_unchanged(self):
        before = tests.real_store_fingerprint()
        window = app.MainWindow(None, None)
        try:
            self.assertEqual(window.settings_store.format(), QSettings.Format.IniFormat)
            window.settings_store.setValue('min_area_px', 123)
            window.settings_store.sync()
        finally:
            window.close()
            QApplication.processEvents()
        self.assertEqual(tests.real_store_fingerprint(), before)

    def test_a_test_writing_to_the_real_store_fails(self):
        # the guard every WatchdogTestCase runs, against a stand-in for the real store
        with tempfile.TemporaryDirectory() as folder:
            stand_in = QSettings(str(Path(folder) / 'real.ini'), QSettings.Format.IniFormat)

            class Writer(WatchdogTestCase):
                def test_writes(self):
                    stand_in.setValue('leaked', 1)
                    stand_in.sync()

            original = tests.open_real_store
            tests.open_real_store = lambda: stand_in
            try:
                result = unittest.TestResult()
                Writer('test_writes').run(result)
            finally:
                tests.open_real_store = original
        self.assertEqual(len(result.failures), 1)
        self.assertIn('real settings store', result.failures[0][1])


if __name__ == '__main__':
    unittest.main()
