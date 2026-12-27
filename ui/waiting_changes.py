"""S16 B5: changes in the Детектор tab wait for «Застосувати зміни»."""

from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout

ALGORITHM = 'algorithm'
CAMERA = 'detector_camera'
APPLY, DROP, CANCEL = 'apply', 'drop', 'cancel'
MARK = '● '
MARK_STYLE = 'color: #ffc857; font-weight: bold;'
WAITS = 'Нові значення почнуть діяти після «Застосувати зміни».'
OLD_VALUES = ('Детекція працює з попередніми значеннями. Нові почнуть діяти після «Застосувати зміни» '
              '(якщо змінюється модель, вона один раз прогріється знову).')


class WaitingChanges:
    """Wanted values by the name of the setting. A value equal to the one in force does not wait."""

    def __init__(self, in_force):
        self._in_force = in_force
        self.values = {}

    def __len__(self):
        return len(self.values)

    def __contains__(self, name):
        return name in self.values

    def put(self, name, value):
        self.values[name] = value
        self.settle()

    def shown(self, name):
        return self.values[name] if name in self.values else self._in_force(name)

    def drop(self, name):
        self.values.pop(name, None)

    def settle(self):
        """Something else changed the values in force: what they already are does not wait any more."""
        self.values = {name: value for name, value in self.values.items() if value != self._in_force(name)}

    def take(self):
        values, self.values = self.values, {}
        return values


class ApplyBar(QFrame):
    """The two buttons under the Детектор tab, outside its scrolling columns."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('card')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)
        row = QHBoxLayout()
        self.apply = QPushButton('Застосувати зміни')
        self.apply.setObjectName('primaryButton')
        self.apply.setToolTip('[NEW] Усі змінені тут значення починають діяти разом і зберігаються. Модель фону '
                              'перебудовується не більше одного разу. Камера, алгоритм, розмір обробки, пресет і '
                              'параметри до цього нічого не змінюють. Одразу діють лише: детекція увімк/вимк, зони '
                              'ігнорування, «Записати приклад», «Показати розширені параметри».')
        self.cancel = QPushButton('Скасувати зміни')
        self.cancel.setObjectName('detector:cancelChanges')
        self.cancel.setToolTip('[NEW] Повернути на екран значення, які діють зараз.')
        self.count = QLabel('')
        self.count.setObjectName('waitingCount')
        self.count.setStyleSheet(MARK_STYLE)
        for widget in (self.apply, self.cancel, self.count):
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)
        self.note = QLabel('')
        self.note.setObjectName('hintLabel')
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.show_waiting((), False)

    def show_waiting(self, names, detecting):
        self.names = tuple(names)
        for button in (self.apply, self.cancel):
            button.setEnabled(bool(names))
        self.count.setText('Не застосовано: {}'.format(len(names)) if names else '')
        self.count.setToolTip('\n'.join(names))
        self.show_detecting(detecting)

    def show_detecting(self, detecting):
        self.note.setText('' if not self.names else OLD_VALUES if detecting else WAITS)


def mark(label, on):
    """A waiting field: its name gets a dot and a colour."""
    if label is None or bool(label.property('waits')) == on:
        return
    label.setProperty('waits', on)
    label.setText(MARK + label.text() if on else label.text()[len(MARK):])
    label.setStyleSheet(MARK_STYLE if on else '')


def ask(parent, names, cancel=True):
    """APPLY, DROP or CANCEL (also Escape and closing the box; without that button they are DROP)."""
    box = QMessageBox(QMessageBox.Icon.Question, 'Незастосовані зміни детектора',
                      'У вкладці «Детектор» не застосовано: {}.\n{}'.format(len(names), ', '.join(names[:8])
                                                                           + ('…' if len(names) > 8 else '')),
                      parent=parent)
    answers = {box.addButton('Застосувати', QMessageBox.ButtonRole.AcceptRole): APPLY}
    drop = box.addButton('Не застосовувати', QMessageBox.ButtonRole.DestructiveRole)
    answers[drop] = DROP
    last = drop
    if cancel:
        last = box.addButton('Скасувати', QMessageBox.ButtonRole.RejectRole)
        answers[last] = CANCEL
    box.setEscapeButton(last)
    box.exec()
    return answers.get(box.clickedButton(), answers[last])
