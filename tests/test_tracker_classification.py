import os
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QWidget

from app import MainWindow
import params


COMMON_KEYS = frozenset({
    'tracker_type',
    'tracker_max_age',
    'tracker_box_memory_s',
    'large_object_min_pct',
    'edge_entry_enabled',
    'second_look_enabled',
    'second_look_still',
    'second_look_restless',
    'tracker_edge_proof_enabled',
    'tracker_sigma_floor_px',
    'tracker_max_step_bodies',
    'tracker_turn_share',
    'tracker_growth_sides',
    'tracker_growth_w100',
    'tracker_growth_t_w100',
    'tracker_growth_w200',
    'tracker_growth_t_w200',
    'tracker_shift_w040',
    'tracker_shift_w065',
    'tracker_shift_w100',
    'tracker_shift_w200',
    'tracker_t_w040',
    'tracker_t_w065',
    'tracker_t_w100',
    'tracker_t_w200',
    'tracker_straight_w040',
    'tracker_straight_w065',
    'tracker_straight_w100',
    'tracker_straight_w200',
})
SIMPLE_KEYS = frozenset({
    'tracker_iou_threshold',
    'tracker_ioumin_threshold',
    'tracker_confirm_n',
    'tracker_confirm_m',
    'tracker_center_gate',
})
OCSORT_KEYS = frozenset({
    'ocsort_min_hits',
    'ocsort_iou_threshold',
    'ocsort_center_gate_bodies',
    'ocsort_ioumin_threshold',
    'ocsort_delta_t',
    'ocsort_asso_func',
    'ocsort_inertia',
})
ALL_KEYS = COMMON_KEYS | SIMPLE_KEYS | OCSORT_KEYS


class TrackerClassificationTests(WatchdogTestCase):
    def test_classification_covers_every_tracker_key(self):
        rows = params.tracker_classification()
        classified = {key: (tracker_class, reason) for key, tracker_class, reason in rows}

        self.assertEqual(set(classified), ALL_KEYS)
        for key in sorted(ALL_KEYS):
            with self.subTest(key=key):
                self.assertTrue(classified[key][1])
        for key in sorted(COMMON_KEYS):
            self.assertEqual(classified[key][0], params.TRACKER_COMMON)
        for key in sorted(SIMPLE_KEYS):
            self.assertEqual(classified[key][0], params.TRACKER_SIMPLE)
        for key in sorted(OCSORT_KEYS):
            self.assertEqual(classified[key][0], params.TRACKER_OCSORT)

    def test_rows_are_key_class_reason(self):
        for row in params.tracker_classification():
            with self.subTest(row=row):
                self.assertEqual(len(row), 3)
                self.assertIsInstance(row[0], str)
                self.assertIn(
                    row[1],
                    (params.TRACKER_COMMON, params.TRACKER_SIMPLE, params.TRACKER_OCSORT),
                )
                self.assertIsInstance(row[2], str)

    def test_visible_keys_are_common_plus_selected_tracker(self):
        self.assertEqual(
            params.visible_tracker_keys('simple'), COMMON_KEYS | SIMPLE_KEYS
        )
        self.assertEqual(
            params.visible_tracker_keys('ocsort'), COMMON_KEYS | OCSORT_KEYS
        )


class TrackerVisibilityTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow(None, None)
        self.window.page_stack.setCurrentWidget(self.window.configuration_page)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()

    def _visible_tracker_rows(self):
        visible = set()
        for key in ALL_KEYS:
            rows = self.window.findChildren(
                QWidget, 'paramRow:{}'.format(key)
            )
            self.assertEqual(len(rows), 1, key)
            row = rows[0]
            parent = row.parentWidget()
            hidden_ancestor = False
            while parent is not None and parent is not self.window:
                if parent.isHidden():
                    hidden_ancestor = True
                    break
                parent = parent.parentWidget()
            if not row.isHidden() and not hidden_ancestor:
                visible.add(key)
        return visible

    def test_simple_tracker_shows_common_and_simple_keys_only(self):
        self.window.settings_values['tracker_type'] = 'simple'
        self.window._update_algorithm_controls()

        self.assertEqual(self._visible_tracker_rows(), COMMON_KEYS | SIMPLE_KEYS)

    def test_ocsort_tracker_shows_common_and_ocsort_keys_only(self):
        self.window.settings_values['tracker_type'] = 'ocsort'
        self.window._update_algorithm_controls()

        self.assertEqual(self._visible_tracker_rows(), COMMON_KEYS | OCSORT_KEYS)


if __name__ == '__main__':
    unittest.main()
