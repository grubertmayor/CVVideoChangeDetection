"""S10 U8: the Детектор tab's own panels (the detector's controls and parameters are the window's, moved here).

- StageTable: «метрики зрозуміло» — each stage's time now and its p95 over the last frames, the whole pipeline's p95
  against the budget of the algorithm (CLAUDE.md: SuBSENSE <= 50 ms whole pipeline; GSOC target 30, never above
  40 ms), and what «мін. рух» means.
- EventsGallery: the snapshots of the last events (session folder), open one or the folder.
- detector camera choice: which camera of the profile the detector runs on (ui.camera_session.set_detector).
"""
import collections
import os

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

WINDOW = 150                      # frames for the p95 (10 s at 15 fps)
BUDGETS_MS = {'subsense': (50.0, 50.0), 'gsoc': (30.0, 40.0)}      # (target, hard limit); CLAUDE.md
IMAGE_EXTS = ('.jpg', '.jpeg', '.png')
GALLERY_SIZE = 24
STAGE_NAMES = {'corrupt': 'фільтр битих кадрів', 'stabilize': 'стабілізація', 'light': 'захист від змін світла',
               'blur': 'розмиття', 'apply': 'модель фону', 'morph': 'морфологія', 'blobs': 'блоби',
               'filter': 'фільтр блобів', 'clean': 'очищення маски', 'shadow': 'захист від тіні', 'track': 'трекер', 'mask': 'маска'}
MIN_MOVE_TEXT = ('«мін. рух» — найповільніший рух, який детектор ще підтвердить як новий рухомий об’єкт (з '
                 'налаштувань трекера: зміщення за вікно спостереження). Повільніший рух вважається тлом і тривоги не '
                 'дає.')


def p95(values):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]


