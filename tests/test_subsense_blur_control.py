"""preprocessing_blur_size has no effect for SuBSENSE: search space and UI say so."""

import os
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

from app import MainWindow
import params
from tools.opt.spaces import build_space, load_space


class SubsenseBlurSpaceTests(WatchdogTestCase):
    def test_blur_is_not_searched_for_subsense_but_is_for_gsoc_and_mog2(self):
        self.assertNotIn('preprocessing_blur_size', build_space('subsense')['outer'])
        self.assertNotIn('preprocessing_blur_size', load_space('subsense')['outer'])
        for algorithm in ('gsoc', 'mog2'):
            self.assertIn('preprocessing_blur_size', load_space(algorithm)['outer'])

    def test_tooltip_says_blur_does_not_apply_to_subsense(self):
        self.assertIn('SuBSENSE', params.PARAM_SPECS['preprocessing_blur_size'].tooltip)


class SubsenseMorphologyTooltipTests(WatchdogTestCase):
    def test_morphology_tooltips_mention_the_internal_subsense_median_filter(self):
        for key in ('morph_open_size', 'morph_close_size'):
            tooltip = params.PARAM_SPECS[key].tooltip
            self.assertIn('SuBSENSE', tooltip, key)
            self.assertIn('медіанний фільтр 9×9', tooltip, key)


class SubsenseBlurControlTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow(None, None)
        self.window.page_stack.setCurrentWidget(self.window.configuration_page)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()

    def _select(self, algorithm):
        combo = self.window.algorithm_combo                 # as the user does it
        combo.setCurrentIndex(combo.findData(algorithm))
        self.assertEqual(self.window.selected_algorithm, algorithm)

    def _shown(self, widget):
        """S13 U8: a parameter that does nothing for the algorithm is not shown: its whole row is hidden."""
        return not widget.parentWidget().isHidden()

    def test_the_default_subsense_window_opens_without_blur(self):
        # opened without the start page (-w 0, -i FILE): nobody has touched the algorithm list yet
        self.assertEqual(self.window.selected_algorithm, 'subsense')
        self.assertFalse(self._shown(self.window._param_controls['preprocessing_blur_size']))

    def test_blur_control_is_hidden_only_for_subsense(self):
        control = self.window._param_controls['preprocessing_blur_size']
        label = self.window._param_labels['preprocessing_blur_size']
        for algorithm in ('gsoc', 'mog2'):
            self._select(algorithm)
            self.assertTrue(self._shown(control), algorithm)
            self.assertTrue(self._shown(label), algorithm)
            self.assertTrue(control.isEnabled(), algorithm)
            self._select('subsense')
            self.assertFalse(self._shown(control), algorithm)
            self.assertFalse(self._shown(label), algorithm)
        self.assertIn('SuBSENSE', control.toolTip())

    def test_running_state_keeps_blur_hidden_for_subsense_and_enabled_for_mog2(self):
        control = self.window._param_controls['preprocessing_blur_size']
        for running in (True, False):
            self.window._set_running_controls(running)
            self.assertFalse(self._shown(control))
        for algorithm in ('mog2', 'gsoc'):
            self._select(algorithm)
            self.window._set_running_controls(True)
            self.assertTrue(self._shown(control), algorithm)
            self.assertTrue(control.isEnabled(), algorithm)       # blur applies to the running model

    def test_every_field_of_the_running_algorithm_can_be_changed_and_no_other(self):
        window = self.window
        groups = {'mog2': window._mog2_numeric_fields(), 'gsoc': window._gsoc_fields(),
                  'subsense': window._subsense_fields()}
        for algorithm, own in groups.items():
            self._select(algorithm)
            window._set_running_controls(True)
            for group in groups.values():
                for key, field in group.items():
                    self.assertEqual(field.isEnabled(), any(field is mine for mine in own.values()), (algorithm, key))
        window._set_running_controls(False)
        self.assertTrue(all(field.isEnabled() for group in groups.values() for field in group.values()))


if __name__ == '__main__':
    unittest.main()
