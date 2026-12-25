import os
import tempfile
import unittest

from tests import WatchdogTestCase
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

import app
from app import MainWindow, parse_arguments
from params import LEGACY_ONLY_KEYS


REMOVED_KEYS = (
    'processing_max_dimension',
    'background_frames',
    'signal_frames',
    'background_adaptation',
    'subsense_morph_open_size',
    'subsense_morph_close_size',
    'threshold',
    'artifact_sensitivity',
    'artifact_stable_frames',
)

REMOVED_LABELS = (
    'Кадрів для навчання фону',
    'Кадрів сигналів',
    'Адаптація фону (legacy)',
    'SuBSENSE: відкриття',
    'SuBSENSE: закриття',
    'Поріг виявлення',
    'Чутливість до артефактів',
    'Стабільних кадрів артефакту',
    'Add detected regions to background',
)

REMOVED_CARDS = (
    'BACKGROUND & ALERTS',
    'PROCESSING',
    'SuBSENSE PARAMETERS',
)

EMPTY_SECTIONS = (
    'Масштабування',
    'Придушення хибних тривог',
)


class FormRemovalTests(WatchdogTestCase):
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

    def test_removed_controls_and_labels_are_not_in_parameter_panel(self):
        controls = self.window._parameter_controls()
        labels = self.window._parameter_labels()
        for key in REMOVED_KEYS:
            self.assertNotIn(key, controls, key)
            self.assertNotIn(key, labels, key)
            self.assertIsNone(
                self.window.findChild(QLabel, 'paramLabel:' + key), key
            )

    def test_obsolete_cards_and_merge_button_are_removed(self):
        headings = [
            label.text()
            for label in self.window.findChildren(QLabel)
            if label.objectName() == 'cardHeading'
        ]
        for title in REMOVED_CARDS:
            self.assertNotIn(title, headings, title)
        self.assertFalse(hasattr(self.window, 'merge_button'))
        buttons = [
            button.text() for button in self.window.findChildren(QPushButton)
        ]
        self.assertNotIn('Add detected regions to background', buttons)

    def test_empty_sections_and_legacy_subsection_have_no_heading(self):
        headings = [
            label.text()
            for label in self.window.findChildren(QLabel)
            if label.objectName() in ('paramSectionHeading', 'paramSubheading')
        ]
        for heading in EMPTY_SECTIONS + ('Legacy',):
            self.assertNotIn(heading, headings, heading)
        resets = [
            button.property('section')
            for button in self.window.findChildren(QPushButton)
            if button.objectName() == 'paramSectionReset'
        ]
        for section in EMPTY_SECTIONS:
            self.assertNotIn(section, resets, section)

    def test_legacy_labels_are_absent_from_the_widget_tree(self):
        labels = [label.text() for label in self.window.findChildren(QLabel)]
        for text in REMOVED_LABELS:
            self.assertNotIn(text, labels, text)
        selection_labels = [
            label.text()
            for label in self.window.selection_page.findChildren(QLabel)
        ]
        # S13 U7: the start window chooses only the source, the size is in the detector's settings
        self.assertNotIn('Розмір обробки', selection_labels)
        self.assertIn('Розмір обробки', labels)

    def test_old_saved_keys_still_load_without_creating_controls(self):
        # the SuBSENSE morphology copies are migrated into the shared keys: test_params covers them
        saved_values = {key: 17 for key in REMOVED_KEYS if not key.startswith('subsense_morph_')}
        saved_values['processing_max_dimension'] = 640
        store = app.open_settings_store()
        for key, value in saved_values.items():
            store.setValue(key, value)
        try:
            window = MainWindow(None, None)
            try:
                for key, value in saved_values.items():
                    self.assertNotIn(key, window._parameter_controls(), key)
                    if key in LEGACY_ONLY_KEYS:
                        # read only by the removed CVVideoChange (P2.1): ignored on load
                        self.assertNotIn(key, window.settings_values, key)
                        continue
                    self.assertIn(key, window.settings_values, key)
                    self.assertEqual(window.settings_values[key], value, key)
            finally:
                window.close()
                QApplication.processEvents()
        finally:
            for key in REMOVED_KEYS:
                store.remove(key)

    def test_cli_bg_init_flag_is_removed(self):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                parse_arguments(['--bg-init', '3'])


if __name__ == '__main__':
    unittest.main()
