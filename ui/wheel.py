"""S16 B4: the mouse wheel only scrolls the page. One filter for the whole program: over a list, a number, a slider or a
row of tabs the wheel event is passed on to the page around it, whether or not the field has the focus. An opened list
is a window of its own and scrolls itself.

    keep_wheel_for_scrolling(QApplication.instance())
"""
from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QAbstractSpinBox, QComboBox, QDial, QSlider, QTabBar, QWidget

FIELDS = (QComboBox, QAbstractSpinBox, QSlider, QDial, QTabBar)


class _WheelFilter(QObject):
    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Wheel and isinstance(watched, QWidget) and in_field(watched):
            event.ignore()                       # Qt offers an ignored wheel event to the parent next
            return True
        return False


def in_field(widget):
    while widget is not None and not isinstance(widget, FIELDS):
        if widget.isWindow():
            return False
        widget = widget.parentWidget()
    return widget is not None


def keep_wheel_for_scrolling(application):
    if application.findChild(_WheelFilter) is None:
        application.installEventFilter(_WheelFilter(application))
