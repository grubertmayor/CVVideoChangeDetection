"""S10 U2 / U8: the Журнал tab and the last-lines view of Керування.

Журнал → «Події»: one journal (robot, video, detector, operator) with a level filter, a source filter, search,
«лише мої дії» and repeats grouped (a flapping link or a camera that keeps reconnecting is one line «×N»).
Журнал → «Поїздки»: the runs in logs\\robot — journal (.jsonl), ride CSV and video (.mkv) of one run side by side
(grouped by robot and time), with «Відкрити», «CSV в Excel», «Експорт…» and «Звіт поїздки» (tools.ride_report in
its own process, the same code as the console).
"""
import contextlib
import datetime
import os
import re
import shutil

from PySide6.QtCore import QObject, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPainter, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from robot.journal import ERROR, INFO, OPERATOR, WARNING

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS_DIR = os.environ.get('FRAMEGUARD_RUNS_DIR') or os.path.join(ROOT, 'logs', 'robot')   # see robot.run_files
LEVELS = (('усі', None), ('попередження і помилки', (WARNING, ERROR)), ('лише помилки', (ERROR,)))
ALL_SOURCES = 'усі джерела'
# a measurement or a counter: a number standing alone (not part of a name such as «cam1», «robot2», «B3»), with an
# optional sign and fraction; a following unit stays as text («120 мс» and «95 мс» repeat, «cam1» / «cam2» do not)
_NUMBER = re.compile(r'(?<![\w])[-+]?\d+([.,]\d+)?(?![^\W\d_])')
_RUN_NAME = re.compile(r'^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})_(.+)$')
RUN_KINDS = {'.jsonl': 'journal', '.csv': 'csv', '.mkv': 'video'}


class _Bridge(QObject):
    entry = Signal(object)                    # journal entries reach the widgets on the GUI thread


def repeat_key(entry):
    """Entries that differ only in standalone numbers (counters, ms, attempts) repeat each other; digits inside a
    name (a camera «cam1», a robot «robot2», a button «B3») tell entries apart."""
    return entry.level, entry.source, _NUMBER.sub('#', entry.text)


def visible_lines(entries, level=None, source=None, search='', mine=False, group=True):
    """The lines the filters let through; with ``group`` a run of repeats is one line «… (×N)»."""
    return [shown_line(line, count) for _key, line, count in visible_groups(entries, level, source, search, mine,
                                                                             group)]


def shown_line(line, count):
    return line if count == 1 else '{}  (×{})'.format(line, count)


def visible_groups(entries, level=None, source=None, search='', mine=False, group=True):
    """[[repeat key, newest line, count]] of the entries the filters let through."""
    search = search.strip().lower()
    out = []                                   # [key, line, count]
    for entry in entries:
        if level and entry.level not in level:
            continue
        if mine and entry.source != OPERATOR:
            continue
        if source and entry.source != source:
            continue
        line = entry.line()
        if search and search not in line.lower():
            continue
        key = repeat_key(entry)
        if group and out and out[-1][0] == key:
            out[-1][1], out[-1][2] = line, out[-1][2] + 1        # the newest of the repeats, counted
            continue
        out.append([key, line, 1])
    return out


