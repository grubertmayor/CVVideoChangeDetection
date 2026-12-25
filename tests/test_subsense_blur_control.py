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
        self.window.selected_algorithm = algorithm
        self.window._update_algorithm_controls()

    def _shown(self, widget):
        """S13 U8: a parameter that does nothing for the algorithm is not shown at all."""
        return not widget.parentWidget().parentWidget().isHidden()

    def test_blur_control_is_hidden_only_for_subsense(self):
        control = self.window._param_controls['preprocessing_blur_size']
        label = self.window._param_labels['preprocessing_blur_size']
        self._select('subsense')
        self.assertFalse(self._shown(control))
        self.assertFalse(self._shown(label))
        self.assertIn('SuBSENSE', control.toolTip())
        for algorithm in ('gsoc', 'mog2'):
            self._select(algorithm)
            self.assertTrue(self._shown(control), algorithm)
            self.assertTrue(self._shown(label), algorithm)
            self.assertTrue(control.isEnabled(), algorithm)

    def test_running_state_keeps_blur_hidden_for_subsense_and_enabled_for_mog2(self):
        control = self.window._param_controls['preprocessing_blur_size']
        self._select('subsense')
        for running in (True, False):
            self.window._set_running_controls(running)
            self.assertFalse(self._shown(control))
        self._select('mog2')
        self.window._set_running_controls(True)
        self.assertTrue(self._shown(control))
        self.assertTrue(control.isEnabled())       # blur applies to the running MOG2 model


if __name__ == '__main__':
    unittest.main()
