import os
import tempfile
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QWidget

import app
from unittest.mock import patch
from app import MainWindow


class SourceSelectionTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.mkdtemp()                          # a remembered algorithm of another test would open
        self.enterContext(patch.dict(os.environ, {app.SETTINGS_FILE_ENV: os.path.join(folder, 'settings.ini')}))
        self.window = MainWindow(None, None)

    def tearDown(self):
        self.window.detector_apply.cancel.click()     # else closing asks about what waits in the Детектор tab (S16 B5)
        self.window.close()

    def test_selecting_source_shows_only_its_connection_controls(self):
        self.assertIs(
            self.window.page_stack.currentWidget(),
            self.window.selection_page,
        )
        self.assertEqual(self.window.algorithm_combo.currentData(), 'subsense')

        source_controls = {
            'camera': self.window.camera_controls,
            'video': self.window.video_controls,
            'rtsp': self.window.rtsp_controls,
        }
        for source_type, active_controls in source_controls.items():
            with self.subTest(source_type=source_type):
                self.window.source_type_combo.setCurrentIndex(
                    self.window.source_type_combo.findData(source_type)
                )
                self.window._confirm_selection()

                # S10 U2: IP cameras open the tabbed IP-camera page (RTSP settings in Налаштування → Відео)
                self.assertIs(
                    self.window.page_stack.currentWidget(),
                    self.window.ip_page if source_type == 'rtsp' else self.window.configuration_page,
                )
                self.assertFalse(active_controls.isHidden())
                self.assertEqual(
                    self.window.output_card.isHidden(),
                    source_type != 'video',
                )
                self.assertFalse(self.window.screenshot_card.isHidden())
                for other_type, controls in source_controls.items():
                    if other_type != source_type:
                        self.assertTrue(controls.isHidden())

                self.window._show_selection_page()

    def test_numeric_fields_explain_usage_and_include_value_bounds(self):
        fields = (
            (self.window.camera_index, 0, 32),
            (self.window.min_area, 0, 1000),
        )
        for field, minimum, maximum in fields:
            with self.subTest(field=field.objectName() or type(field).__name__):
                self.assertIn(
                    'Діапазон: {}-{}'.format(minimum, maximum), field.toolTip()
                )
                self.assertTrue(field.toolTip())

        self.assertTrue(self.window.rtsp_url.toolTip())
        self.assertTrue(self.window.output_path.toolTip())

    def test_mog2_selection_shows_only_its_parameters_and_all_tooltips(self):
        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('mog2')
        )
        self.window._confirm_selection()

        self.assertIsNone(self.window.findChild(QWidget, 'legacyCard:mog2'))
        self.assertFalse(
            self.window.params_panel.findChild(QWidget, 'paramSubsection:MOG2').isHidden()
        )
        self.assertFalse(self.window.min_area.isHidden())
        self.assertTrue(self.window.mog2_detect_shadows.toolTip())

        parameters = (
            (self.window.mog2_history, 1, 100000),
            (self.window.mog2_mixtures, 1, 10),
            (self.window.mog2_background_ratio, 0.0, 1.0),
            (self.window.mog2_var_threshold, 0.1, 1000.0),
            (self.window.mog2_var_threshold_gen, 0.1, 1000.0),
            (self.window.mog2_var_init, 0.1, 1000.0),
            (self.window.mog2_var_min, 0.1, 1000.0),
            (self.window.mog2_var_max, 0.1, 1000.0),
            (self.window.mog2_complexity_reduction, 0.0, 1.0),
            (self.window.mog2_shadow_value, 0, 255),
            (self.window.mog2_shadow_threshold, 0.0, 1.0),
            (self.window.mog2_learning_rate, -1.0, 1.0),
        )
        for field, minimum, maximum in parameters:
            with self.subTest(field=field.objectName() or type(field).__name__):
                self.assertIn(
                    'Діапазон: {}-{}'.format(minimum, maximum), field.toolTip()
                )

    def test_mog2_variance_fields_stay_in_valid_order(self):
        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('mog2')
        )
        self.window._confirm_selection()

        self.window.mog2_var_min.setValue(30.0)
        self.assertLessEqual(
            self.window.mog2_var_min.value(),
            self.window.mog2_var_init.value(),
        )
        self.assertLessEqual(
            self.window.mog2_var_init.value(),
            self.window.mog2_var_max.value(),
        )

        self.window.mog2_var_max.setValue(10.0)
        self.assertLessEqual(
            self.window.mog2_var_min.value(),
            self.window.mog2_var_init.value(),
        )
        self.assertLessEqual(
            self.window.mog2_var_init.value(),
            self.window.mog2_var_max.value(),
        )

    def test_gsoc_selection_shows_all_algorithm_and_shared_controls(self):
        self.window.algorithm_combo.setCurrentIndex(
            self.window.algorithm_combo.findData('gsoc')
        )
        self.window._confirm_selection()

        self.assertIsNone(self.window.findChild(QWidget, 'legacyCard:mog2'))
        self.assertIsNone(self.window.findChild(QWidget, 'legacyCard:gsoc'))
        self.assertTrue(
            self.window.params_panel.findChild(QWidget, 'paramSubsection:MOG2').isHidden()
        )
        self.assertFalse(
            self.window.params_panel.findChild(QWidget, 'paramSubsection:GSOC').isHidden()
        )
        self.assertFalse(self.window.min_area.isHidden())
        self.assertIn('Лукас–Канаде', self.window.gsoc_motion_compensation.toolTip())
        self.assertEqual(self.window.gsoc_noise_removal_background.value(), 0.0004)

        parameters = (
            (self.window.gsoc_samples, 1, 1000),
            (self.window.gsoc_replace_rate, 0.0, 1.0),
            (self.window.gsoc_propagation_rate, 0.0, 1.0),
            (self.window.gsoc_hits_threshold, 1, 10000),
            (self.window.gsoc_alpha, 0.0, 1.0),
            (self.window.gsoc_beta, 0.0, 1.0),
            (self.window.gsoc_blinking_suppression_decay, 0.0, 1.0),
            (self.window.gsoc_blinking_suppression_multiplier, 0.0, 1.0),
            (self.window.gsoc_noise_removal_background, 0.0, 1.0),
            (self.window.gsoc_noise_removal_foreground, 0.0, 1.0),
            (self.window.gsoc_learning_rate, -1.0, 1.0),
        )
        for field, minimum, maximum in parameters:
            with self.subTest(field=field.objectName() or type(field).__name__):
                self.assertIn(
                    'Діапазон: {}-{}'.format(minimum, maximum), field.toolTip()
                )


if __name__ == '__main__':
    unittest.main()