class EventsView(QWidget):
    """Журнал → «Події»."""

    def __init__(self, journal, parent=None):
        super().__init__(parent)
        self.journal = journal
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        hint = QLabel('Що робила програма і що робив оператор (джерело дії: Екран, Клавіатура, Пульт, Консоль). '
                      'Адреси приховано.')
        hint.setObjectName('hintLabel')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        row = QHBoxLayout()
        self.level = QComboBox()
        self.level.setObjectName('journalLevel')
        for text, levels in LEVELS:
            self.level.addItem(text, levels)
        self.level.setToolTip('Які рівні показувати: усі, лише попередження й помилки або лише помилки.')
        self.source = QComboBox()
        self.source.setObjectName('journalSource')
        self.source.addItem(ALL_SOURCES, None)
        self.source.setToolTip('Лише записи одного джерела (робот, відео, камера, дії, оператор …).')
        self.search = QLineEdit()
        self.search.setObjectName('journalSearch')
        self.search.setPlaceholderText('Пошук у журналі')
        self.search.setToolTip('Показати лише рядки з цим текстом (без різниці великих і малих літер).')
        self.mine = QCheckBox('лише мої дії')
        self.mine.setObjectName('journalMine')
        self.mine.setToolTip('Лише дії оператора: кнопки, клавіші, пульт, консоль.')
        self.group = QCheckBox('групувати повтори')
        self.group.setObjectName('journalGroup')
        self.group.setChecked(True)
        self.group.setToolTip('Повтори, що різняться лише числами (нестабільний зв’язок, перепідключення камери), '
                              'показати одним рядком «(×N)».')
        for widget, stretch in ((QLabel('Рівень:'), 0), (self.level, 0), (QLabel('Джерело:'), 0), (self.source, 0),
                                (self.search, 1), (self.mine, 0), (self.group, 0)):
            row.addWidget(widget, stretch)
        layout.addLayout(row)
        self.view = QPlainTextEdit()
        self.view.setObjectName('journalView')
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(5000)
        layout.addWidget(self.view, 1)
        self._sources = set()
        for control in (self.level, self.source):
            control.currentIndexChanged.connect(self.refresh)
        self.search.textChanged.connect(self.refresh)
        self.mine.toggled.connect(self.refresh)
        self.group.toggled.connect(self.refresh)
        self._bridge = _Bridge(self)
        self._bridge.entry.connect(self._added, Qt.ConnectionType.QueuedConnection)
        unsubscribe = journal.subscribe(self._bridge.entry.emit)
        self.destroyed.connect(lambda *_: unsubscribe())
        self.refresh()

    def filters(self):
        return dict(level=self.level.currentData(), source=self.source.currentData(), search=self.search.text(),
                    mine=self.mine.isChecked(), group=self.group.isChecked())

    def _note_sources(self, entries):
        for entry in entries:
            if entry.source not in self._sources:
                self._sources.add(entry.source)
                self.source.addItem(entry.source, entry.source)

    def refresh(self, *_):
        """Rebuild the view (a filter changed, or the tab is shown); scrolled back, it stays where it was."""
        entries = self.journal.entries()
        self._note_sources(entries)
        groups = visible_groups(entries, **self.filters())
        self._last = list(groups[-1]) if groups else None
        with self._keeping_scroll():
            self.view.setPlainText('\n'.join(shown_line(line, count) for _key, line, count in groups))

    @contextlib.contextmanager
    def _keeping_scroll(self):
        bar = self.view.verticalScrollBar()
        at_end, position = bar.value() >= bar.maximum(), bar.value()
        yield
        if at_end:
            self.view.moveCursor(QTextCursor.MoveOperation.End)
            bar.setValue(bar.maximum())
        else:
            bar.setValue(position)

    def _added(self, entry):
        """A new entry at O(1): a new line, or the last «(×N)» line rewritten; scrolled back, the view stays."""
        self._note_sources([entry])
        if not self.isVisible():
            self._dirty = True                  # a hidden tab is redrawn when it is shown
            return
        groups = visible_groups([entry], **self.filters())
        if not groups:
            return                              # filtered out
        key, line, _count = groups[0]
        with self._keeping_scroll():
            if self.group.isChecked() and self._last is not None and self._last[0] == key:
                self._last[1], self._last[2] = line, self._last[2] + 1
                cursor = self.view.textCursor()
                cursor.movePosition(QTextCursor.MoveOperation.End)
                cursor.select(QTextCursor.SelectionType.BlockUnderCursor if self.view.blockCount() > 1
                              else QTextCursor.SelectionType.Document)
                prefix = '\n' if self.view.blockCount() > 1 else ''
                cursor.insertText(prefix + shown_line(line, self._last[2]))
            else:
                self._last = [key, line, 1]
                self.view.appendPlainText(line)

    def showEvent(self, event):
        super().showEvent(event)
        if getattr(self, '_dirty', False):
            self._dirty = False
            self.refresh()

    def text(self):
        return self.view.toPlainText()


# -- runs ---------------------------------------------------------------------------------------------------------
def parse_run_name(path):
    """(start datetime, robot) of a run file named <date>_<time>_<robot>.<ext>, or None."""
    stem = os.path.splitext(os.path.basename(path))[0]
    match = _RUN_NAME.match(stem)
    if not match:
        return None
    try:
        when = datetime.datetime.strptime(match.group(1) + ' ' + match.group(2), '%Y-%m-%d %H-%M-%S')
    except ValueError:
        return None
    return when, re.sub(r'-\d+$', '', match.group(3))          # «robot-2» from a unique_path() suffix


