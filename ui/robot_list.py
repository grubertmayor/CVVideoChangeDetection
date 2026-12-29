"""S17 F: the window «Показати роботів»: who sends to this port now; one click picks a robot.

    dialog = RobotListDialog(parent, port, kind, store=ProfileStore(), current='robot1', typed=None, typed_s=0)
    dialog.picked            # signal: robot.robot_list.Row, the port is free again when it comes
    dialog.answered          # signal: the typed address answered meanwhile, by this method

The user's decision: addresses are shown in full here without the eye, on the screen only; nothing of this window goes to
the journal or a file unmasked (the caller writes there). «Скопіювати» of a row is allowed.

Live: a row comes within a second of the robot's HEARTBEAT and goes 5 s after the last one. Rows never move under the mouse:
while the pointer is over the table a robot that left leaves an empty place, a new one comes at the end.
"""
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from robot.link import REFUSALS
from robot.robot_list import RobotList
from robot.settings import METHOD_TITLES

HEADERS = ('Адреса', 'Робот', 'Стан', 'Уже в профілі')
TOP = 'Тут лише роботи, які самі пишуть на порт {}. Робота, що чекає на запит, введіть за IP.'
HOW = 'Клацніть свого робота. Щоб упізнати його, вимкніть робота: за 5 с зникне саме його рядок.'
NOBODY = 'Поки що нікого не чути.'
BY_UDP = 'Цей робот пише через UDP, а тип підключення — {}. Виберіть у профілі тип Auto або UDP listen.'
GREY = QColor(130, 130, 130)
REFRESH_MS = 200
SEVERAL_S = 600.0             # several robots behind the typed address: they may write only as long as they are asked


