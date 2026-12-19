"""S10 U2: the Журнал tab (filters, runs and the ride report come in U8) and the last-lines view of Керування."""
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QLabel, QPlainTextEdit, QVBoxLayout, QWidget


class _Bridge(QObject):
    entry = Signal(object)                    # journal entries reach the widgets on the GUI thread


class JournalTab(QWidget):
    def __init__(self, journal, parent=None):
        super().__init__(parent)
        self.journal = journal
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        hint = QLabel('Що робила програма і що робив оператор (джерело дії: Екран, Клавіатура, Пульт, Консоль). '
                      'Адреси приховано.')
        hint.setObjectName('hintLabel')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.view = QPlainTextEdit()
        self.view.setObjectName('journalView')
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(5000)
        layout.addWidget(self.view, 1)
        self._bridge = _Bridge(self)
        self._bridge.entry.connect(self._append, Qt.ConnectionType.QueuedConnection)
        for entry in journal.entries():
            self._append(entry)
        unsubscribe = journal.subscribe(self._bridge.entry.emit)
        self.destroyed.connect(lambda *_: unsubscribe())

    def _append(self, entry):
        self.view.appendPlainText(entry.line())
        self.view.moveCursor(QTextCursor.MoveOperation.End)

    def text(self):
        return self.view.toPlainText()


class LastLines(QLabel):
    """The last N journal lines (Керування's bottom panel)."""

    def __init__(self, journal, count=3, parent=None):
        super().__init__(parent)
        self.setObjectName('journalLastLines')
        self.setWordWrap(True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._count = count
        self._lines = [entry.line() for entry in journal.entries()[-count:]]
        self._bridge = _Bridge(self)
        self._bridge.entry.connect(self._append, Qt.ConnectionType.QueuedConnection)
        unsubscribe = journal.subscribe(self._bridge.entry.emit)
        self.destroyed.connect(lambda *_: unsubscribe())
        self._show()

    def _append(self, entry):
        self._lines = (self._lines + [entry.line()])[-self._count:]
        self._show()

    def _show(self):
        self.setText('\n'.join(self._lines) or 'Журнал порожній.')