def group_runs(paths):
    """Runs: [{'start', 'robot', 'journal', 'csv', 'video', 'more'}], newest first. A run starts with its journal; a
    CSV or video of the same robot belongs to the latest journal that started before it (a record starts after the
    connect), never to an older one. That journal's second CSV makes a run of its own; its second video ('-2'
    from a second recording) goes to 'more'. Files without a journal make a run of their own."""
    parsed = []
    for path in paths:
        kind = RUN_KINDS.get(os.path.splitext(path)[1].lower())
        info = parse_run_name(path)
        if kind and info:
            parsed.append((info[0], info[1], kind, path))
    runs = [{'start': when, 'robot': robot, 'journal': path, 'csv': None, 'video': None, 'more': []}
            for when, robot, kind, path in parsed if kind == 'journal']
    runs.sort(key=lambda r: r['start'])
    journals = list(runs)

    def order(item):                    # in time; of one ride, 'x.mkv' before 'x-2.mkv' (a second recording)
        when, robot, kind, path = item
        number = re.search(r'-(\d+)$', os.path.splitext(os.path.basename(path))[0])
        return when, robot, kind, int(number.group(1)) if number else 1, path

    for when, robot, kind, path in sorted(parsed, key=order):
        if kind == 'journal':
            continue
        latest = None
        for run in journals:
            if run['robot'] == robot and run['start'] <= when:
                latest = run
        if latest is not None and latest[kind] is None:
            latest[kind] = path
        elif latest is not None and kind == 'video':
            latest['more'].append(path)
        else:
            runs.append({'start': when, 'robot': robot, 'journal': None, 'csv': None, 'video': None, 'more': [],
                         kind: path})
    runs.sort(key=lambda r: r['start'], reverse=True)
    return runs


def list_run_files(folder=RUNS_DIR):
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return [os.path.join(folder, name) for name in names if os.path.splitext(name)[1].lower() in RUN_KINDS]


class RideReportDialog(QDialog):
    """«Звіт поїздки»: tools.ride_report in its own process (ui.tool_runner), its output here."""

    def __init__(self, run, parent=None):
        super().__init__(parent)
        from ui.tool_runner import ToolRunner
        self.setWindowTitle('Звіт поїздки')
        self.resize(900, 600)
        layout = QVBoxLayout(self)
        self.runner = ToolRunner(self, source='Журнал')
        self.runner.setObjectName('rideReportRunner')
        layout.addWidget(self.runner, 1)
        argv = [run['csv']]
        if run.get('journal'):
            argv += ['--journal', run['journal']]
        self.runner.run('ride_report', argv)

    def done(self, result):
        self.runner.shutdown()
        super().done(result)


