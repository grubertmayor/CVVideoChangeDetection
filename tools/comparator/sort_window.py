"""The sorting window: one look after another, four pictures; 1 object, 0 noise, space skip, Backspace one back.

    python -m tools.comparator.sort_window     # looks: datasets/comparator/sort/looks.npz (tools.comparator.choose_own)

Every answer is written at once to answers.json beside the looks; the next start goes on where it stopped.
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import json
import sys
from pathlib import Path

import cv2
import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

FOLDER = Path(__file__).resolve().parents[2] / 'datasets' / 'comparator' / 'sort'
SHOWN = 300
SHOWN_PICTURES = (('now_colour', 'Зараз'), ('empty_colour', 'Те саме місце порожнє'), ('mask', 'Що змінилося'),
                  ('ago', '0,3 с тому'))
OBJECT, NOISE, SKIP = 1, 0, 'skip'


class Answers:
    """{number of the look: 1, 0 or 'skip'}, on the disk after every change."""

    def __init__(self, path):
        self.path = Path(path)
        self.given = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}

    def put(self, number, value):
        self.given[str(number)] = value
        self._write()

    def drop(self, number):
        self.given.pop(str(number), None)
        self._write()

    def _write(self):
        part = self.path.with_suffix('.part')
        part.write_text(json.dumps(self.given), encoding='utf-8')
        part.replace(self.path)

    def next(self, count):
        return next((number for number in range(count) if str(number) not in self.given), None)

    def last(self, before):
        return max((int(n) for n in self.given if before is None or int(n) < before), default=None)


class SortWindow(QWidget):
    def __init__(self, folder=FOLDER):
        super().__init__()
        with np.load(Path(folder) / 'looks.npz', allow_pickle=False) as data:
            self.pictures = {name: data[name] for name, _title in SHOWN_PICTURES}
        self.count = len(self.pictures['mask'])
        self.answers = Answers(Path(folder) / 'answers.json')
        self.setWindowTitle('Сортування: об’єкт чи шум')
        page = QVBoxLayout(self)
        self.head = QLabel()
        self.head.setStyleSheet('font-size: 16pt')
        page.addWidget(self.head)
        grid = QGridLayout()
        page.addLayout(grid)
        self.places = {}
        for place, (name, title) in enumerate(SHOWN_PICTURES):
            text, picture = QLabel(title), QLabel()
            text.setStyleSheet('font-size: 12pt')
            text.setAlignment(Qt.AlignmentFlag.AlignCenter)
            picture.setFixedSize(SHOWN, SHOWN)
            grid.addWidget(text, 0, place)
            grid.addWidget(picture, 1, place)
            self.places[name] = picture
        row = QHBoxLayout()
        page.addLayout(row)
        for text, action in (('1 — об’єкт (людина, машина, тварина)', lambda: self.answer(OBJECT)),
                             ('0 — шум (гілки, тінь, світло)', lambda: self.answer(NOISE)),
                             ('Пробіл — не знаю', lambda: self.answer(SKIP)), ('⟵ Backspace — назад', self.back)):
            button = QPushButton(text)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setStyleSheet('font-size: 12pt; padding: 10px')
            button.clicked.connect(lambda _checked=False, act=action: act())
            row.addWidget(button)
        self.note = QLabel('Відповідь зберігається одразу. Вікно можна закрити будь-коли: наступного разу продовжите звідси.')
        page.addWidget(self.note)
        self.show_next()

    def show_next(self):
        self.show_look(self.answers.next(self.count))

    def show_look(self, number):
        self.number = number
        done = len(self.answers.given)
        self.head.setText('Готово, усе посортовано. Дякую!' if number is None else 'Залишилося {} з {}'.format(self.count - done, self.count))
        for name, _title in SHOWN_PICTURES:
            if number is None:
                self.places[name].clear()
                continue
            picture = self.pictures[name][number]
            exact = cv2.INTER_NEAREST if name == 'mask' else cv2.INTER_CUBIC
            picture = cv2.resize(picture, (SHOWN, SHOWN), interpolation=exact)
            picture = cv2.cvtColor(picture, cv2.COLOR_BGR2RGB if picture.ndim == 3 else cv2.COLOR_GRAY2RGB)
            self.places[name].setPixmap(QPixmap.fromImage(
                QImage(picture.tobytes(), SHOWN, SHOWN, 3 * SHOWN, QImage.Format.Format_RGB888)))

    def answer(self, value):
        if self.number is not None:
            self.answers.put(self.number, value)
            self.show_next()

    def back(self):
        last = self.answers.last(self.number)
        if last is not None:
            self.answers.drop(last)
            self.show_look(last)

    def keyPressEvent(self, event):
        action = {Qt.Key.Key_1: lambda: self.answer(OBJECT), Qt.Key.Key_0: lambda: self.answer(NOISE),
                  Qt.Key.Key_Space: lambda: self.answer(SKIP), Qt.Key.Key_Backspace: self.back}.get(event.key())
        if action is not None and not event.isAutoRepeat():
            action()
        else:
            super().keyPressEvent(event)


if __name__ == '__main__':
    application = QApplication(sys.argv)
    window = SortWindow()
    window.show()
    sys.exit(application.exec())
