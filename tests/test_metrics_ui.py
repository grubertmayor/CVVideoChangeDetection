import time
import unittest

from tests import WatchdogTestCase

from PySide6.QtGui import QFontDatabase, QFontMetrics
from PySide6.QtWidgets import QApplication, QSizePolicy

from app import MainWindow
from motion_confirmer import minimum_confirmed_speed_bodies_per_second


class MetricIndicatorLayoutTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow(None, None)
        self.window.resize(1280, 800)
        self.window.page_stack.setCurrentWidget(self.window.configuration_page)
        self.window.show()
        QApplication.processEvents()

    def tearDown(self):
        self.window.refresh_timer.stop()
        self.window.close()
        QApplication.processEvents()

    def labels(self):
        return [
            self.window.fps_chip,
            self.window.display_fps_chip,
            self.window.processing_fps_label,
            self.window.display_latency_label,
            self.window.latency_label,
            self.window.dropped_frames_label,
            self.window.corrupted_frames_label,
            self.window.stage_timing_label,
        ]

    def all_indicator_labels(self):
        return self.window._metric_caption_labels + self.labels()

    def geometry(self):
        self.window.configuration_page.layout().activate()
        QApplication.processEvents()
        return {
            id(label): (label.pos().x(), label.width())
            for label in self.all_indicator_labels()
        }

    def ordered_pairs(self):
        self.window.configuration_page.layout().activate()
        QApplication.processEvents()
        return list(zip(self.window._metric_caption_labels, self.labels()))

    def test_value_text_changes_do_not_move_or_resize_indicators(self):
        labels = self.labels()
        smallest = [
            '0.0 к/с',
            '0.0 к/с',
            '0.0 к/с',
            '0.0 мс',
            '0.0 мс',
            '0',
            '0',
            '—',
        ]
        largest = [
            '999.9 к/с',
            '999.9 к/с',
            '999.9 к/с',
            '99999 мс',
            '99999 мс',
            '>9999',
            '9999',
            'track=999.99, blur=999.99, morph=999.99',
        ]

        for label, text in zip(labels, smallest):
            label.setText(text)
        small_geometry = self.geometry()

        for label, text in zip(labels, largest):
            label.setText(text)
        large_geometry = self.geometry()

        self.assertEqual(small_geometry, large_geometry)
        for label in labels:
            metrics = QFontMetrics(label.font())
            self.assertLessEqual(
                metrics.horizontalAdvance(label.text()),
                label.width(),
                label.text(),
            )

    def test_value_labels_are_fixed_monospaced_right_aligned_and_described(self):
        fixed_family = QFontDatabase.systemFont(
            QFontDatabase.FixedFont
        ).family()
        captions = self.window._metric_caption_labels

        for label in self.labels():
            self.assertEqual(label.font().family(), fixed_family)
            self.assertEqual(
                label.sizePolicy().horizontalPolicy(),
                QSizePolicy.Policy.Fixed,
            )
            self.assertGreater(label.minimumWidth(), 0)
            self.assertEqual(label.minimumWidth(), label.maximumWidth())
            self.assertTrue(label.alignment() & 0x0002)  # Qt.AlignRight
            self.assertTrue(label.toolTip())

        for label in captions:
            self.assertTrue(label.toolTip())

    def test_metric_columns_do_not_overlap(self):
        pairs = self.ordered_pairs()
        self.assertTrue(pairs)

        for caption, value in pairs:
            with self.subTest(caption=caption.text()):
                self.assertEqual(caption.geometry().left(), value.geometry().left())
                self.assertEqual(caption.width(), value.width())

        for (_, left), (right_caption, right) in zip(pairs, pairs[1:]):
            with self.subTest(right=right_caption.text()):
                self.assertLess(
                    left.geometry().right(), right.geometry().left()
                )

    def test_caption_texts_are_not_compressed(self):
        for caption in self.window._metric_caption_labels:
            with self.subTest(caption=caption.text()):
                text_width = QFontMetrics(caption.font()).horizontalAdvance(
                    caption.text()
                )
                self.assertGreaterEqual(caption.width(), text_width)
                self.assertLessEqual(caption.height(), 28)

    def test_live_metric_values_remain_visible(self):
        self.window._set_latency_labels(
            {'captured_at': time.perf_counter() - 0.042},
            {
                'processing_fps': 29.7,
                'alert_latency_ms': 18.0,
                'dropped_frames': 3,
                'corrupted_frames': 12,
                'stage_timings': {
                    'track': 3.0,
                    'blur': 1.0,
                    'morph': 0.5,
                },
            },
        )
        self.window._set_metric_text(self.window.fps_chip, '24.0 к/с')
        self.window._set_metric_text(self.window.display_fps_chip, '23.9 к/с')
        QApplication.processEvents()

        expected_parts = (
            '24.0 к/с',
            '23.9 к/с',
            '29.7 к/с',
            '42 мс',
            '18 мс',
            '3',
            '12',
            'track=3.00',
        )
        for label, part in zip(self.labels(), expected_parts):
            with self.subTest(label=label.objectName()):
                self.assertIn(part, label.text())
                self.assertNotIn('…', label.text())
        stage_text = self.window.stage_timing_label.text()
        self.assertIn('blur=1.00', stage_text)
        self.assertIn('morph=0.50', stage_text)

        for caption, value in self.ordered_pairs():
            with self.subTest(caption=caption.text()):
                text_width = QFontMetrics(value.font()).horizontalAdvance(
                    value.text()
                )
                self.assertLessEqual(text_width, value.width(), value.text())
                self.assertLessEqual(value.geometry().right(), self.window.width())


    def test_minimum_confirmed_speed_is_a_read_only_diagnostic(self):
        label = self.window.min_move_label
        self.assertEqual(label.objectName(), 'motionMinSpeedLabel')
        self.assertIn('лише для перегляду', label.toolTip().lower())

        info = {
            'state': 'ПЕРЕГЛЯД НАЖИВО',
            'fps': 25.0,
            'source_fps': 30.0,
            'nblobs': 0,
            'total_frames': 0,
            'frame_index': 1,
            'alert_confirmed': False,
            'artifact_suspicious': False,
            'active_ids': [],
        }
        self.window._apply_frame_info(info)
        expected = minimum_confirmed_speed_bodies_per_second(
            self.window.settings_values, fps=30.0
        )
        self.assertIn('{:.3f}'.format(expected), label.text())
        self.assertIn('тіл/с', label.text())


if __name__ == '__main__':
    unittest.main()
