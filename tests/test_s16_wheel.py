"""S16 B4: the mouse wheel only scrolls the page: it never changes a list, a number, a slider or a tab."""
import os
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSlider,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

import app  # noqa: E402
from ui.robot_pages import ConnectionDialog  # noqa: E402
from ui.video_check import CheckDialog  # noqa: E402

FIELDS = (QComboBox, QAbstractSpinBox, QSlider, QTabBar)


def turn(widget, steps=-1):
    middle = QPoint(max(0, widget.width() // 2), max(0, widget.height() // 2))
    event = QWheelEvent(QPointF(middle), QPointF(widget.mapToGlobal(middle)), QPoint(0, 0), QPoint(0, 120 * steps),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)


def turn_really(widget, steps=-1):
    """As the mouse does it, through the window system: only then Qt offers an ignored event to the page around."""
    window = widget.window()
    middle = widget.mapTo(window, QPoint(widget.width() // 2, widget.height() // 2))
    QTest.wheelEvent(window.windowHandle(), QPointF(middle), QPoint(0, 120 * steps))
    QApplication.processEvents()


def value(field):
    if isinstance(field, (QComboBox, QTabBar)):
        return field.currentIndex()
    return field.value() if hasattr(field, 'value') else field.text()


class WheelTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def window(self, source):
        window = app.MainWindow(None, None)
        self.addCleanup(window.close)
        combo = window.source_type_combo
        combo.setCurrentIndex(combo.findData(source))
        window._confirm_selection()
        window.show()
        QApplication.processEvents()
        return window

    def check_all(self, root, at_least):
        fields = [field for kind in FIELDS for field in root.findChildren(kind)]
        movable = 0
        for field in fields:
            before = value(field)
            for steps in (-1, 1):                                # one of them would have moved it
                for target in (field, *field.findChildren(QLineEdit)):
                    turn(target, steps)
                    self.assertEqual(value(field), before, (type(field).__name__, field.objectName(), field.toolTip()[:60]))
            movable += field.count() > 1 if isinstance(field, (QComboBox, QTabBar)) else 1
        self.assertGreaterEqual(movable, at_least)
        return fields

    def test_every_field_of_every_page(self):
        window = self.window('rtsp')
        fields = self.check_all(window, 80)
        for kind in (QComboBox, QAbstractSpinBox, QTabBar):
            self.assertTrue(any(isinstance(field, kind) for field in fields), kind)
        self.check_all(self.window('video'), 80)

    def test_every_dialog(self):
        for dialog in (ConnectionDialog(), CheckDialog('video_link_check', [])):
            self.addCleanup(dialog.deleteLater)
            dialog.show()
            self.check_all(dialog, 3 if isinstance(dialog, ConnectionDialog) else 0)
            dialog.close()

    def page(self):
        self.window('rtsp')                                      # the program is running
        dialog = QDialog()
        self.addCleanup(dialog.deleteLater)
        area, body = QScrollArea(), QWidget()
        rows = QVBoxLayout(body)
        combo, slider = QComboBox(), QSlider(Qt.Orientation.Horizontal)
        combo.addItems([str(i) for i in range(60)])
        combo.setCurrentIndex(5)
        combo.setMaxVisibleItems(5)
        slider.setValue(50)
        for widget in (combo, slider):
            rows.addWidget(widget)
        for i in range(60):
            rows.addWidget(QLabel(str(i)))
        area.setWidget(body)
        QVBoxLayout(dialog).addWidget(area)
        dialog.resize(300, 200)
        dialog.show()
        QApplication.processEvents()
        return area.verticalScrollBar(), combo, slider

    def test_the_page_scrolls_with_the_pointer_and_the_focus_on_a_field(self):
        bar, combo, slider = self.page()
        for field in (combo, slider):
            for focus in (False, True):
                with self.subTest(field=type(field).__name__, focus=focus):
                    if focus:
                        field.setFocus()
                    bar.setValue(0)
                    before = value(field)
                    turn_really(field)
                    self.assertGreater(bar.value(), 0)
                    self.assertEqual(value(field), before)

    def test_an_open_list_scrolls_itself(self):
        bar, combo, _slider = self.page()
        combo.showPopup()
        QApplication.processEvents()
        view = combo.view()
        view.scrollToTop()
        turn_really(view.viewport())
        self.assertGreater(view.verticalScrollBar().value(), 0)
        self.assertEqual((bar.value(), combo.currentIndex()), (0, 5))
        combo.hidePopup()


if __name__ == '__main__':
    unittest.main()