class RobotListDialog(QDialog):
    picked = Signal(object)
    answered = Signal(str)

    def __init__(self, parent=None, port=14550, kind='auto', bind_host='0.0.0.0', store=None, current='', typed=None,
                 typed_s=0.0, take=True):
        """typed / typed_s: robot.robot_list. take: the typed address is taken as soon as it answers."""
        super().__init__(parent)
        self.kind, self.take = kind, take
        self.setObjectName('robotList')
        self.setWindowTitle('Показати роботів')
        layout = QVBoxLayout(self)
        for text in (TOP.format(port), HOW):
            label = QLabel(text)
            label.setWordWrap(True)
            layout.addWidget(label)
        self.table = QTableWidget(0, len(HEADERS))
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        self.table.setToolTip('Клацання або Enter вибирає робота. Права кнопка: «Скопіювати» адресу.')
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.cellClicked.connect(lambda row, _column: self.pick(row))
        self.table.installEventFilter(self)
        layout.addWidget(self.table)
        self.note = QLabel()
        self.note.setObjectName('hintLabel')
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        buttons = QHBoxLayout()
        buttons.addStretch()
        close = QPushButton('Закрити')
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self._places = []                   # key per table row, in the order of appearance
        self._rows = {}                     # key -> Row of those who are heard now
        self._said = ''                     # why a clicked row cannot be picked
        self._over = False
        self._finished = False
        self.list = RobotList(port, kind, bind_host, store, current, typed, typed_s)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(REFRESH_MS)
        self.table.viewport().setMouseTracking(True)
        self.table.viewport().installEventFilter(self)
        # the longest row: an address, a robot number of three digits and the reason why it cannot be picked
        widest = self.table.fontMetrics().horizontalAdvance('255.255.255.255 ArduRover, №255 DISARM ⚠ ' + REFUSALS['several_same'])
        self.resize(max(720, widest + 90), 380)
        self.refresh()

    # -- what is heard -----------------------------------------------------------------------------------------
    def refresh(self):
        if self._finished:
            return
        self._rows = {row.key: row for row in self.list.rows}
        if not self._over:                                   # nobody points at a row: the empty places may close
            for index in reversed(range(len(self._places))):
                if self._places[index] not in self._rows:
                    del self._places[index]
                    self.table.removeRow(index)
        for key in self._rows:
            if key not in self._places:
                self._places.append(key)
                self.table.insertRow(len(self._places) - 1)
        for index, key in enumerate(self._places):
            self._fill(index, self._rows.get(key))
        self.note.setText(self._said or self.list.note or ('' if self._rows else NOBODY))
        if self.list.answered and self.take:
            self._finish()
            self.answered.emit(self.list.answered)
            self.accept()

    def _fill(self, index, row):
        texts = ('', '', '', '') if row is None else (
            row.ip, row.robot, 'ARM ⚠' if row.armed else 'DISARM',
            REFUSALS['several_same'] if row.twins else (', '.join(row.names) or '–') + (' (цей профіль)' if row.mine else ''))
        for column, text in enumerate(texts):
            item = self.table.item(index, column)
            if item is None:
                item = QTableWidgetItem()
                self.table.setItem(index, column, item)
            if item.text() != text:
                item.setText(text)
                item.setToolTip(text)
            font = item.font()
            bold = row is not None and (row.mine or column == 2 and row.armed)
            if font.bold() != bold:
                font.setBold(bold)
                item.setFont(font)
            grey = row is not None and row.twins
            if bool(item.data(Qt.ItemDataRole.UserRole)) != grey:
                item.setData(Qt.ItemDataRole.UserRole, grey)
                item.setData(Qt.ItemDataRole.ForegroundRole, GREY if grey else None)

    # -- the pick ------------------------------------------------------------------------------------------------
    def pick(self, index):
        key = self._places[index] if 0 <= index < len(self._places) else None
        row = self._rows.get(key)
        if row is None or self._finished:
            return
        if row.twins:
            self._said = REFUSALS['several_same'] + '.'
        elif row.path == 'udp' and self.kind.startswith('tcp'):
            self._said = BY_UDP.format(METHOD_TITLES[self.kind])
        else:
            self._finish()
            self.picked.emit(row)
            self.accept()
            return
        self.refresh()

    def _menu(self, point):
        index = self.table.rowAt(point.y())
        row = self._rows.get(self._places[index]) if 0 <= index < len(self._places) else None
        if row is None:
            return
        menu = QMenu(self)
        copy = QAction('Скопіювати', menu)
        copy.triggered.connect(lambda: QApplication.clipboard().setText(row.ip))
        menu.addAction(copy)
        menu.popup(self.table.viewport().mapToGlobal(point))

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self.table.viewport() and kind in (QEvent.Type.Enter, QEvent.Type.MouseMove, QEvent.Type.Leave):
            self._over = kind != QEvent.Type.Leave
        elif watched is self.table and kind == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.pick(self.table.currentRow())
            return True
        return super().eventFilter(watched, event)

    # -- the end ---------------------------------------------------------------------------------------------------
    def _finish(self):
        """The port is free from here on."""
        self._finished = True
        self._timer.stop()
        self.list.close()

    def done(self, result):
        self._finish()
        super().done(result)


class SilentDialog(QDialog):
    """A robot that worked before does not answer: why, and the button of the list (it never opens by itself then)."""
    showRobots = Signal()

    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.setObjectName('robotSilent')
        self.setWindowTitle('Робот мовчить')
        self.setModal(False)
        layout = QVBoxLayout(self)
        self.text = QLabel()
        self.text.setWordWrap(True)
        layout.addWidget(self.text)
        self.set_text(text)
        self.note = QLabel()
        self.note.setObjectName('hintLabel')
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.set_searching(True)
        buttons = QHBoxLayout()
        self.list_button = QPushButton('Показати роботів')
        self.list_button.setToolTip('Зупиняє спробу підключення і показує, хто пише на цей порт.')
        self.list_button.clicked.connect(self.showRobots)
        close = QPushButton('Закрити')
        close.clicked.connect(self.reject)
        for button in (self.list_button, close):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setAutoDefault(False)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.setMinimumWidth(460)

    def set_text(self, text):
        self.text.setText(text if text.startswith('Робот мовчить') else 'Робот мовчить.\n' + text)

    def set_searching(self, on):
        self.note.setText('Програма шукає далі. Щойно робот відповість, це вікно закриється.' if on else
                          'Пошук закінчено. Щоб спробувати ще раз, натисніть «Підключити робота».')
