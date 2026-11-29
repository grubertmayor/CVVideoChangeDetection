import os
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QCheckBox

from app import DEFAULT_SETTINGS, MainWindow
import params


ODD_OR_OFF_KEYS = (
    'preprocessing_blur_size',
    'morph_open_size',
    'morph_close_size',
    'subsense_morph_open_size',
    'subsense_morph_close_size',
)


class TooltipPolicyTests(WatchdogTestCase):
    def test_tooltips_do_not_repeat_bounds_in_legacy_lines(self):
        for key, spec in params.PARAM_SPECS.items():
            with self.subTest(key=key):
                tooltip = spec.tooltip
                self.assertNotIn('Minimum:', tooltip)
                self.assertNotIn('Maximum:', tooltip)
                self.assertIn('Діапазон:', tooltip)


class BooleanPolicyTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_wind_stabilization_is_a_checkbox_with_boolean_storage(self):
        window = MainWindow(None, None)
        try:
            spec = params.PARAM_SPECS['wind_stabilization']
            self.assertEqual(spec.type, 'bool')
            self.assertIs(spec.default, False)
            control = window._parameter_controls()['wind_stabilization']
            self.assertIsInstance(control, QCheckBox)
        finally:
            window.close()
            QApplication.processEvents()

        self.assertIs(params.sanitize_settings({'wind_stabilization': 'false'})[
            'wind_stabilization'
        ], False)
        self.assertIs(params.sanitize_settings({'wind_stabilization': 0})[
            'wind_stabilization'
        ], False)
        self.assertIs(params.sanitize_settings({'wind_stabilization': 1})[
            'wind_stabilization'
        ], True)
        self.assertIs(DEFAULT_SETTINGS['wind_stabilization'], False)


class OddKernelPolicyTests(WatchdogTestCase):
    def test_even_and_overflowing_sizes_become_odd_or_off(self):
        cases = (
            ('preprocessing_blur_size', 4, 5),
            ('preprocessing_blur_size', 30, 31),
            ('morph_open_size', 4, 5),
            ('morph_open_size', 30, 29),
            ('morph_close_size', 2, 3),
            ('morph_close_size', 50, 49),
            ('subsense_morph_open_size', 8, 9),
            ('subsense_morph_close_size', 50, 49),
        )
        for key, raw, expected in cases:
            with self.subTest(key=key, raw=raw):
                result = params.sanitize_settings({key: raw})[key]
                self.assertEqual(result, expected)
                self.assertTrue(result == 0 or result % 2 == 1)

        for key in ODD_OR_OFF_KEYS:
            with self.subTest(key=key, raw=0):
                self.assertEqual(params.sanitize_settings({key: 0})[key], 0)

    def test_kernel_specs_document_odd_and_off_policy(self):
        for key in ODD_OR_OFF_KEYS:
            with self.subTest(key=key):
                what = params.PARAM_SPECS[key].what.lower()
                self.assertIn('непар', what)
                self.assertIn('0', what)


if __name__ == '__main__':
    unittest.main()