class RunsView(QWidget):
    """Журнал → «Поїздки»."""
    COLUMNS = ('Початок', 'Робот', 'Журнал', 'CSV', 'Відео')

    def __init__(self, folder=RUNS_DIR, parent=None, open_url=None):
        super().__init__(parent)
        self.folder = folder
        self.open_url = open_url or (lambda path: QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
        self.runs = []
        self.dialog = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        hint = QLabel('Поїздки з теки logs\\robot: журнал, CSV і відео одного запуску поруч (той самий робот і час).')
        hint.setObjectName('hintLabel')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setObjectName('runsTable')
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self.update_buttons)
        layout.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.buttons = {}
        for key, text, tip in (
                ('refresh', 'Оновити', 'Перечитати теку поїздок.'),
                ('open', 'Відкрити', 'Відкрити теку з файлами поїздки.'),
                ('csv', 'CSV в Excel', 'Відкрити CSV поїздки програмою для CSV (Excel).'),
                ('video', 'Відео', 'Відкрити відео поїздки програвачем.'),
                ('export', 'Експорт…', 'Скопіювати журнал, CSV і відео поїздки в іншу теку.'),
                ('report', 'Звіт поїздки', 'Звіт pixi run ride_report: зв’язок, ARM, затримки, події — з CSV і '
                                           'журналу цієї поїздки.')):
            button = QPushButton(text)
            button.setObjectName('runs:' + key)
            button.setToolTip(tip)
            row.addWidget(button)
            self.buttons[key] = button
        row.addStretch(1)
        layout.addLayout(row)
        self.buttons['refresh'].clicked.connect(self.refresh)
        self.buttons['open'].clicked.connect(lambda: self._open_file(self.folder_of(self.selected())))
        self.buttons['csv'].clicked.connect(lambda: self._open_file((self.selected() or {}).get('csv')))
        self.buttons['video'].clicked.connect(lambda: self._open_file((self.selected() or {}).get('video')))
        self.buttons['export'].clicked.connect(self._export)
        self.buttons['report'].clicked.connect(self.report)
        self.refresh()

    @staticmethod
    def folder_of(run):
        if not run:
            return None
        path = run.get('journal') or run.get('csv') or run.get('video')
        return os.path.dirname(path) if path else None

    def refresh(self):
        self.runs = group_runs(list_run_files(self.folder))
        self.table.setRowCount(len(self.runs))
        for i, run in enumerate(self.runs):
            cells = (run['start'].strftime('%Y-%m-%d %H:%M:%S'), run['robot'],
                     *(os.path.basename(run[k]) if run[k] else '—' for k in ('journal', 'csv')),
                     (os.path.basename(run['video']) if run['video'] else '—')
                     + (' +{}'.format(len(run['more'])) if run.get('more') else ''))
            for j, text in enumerate(cells):
                self.table.setItem(i, j, QTableWidgetItem(text))
        if self.runs:
            self.table.selectRow(0)
        self.update_buttons()

    def selected(self):
        rows = self.table.selectionModel().selectedRows()
        return self.runs[rows[0].row()] if rows and rows[0].row() < len(self.runs) else None

    def update_buttons(self):
        run = self.selected()
        self.buttons['open'].setEnabled(run is not None)
        self.buttons['export'].setEnabled(run is not None)
        self.buttons['csv'].setEnabled(bool(run and run['csv']))
        self.buttons['video'].setEnabled(bool(run and run['video']))
        self.buttons['report'].setEnabled(bool(run and run['csv']))

    def _open_file(self, path):
        if path:
            self.open_url(path)

    def export_to(self, run, target):
        os.makedirs(target, exist_ok=True)
        copied = []
        for path in [run.get(key) for key in ('journal', 'csv', 'video')] + list(run.get('more', ())):
            if path:
                copied.append(shutil.copy2(path, target))
        return copied

    def _export(self):
        run = self.selected()
        if run is None:
            return
        target = QFileDialog.getExistingDirectory(self, 'Куди скопіювати поїздку')
        if target:
            self.export_to(run, target)

    def report(self):
        run = self.selected()
        if not run or not run['csv']:
            return None
        self.shutdown()                          # the previous report ends first: no process outlives its dialog
        self.dialog = RideReportDialog(run, self)
        self.dialog.show()
        return self.dialog

    def shutdown(self):
        if self.dialog is not None:
            self.dialog.done(0)
            self.dialog = None


class JournalTab(QWidget):
    def __init__(self, journal, parent=None, runs_folder=RUNS_DIR):
        super().__init__(parent)
        self.journal = journal
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        self.tabs = QTabWidget()
        self.tabs.setObjectName('journalTabs')
        self.events = EventsView(journal)
        self.runs = RunsView(runs_folder)
        self.tabs.addTab(self.events, 'Події')
        self.tabs.addTab(self.runs, 'Поїздки')
        self.tabs.currentChanged.connect(lambda index: index == 1 and self.runs.refresh())
        layout.addWidget(self.tabs, 1)
        self.view = self.events.view           # U2 API: the journal's text view

    def text(self):
        return self.events.text()


class LastLines(QLabel):
    """The last N journal lines (Керування's bottom panel). S13 A6: always N lines high and never wider than its
    place: a long line is cut with «…», the tooltip has it whole."""

    def __init__(self, journal, count=3, parent=None):
        super().__init__(parent)
        self.setObjectName('journalLastLines')
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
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
        self.setToolTip(self.text())

    def sizeHint(self):
        return QSize(40, self.fontMetrics().lineSpacing() * self._count + 2)

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        metrics, rect = self.fontMetrics(), self.contentsRect()
        for number, line in enumerate(self.text().split('\n')):
            painter.drawText(rect.left(), rect.top() + number * metrics.lineSpacing() + metrics.ascent(),
                             metrics.elidedText(line, Qt.TextElideMode.ElideRight, rect.width()))
        painter.end()


__all__ = ['JournalTab', 'LastLines', 'EventsView', 'RunsView', 'RideReportDialog', 'group_runs', 'visible_lines',
           'INFO']
