import unittest

from PySide6.QtGui import QFontDatabase, QFontMetrics
from PySide6.QtWidgets import QApplication, QSizePolicy

from app import MainWindow


class MetricIndicatorLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow(None, None)
        self.window.resize(1400, 900)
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
        ]

    def all_indicator_labels(self):
        return self.window._metric_caption_labels + self.labels()

    def geometry(self):
        self.window.layout().activate()
        QApplication.processEvents()
        return {
            id(label): (label.pos().x(), label.width())
            for label in self.all_indicator_labels()
        }

    def test_value_text_changes_do_not_move_or_resize_indicators(self):
        labels = self.labels()
        smallest = [
            '0.0 FPS',
            '0.0 FPS',
            '0.0 FPS',
            '0.0 ms',
            '0.0 ms',
            '0',
        ]
        largest = [
            '999.9 FPS',
            '999.9 FPS',
            '999.9 FPS',
            '9999.9 ms',
            '9999.9 ms',
            '>9999',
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


if __name__ == '__main__':
    unittest.main()