class StageTable(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('stageTable')
        self.samples = collections.OrderedDict()           # stage -> deque of ms
        self.total = collections.deque(maxlen=WINDOW)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel('Час етапів детектора')
        title.setObjectName('sectionTitle')
        layout.addWidget(title)
        self.table = QTableWidget(0, 3)
        self.table.setObjectName('stageTimes')
        self.table.setHorizontalHeaderLabels(('Етап', 'зараз, мс', 'p95, мс'))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setDefaultSectionSize(22)
        self.table.setMinimumHeight(22 * 11 + 28)                 # ten stages and the total without a scroll
        self.table.setToolTip('Час кожного етапу на останньому кадрі і 95-й процентиль за останні {} кадрів.'
                              .format(WINDOW))
        layout.addWidget(self.table)
        self.budget = QProgressBar()
        self.budget.setObjectName('stageBudget')
        self.budget.setRange(0, 100)
        self.budget.setTextVisible(True)
        self.budget.setToolTip('p95 усього конвеєра відносно бюджету алгоритму: SuBSENSE ≤ 50 мс; GSOC — ціль 30 мс, '
                               'не більше 40 мс. Понад 100 % — детектор не встигає за камерою.')
        layout.addWidget(self.budget)
        self.min_move = QLabel(MIN_MOVE_TEXT)
        self.min_move.setObjectName('hintLabel')
        self.min_move.setWordWrap(True)
        layout.addWidget(self.min_move)
        self.update_metrics({}, 'subsense')

    def update_metrics(self, timings, algorithm):
        if timings:
            for stage, value in timings.items():
                self.samples.setdefault(stage, collections.deque(maxlen=WINDOW)).append(float(value))
            self.total.append(sum(float(v) for v in timings.values()))
        rows = list(self.samples.items())
        self.table.setRowCount(len(rows) + 1)
        for i, (stage, values) in enumerate(rows):
            for j, text in enumerate((STAGE_NAMES.get(stage, stage), '{:.1f}'.format(values[-1]), '{:.1f}'.format(p95(values)))):
                self.table.setItem(i, j, QTableWidgetItem(text))
        total_p95 = p95(self.total)
        cells = ('усього', '{:.1f}'.format(self.total[-1]) if self.total else '—',
                 '{:.1f}'.format(total_p95) if total_p95 is not None else '—')
        for j, text in enumerate(cells):
            item = QTableWidgetItem(text)
            font = item.font()
            font.setBold(True)
            item.setFont(font)
            self.table.setItem(len(rows), j, item)
        target, limit = BUDGETS_MS.get(algorithm, (None, None))
        if limit is None or total_p95 is None:
            self.budget.setValue(0)
            self.budget.setFormat('бюджет: {}'.format('немає даних' if limit else 'для цього алгоритму не задано'))
            self.budget.setProperty('over', False)
            return
        share = total_p95 / limit * 100.0
        self.budget.setValue(int(min(100, share)))
        state = 'понад ліміт' if total_p95 > limit else ('понад ціль' if total_p95 > target else 'у межах')
        self.budget.setFormat('p95 {:.1f} мс із {:.0f} мс ({:.0f} %) — {}'.format(total_p95, limit, share, state))
        self.budget.setProperty('over', total_p95 > limit)

    def reset(self):
        self.samples.clear()
        self.total.clear()
        self.update_metrics({}, 'subsense')


def recent_images(folder, count=GALLERY_SIZE):
    found = []
    try:
        for base, _dirs, files in os.walk(folder):
            for name in files:
                if name.lower().endswith(IMAGE_EXTS):
                    path = os.path.join(base, name)
                    try:
                        found.append((os.path.getmtime(path), path))
                    except OSError:
                        continue
    except OSError:
        return []
    return [path for _t, path in sorted(found, reverse=True)[:count]]


class EventsGallery(QWidget):
    REFRESH_MS = 5000

    def __init__(self, folder, parent=None, open_url=None):
        super().__init__(parent)
        self.setObjectName('eventsGallery')
        self.folder = str(folder)
        self.open_url = open_url or (lambda path: QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
        self._shown = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel('Події: знімки')
        title.setObjectName('sectionTitle')
        layout.addWidget(title)
        self.list = QListWidget()
        self.list.setObjectName('eventsList')
        self.list.setViewMode(QListWidget.ViewMode.IconMode)
        self.list.setIconSize(QSize(112, 63))
        self.list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.list.setMinimumHeight(160)
        self.list.setToolTip('Останні знімки тривог цього сеансу. Подвійний клік — відкрити знімок.')
        self.list.itemDoubleClicked.connect(lambda item: self.open_url(item.data(Qt.ItemDataRole.UserRole)))
        layout.addWidget(self.list)
        row = QHBoxLayout()
        self.open_folder = QPushButton('Відкрити теку сеансу')
        self.open_folder.setObjectName('events:openFolder')
        self.open_folder.setToolTip('Відкрити теку зі знімками подій цього сеансу.')
        self.open_folder.clicked.connect(self._open_folder)
        refresh = QPushButton('Оновити')
        refresh.setObjectName('events:refresh')
        refresh.setToolTip('Перечитати теку знімків.')
        refresh.clicked.connect(self.refresh)
        row.addWidget(self.open_folder)
        row.addWidget(refresh)
        row.addStretch(1)
        layout.addLayout(row)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(self.REFRESH_MS)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def _tick(self):
        if self.isVisible():
            self.refresh()

    def refresh(self):
        images = recent_images(self.folder)
        if images == self._shown:
            return
        self._shown = images
        self.list.clear()
        for path in images:
            item = QListWidgetItem(QIcon(QPixmap(path).scaled(self.list.iconSize(),
                                                              Qt.AspectRatioMode.KeepAspectRatio,
                                                              Qt.TransformationMode.SmoothTransformation)),
                                   os.path.basename(path)[:22])
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setToolTip(path)
            self.list.addItem(item)

    def _open_folder(self):
        os.makedirs(self.folder, exist_ok=True)
        self.open_url(self.folder)

    def shutdown(self):
        self.timer.stop()


class SampleBox(QWidget):
    """S15 R: «Записати приклад»: what the detector saw, for a repeat."""
    TIP = ('[NEW] Коли детектор помилився, натисніть одразу. Збережуться останні 20 с і наступні 10 с саме тих кадрів, '
           'які отримує детектор, без рамок, а окремо — рамки, час і налаштування. Картинки лишаються на цьому ПК '
           '(тека logs/samples), програма нікуди їх не надсилає. До натискання на диск нічого не пишеться. Цю дію можна '
           'прив’язати до клавіші: Робот → Функції і кнопки → «Дії програми».')

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.button = QPushButton('Записати приклад [NEW]')
        self.button.setObjectName('detector:saveSample')
        self.button.setToolTip(self.TIP)
        self.open_folder = QPushButton('Відкрити теку прикладів')
        self.open_folder.setObjectName('detector:openSamples')
        self.open_folder.setToolTip('Відкрити теку logs/samples із записаними прикладами.')
        self.state = QLabel('')
        self.state.setObjectName('sampleState')
        self.state.setWordWrap(True)
        layout.addWidget(self.button)
        layout.addWidget(self.open_folder)
        layout.addWidget(self.state, 1)

    def recording(self):
        self.button.setEnabled(False)
        self.state.setText('Записую ще 10 с…')

    def done(self, text):
        self.button.setEnabled(True)
        self.state.setText(text[:1].upper() + text[1:])


class DetectorCameraChoice(QWidget):
    chosen = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        label = self.label = QLabel('Камера для детекції:')
        self.combo = QComboBox()
        self.combo.setObjectName('detectorCamera')
        tip = ('Камера профілю, на якій працює детектор (одна; детектор прив’язаний до неї й не йде за «основною»). '
               'Діє після «Застосувати зміни»: детектор переходить на неї і знову прогрівається; зони ігнорування в кожної '
               'камери свої. Зберігається в профілі.')
        self.combo.setToolTip(tip)
        label.setToolTip(tip)
        layout.addWidget(label)
        layout.addWidget(self.combo, 1)
        self.combo.activated.connect(lambda _i: self.chosen.emit(self.combo.currentData() or ''))

    def set_cameras(self, names, current):
        blocked = self.combo.blockSignals(True)
        self.combo.clear()
        for name in names:
            self.combo.addItem(name, name)
        self.combo.setCurrentIndex(max(0, self.combo.findData(current)))
        self.combo.setEnabled(len(names) > 1)
        self.combo.blockSignals(blocked)
