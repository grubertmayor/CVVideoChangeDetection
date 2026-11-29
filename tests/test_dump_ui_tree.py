import os
import re
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

from app import MainWindow
from tools import dump_ui_tree


LINE = re.compile(r'^.+ -> .+ -> .+ \([^)]+\)(?: \[NEW\])?$')


class DumpUiTreeTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow(None, None)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()

    def _render(self, algorithm, tracker):
        return dump_ui_tree.render_sidebar(self.window, algorithm, tracker)

    def test_header_and_line_format(self):
        lines = self._render('mog2', 'simple')
        self.assertEqual(
            lines[0], '=== algorithm=mog2 tracker=simple ==='
        )
        body = [line for line in lines[1:] if line]
        self.assertTrue(body)
        for line in body:
            with self.subTest(line=line):
                self.assertRegex(line, LINE)

    def test_removed_controls_are_absent(self):
        lines = '\n'.join(self._render('mog2', 'simple'))
        for key in (
            'processing_max_dimension',
            'background_frames',
            'background_adaptation',
            'subsense_morph_open_size',
            'subsense_morph_close_size',
            'threshold',
            'artifact_sensitivity',
            'artifact_stable_frames',
        ):
            with self.subTest(key=key):
                self.assertNotIn('({})'.format(key), lines)

    def test_shared_warmup_control_is_listed_once(self):
        lines = [
            line for line in self._render('mog2', 'simple')
            if '(warmup_frames)' in line
        ]
        self.assertEqual(len(lines), 1)
        self.assertIn('Спільний warm-up', lines[0])

    def test_tracker_visibility_is_reflected(self):
        simple = '\n'.join(self._render('mog2', 'simple'))
        ocsort = '\n'.join(self._render('mog2', 'ocsort'))
        self.assertIn('(tracker_center_gate)', simple)
        self.assertNotIn('(ocsort_det_thresh)', simple)
        self.assertNotIn('(tracker_center_gate)', ocsort)
        self.assertIn('(ocsort_det_thresh)', ocsort)

    def test_new_badges_are_marked(self):
        lines = '\n'.join(self._render('mog2', 'simple'))
        self.assertIn('(alert_dedup_iou) [NEW]', lines)
        self.assertIn('(warmup_frames) [NEW]', lines)


if __name__ == '__main__':
    unittest.main()
