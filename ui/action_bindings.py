"""S10 U6: the bindings at work and their page (Робот → Функції і кнопки → «Дії програми», «Макроси»).

    bindings = ActionBindings(window)       # listens to the keyboard (IP window only) and the remote (robot process)
    bindings.add(Binding('key:F2', 'press', 'detector.toggle'))

Keys are taken only in the IP-camera window (not in webcam / file mode: the user's decision) and never while a text
field has the focus. A bound key wins over the window's own use of it (a warning said so when it was bound). Remote
buttons come from the robot control process ({'ev': 'joy'}), so they work while «Підключити робота» runs; the
remote's main functions and ARM are its own (refused / warned at binding time).
"""
import logging
import time

from PySide6.QtCore import QEvent, QKeyCombination, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ui.action_catalog import ActionCatalog
from ui.bindings import (FIXED, KIND_TEXT, KINDS, Binding, BindingStore, Macro, PressTracker, check, control_text,
                         macros_from_json)
from ui.journal_model import SOURCE_SCREEN, WARNING

log = logging.getLogger(__name__)
TICK_MS = 50
WINDOW_KEYS = {'key:G': 'Готовність', 'key:R': 'Редагування зон', 'key:Q': 'Режим їзди',
               'key:C': 'Зберегти розкладку камер'}
MODIFIER_KEYS = (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta, Qt.Key.Key_AltGr)
TEXT_INPUTS = (QLineEdit, QAbstractSpinBox, QPlainTextEdit, QTextEdit)


def key_control(event):
    """'key:F2', 'key:Ctrl+F2' for a key event (None for a lone modifier)."""
    key = event.key()
    if key in MODIFIER_KEYS or key == Qt.Key.Key_unknown:
        return None
    mods = event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier |
                                Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
    text = QKeySequence(QKeyCombination(Qt.KeyboardModifier(mods), Qt.Key(key))).toString(
        QKeySequence.SequenceFormat.PortableText)
    return 'key:' + text if text else None


class ActionBindings(QObject):
    changed = Signal()
    captured = Signal(str)                  # a control seen while capturing (the binding dialog)

    def __init__(self, window, store=None):
        super().__init__(window)
        self.window = window
        self.journal = window.journal
        self.catalog = ActionCatalog(window)
        self.store = store or BindingStore()
        self.bindings = self.store.load()
        if self.store.warning:
            self.journal.add(WARNING, 'дії', self.store.warning)
        self.tracker = PressTracker()
        self.capturing = False
        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        QApplication.instance().installEventFilter(self)
        window.robot_ui.controller.joy.connect(self._joy)
        self._mapped_swaps = set()
        window.robot_ui.controller.cameraSwap.connect(self._camera_swap)
        window.actions.stop_handlers.append(self.catalog.cancel_macro)
        window.robot_ui.controller.status.connect(lambda status: status is None and self.release_all('joy:'))

    def shutdown(self):
        """The window closes: the app-wide filter and the tick go (a filter left behind sees every event of the
        application from then on), held controls are released."""
        self.release_all('')
        self.timer.stop()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    # -- the list ---------------------------------------------------------------------------------------------
    def joy_used(self):
        return (self.window.robot_ui.status or {}).get('joy_used') or {}

    def check(self, binding):
        """The remote's controls in use (main and S8 functions) come from the robot process' joystick mapping."""
        return check(binding, self.bindings, self.joy_used(), WINDOW_KEYS)

    def add(self, binding):
        problem, _warnings = self.check(binding)
        if problem:
            raise ValueError(problem)
        self.bindings.append(binding)
        self._save()
        self.journal.operator(SOURCE_SCREEN, 'прив’язка: {} ({}) → {}'.format(
            control_text(binding.control), KIND_TEXT[binding.kind], self.catalog.title(binding.action)))
        return binding

    def remove(self, binding):
        if binding in self.bindings:
            self.bindings.remove(binding)
            self._save()
            self.journal.operator(SOURCE_SCREEN, 'прив’язку прибрано: {} ({})'.format(
                control_text(binding.control), KIND_TEXT[binding.kind]))

    def _save(self):
        try:
            self.store.save(self.bindings)
        except OSError as error:
            self.journal.add(WARNING, 'дії', 'прив’язки не збережено: {}'.format(error))
            log.warning('ui bindings not saved: %s', error)
        self.changed.emit()

    # -- the controls -----------------------------------------------------------------------------------------
    def active(self):
        """Only in the IP-camera window (webcam / file mode: not for now), the window active."""
        w = self.window
        return w.page_stack.currentWidget() is w.ip_page and w.isActiveWindow()

    def _bound(self, control):
        return any(b.control == control for b in self.bindings)

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QEvent.Type.WindowDeactivate and obj is self.window:
            self.release_all('key:')            # Alt+Tab with a held key: its hold ends now
            return False
        if kind not in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride):
            return False
        if not hasattr(event, 'key'):
            return False
        control = key_control(event)
        if control is None:
            return False
        if kind == QEvent.Type.KeyRelease and self.tracker.held(control):
            if not event.isAutoRepeat():         # a release always ends its hold (focus or window changed meanwhile)
                self._control(control, False)
            return self._bound(control) and self.active()
        if self.capturing:
            if kind == QEvent.Type.KeyPress and not event.isAutoRepeat():
                self.captured.emit(control)
            return kind != QEvent.Type.KeyRelease and control not in FIXED   # Space / Pause: STOP still works
        if not self._bound(control) or not self.active():
            return False
        focus = QApplication.focusWidget()
        if isinstance(focus, TEXT_INPUTS) or (isinstance(focus, QComboBox) and focus.isEditable()):
            return False
        if kind == QEvent.Type.ShortcutOverride:
            event.accept()                  # ours: the window's shortcut on the same key does not fire
            return True
        if event.isAutoRepeat():
            return True
        self._control(control, kind == QEvent.Type.KeyPress)
        return True

    def _camera_swap(self, source):
        if not self.capturing and self.window.page_stack.currentWidget() is self.window.ip_page:
            self.catalog.run('video.swap', source)

    def _joy(self, control, down, camera_swap=False):
        control = 'joy:' + control
        if down and camera_swap:
            self._mapped_swaps.add(control)
        else:
            self._mapped_swaps.discard(control)
        if self.capturing:
            if down:
                self.captured.emit(control)
            return
        if self._bound(control) and self.window.page_stack.currentWidget() is self.window.ip_page:
            self._control(control, down)

    def release_all(self, prefix=''):
        """End the holds of the controls held now (the window lost focus; the remote's process is gone)."""
        t = time.monotonic()
        self._fire([e for control in self.tracker.held_controls() if control.startswith(prefix)
                    for e in self.tracker.feed(control, False, t)])

    def _control(self, control, down):
        self._fire(self.tracker.feed(control, down, time.monotonic()))

    def _tick(self):
        self._fire(self.tracker.tick(time.monotonic()))

    def _fire(self, events):
        for kind, control in events:
            want, phase = ('hold', 'end') if kind == 'release' else (kind, 'start' if kind == 'hold' else 'press')
            for binding in [b for b in self.bindings if b.control == control and b.kind == want]:
                if binding.action == 'video.swap' and control in self._mapped_swaps:
                    continue
                self.catalog.run(binding.action, control_text(control), phase=phase)


# -- the page section --------------------------------------------------------------------------------------------
class BindingDialog(QDialog):
    """A new binding: the action, the kind, the control (press it)."""

    def __init__(self, bindings, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Нова прив’язка дії')
        self.bindings = bindings
        self.control = None
        form = QFormLayout(self)
        self.action = QComboBox()
        self.action.setObjectName('bindingAction')
        for action, group, title in bindings.catalog.entries():
            self.action.addItem('{} · {}'.format(group, title), action)
        self.kind = QComboBox()
        for kind in KINDS:
            self.kind.addItem(KIND_TEXT[kind], kind)
        self.kind.setToolTip('натискання — щоразу; утримання — увімкнено, поки тримаєте; довге — після 0,8 с; '
                             'подвійне — два натискання за 0,4 с [ПРИПУЩЕННЯ].')
        self.capture = QPushButton('Натисніть, потім клавішу або кнопку пульта…')
        self.capture.setCheckable(True)
        self._capture_connected = False
        self.capture.toggled.connect(self._capture)
        self.control_label = QLabel('—')
        self.notes = QLabel('')
        self.notes.setWordWrap(True)
        form.addRow('Дія', self.action)
        form.addRow('Вид', self.kind)
        form.addRow(self.capture)
        form.addRow('Орган', self.control_label)
        form.addRow(self.notes)
        self.buttons = QDialogButtonBox()
        self.ok = self.buttons.addButton('Прив’язати', QDialogButtonBox.ButtonRole.AcceptRole)
        self.buttons.addButton('Скасувати', QDialogButtonBox.ButtonRole.RejectRole)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        form.addRow(self.buttons)
        self.kind.currentIndexChanged.connect(lambda _i: self._update())
        self._update()

    def _capture(self, on):
        if self._capture_connected == on:
            return
        self.bindings.capturing = on
        if on:
            self.bindings.captured.connect(self._captured)
        else:
            self.bindings.captured.disconnect(self._captured)
        self._capture_connected = on

    def _captured(self, control):
        self.control = control
        self.capture.setChecked(False)
        self._update()

    def binding(self):
        if self.control is None:
            return None
        return Binding(self.control, self.kind.currentData(), self.action.currentData())

    def _update(self):
        binding = self.binding()
        if binding is None:
            self.control_label.setText('—')
            self.notes.setText('')
            self.ok.setEnabled(False)
            return
        self.control_label.setText(control_text(binding.control))
        problem, warnings = self.bindings.check(binding)
        self.notes.setText(('✗ ' + problem) if problem else '\n'.join('⚠ ' + w for w in warnings))
        self.ok.setEnabled(problem is None)

    def done(self, result):
        self._capture(False)
        super().done(result)


class MacroDialog(QDialog):
    def __init__(self, catalog, macro=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Макрос')
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(macro.name if macro else '')
        self.name.setPlaceholderText('наприклад «світло і сирена»')
        form.addRow('Назва', self.name)
        layout.addLayout(form)
        self.steps = QListWidget()
        self.steps.setObjectName('macroSteps')
        layout.addWidget(self.steps)
        row = QHBoxLayout()
        self.action = QComboBox()
        for action, group, title in catalog.entries(with_macros=False):
            self.action.addItem('{} · {}'.format(group, title), action)
        self.pause = QDoubleSpinBox()
        self.pause.setRange(0.0, 60.0)
        self.pause.setSingleStep(0.5)
        self.pause.setSuffix(' с')
        self.pause.setToolTip('Пауза після цього кроку, с (0..60).')
        add = QPushButton('Додати крок')
        add.clicked.connect(lambda: self.add_step(self.action.currentData(), self.pause.value(),
                                                  self.action.currentText()))
        remove = QPushButton('Прибрати крок')
        remove.clicked.connect(lambda: self.steps.takeItem(self.steps.currentRow()))
        for widget in (self.action, self.pause, add, remove):
            row.addWidget(widget)
        layout.addLayout(row)
        self.error = QLabel('')
        layout.addWidget(self.error)
        buttons = QDialogButtonBox()
        buttons.addButton('Зберегти', QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton('Скасувати', QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for action, pause in (macro.steps if macro else ()):
            self.add_step(action, pause, catalog.title(action))

    def add_step(self, action, pause, title):
        item = QListWidgetItem('{} · потім {:.1f} с'.format(title, pause))
        item.setData(Qt.ItemDataRole.UserRole, (action, float(pause)))
        self.steps.addItem(item)

    def macro(self):
        steps = tuple(self.steps.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.steps.count()))
        return Macro(self.name.text().strip(), tuple(tuple(s) for s in steps)).validate()

    def _accept(self):
        try:
            self.macro()
        except ValueError as error:
            self.error.setText('Не збережено: {}'.format(error))
            return
        self.accept()


class BindingsSection(QWidget):
    """«Дії програми» and «Макроси» on the Функції і кнопки page."""

    def __init__(self, bindings, pages, parent=None):
        super().__init__(parent)
        self.bindings = bindings
        self.pages = pages
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        box = QGroupBox('Дії програми: клавіші й кнопки пульта')
        inner = QVBoxLayout(box)
        note = QLabel('Будь-яку дію каталогу можна прив’язати до клавіші (або сполучення) чи кнопки пульта. Пробіл і '
                      'Pause (СТОП) та SF (ARM) закріплені. Дії не дають газ, кермо чи ARM і не змінюють параметри '
                      'робота. Прив’язки зберігаються для цього ПК (разом з налаштуваннями пульта), макроси — у '
                      'профілі робота. Працює лише у вікні IP-камер.')
        note.setWordWrap(True)
        note.setObjectName('hintLabel')
        inner.addWidget(note)
        self.table = QTableWidget(0, 3)
        self.table.setObjectName('bindingsTable')
        self.table.setHorizontalHeaderLabels(['Орган', 'Вид', 'Дія'])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setMinimumHeight(140)
        inner.addWidget(self.table)
        row = QHBoxLayout()
        self.add_button = QPushButton('+ Прив’язати дію…')
        self.add_button.setObjectName('addBinding')
        self.add_button.clicked.connect(self.add)
        self.remove_button = QPushButton('Прибрати')
        self.remove_button.clicked.connect(self.remove)
        row.addWidget(self.add_button)
        row.addWidget(self.remove_button)
        row.addStretch(1)
        inner.addLayout(row)
        layout.addWidget(box)
        macros = QGroupBox('Макроси цього робота')
        inner = QVBoxLayout(macros)
        self.macro_list = QListWidget()
        self.macro_list.setObjectName('macroList')
        self.macro_list.setMaximumHeight(120)
        inner.addWidget(self.macro_list)
        row = QHBoxLayout()
        for text, handler in (('+ Новий макрос…', self.new_macro), ('Змінити…', self.edit_macro),
                              ('Видалити', self.delete_macro), ('Виконати', self.run_macro)):
            button = QPushButton(text)
            button.clicked.connect(lambda _c=False, h=handler: h())
            row.addWidget(button)
        row.addStretch(1)
        inner.addLayout(row)
        layout.addWidget(macros)
        bindings.changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        catalog = self.bindings.catalog
        self.table.setRowCount(0)
        for binding in self.bindings.bindings:
            r = self.table.rowCount()
            self.table.insertRow(r)
            for c, text in enumerate((control_text(binding.control), KIND_TEXT[binding.kind],
                                      catalog.title(binding.action))):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, binding)
                self.table.setItem(r, c, item)
        self.macro_list.clear()
        for macro in catalog.macros():
            item = QListWidgetItem('{} — {} кроків'.format(macro.name, len(macro.steps)))
            item.setData(Qt.ItemDataRole.UserRole, macro.name)
            self.macro_list.addItem(item)

    def add(self, dialog=None):
        dialog = dialog or BindingDialog(self.bindings, self)
        if dialog.exec() != QDialog.DialogCode.Accepted or dialog.binding() is None:
            return None
        binding = dialog.binding()
        _problem, warnings = self.bindings.check(binding)
        if warnings and QMessageBox.question(self, 'Прив’язка', '\n'.join(warnings) + '\n\nВсе одно прив’язати?',
                                             QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                             QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Yes:
            return None
        try:
            return self.bindings.add(binding)
        except ValueError as error:
            QMessageBox.warning(self, 'Прив’язка', str(error))
            return None

    def remove(self):
        item = self.table.item(self.table.currentRow(), 0)
        if item is not None:
            self.bindings.remove(item.data(Qt.ItemDataRole.UserRole))

    # -- macros (in the robot's profile) ----------------------------------------------------------------------
    def _profile(self):
        from robot.robot_profiles import ProfileStore
        if not self.pages.need_profile():
            return None, None
        store = ProfileStore()
        return store, store.get(self.pages.profile)

    def save_macros(self, macros):
        import dataclasses
        store, profile = self._profile()
        if profile is None:
            return False
        try:
            store.add(dataclasses.replace(profile, macros=tuple(m.to_json() for m in macros)), overwrite=True)
        except (OSError, ValueError) as error:
            self.pages.say('макроси не збережено: {}'.format(error))
            return False
        self.refresh()
        return True

    def _macros(self):
        return list(self.bindings.catalog.macros())

    def _chosen(self):
        item = self.macro_list.currentItem()
        return None if item is None else item.data(Qt.ItemDataRole.UserRole)

    def new_macro(self, dialog=None):
        if not self.pages.need_profile():
            return False
        dialog = dialog or MacroDialog(self.bindings.catalog, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        macro = dialog.macro()
        macros = [m for m in self._macros() if m.name != macro.name] + [macro]
        if self.save_macros(macros):
            self.pages.journal.operator(SOURCE_SCREEN, 'макрос «{}»: {} кроків'.format(macro.name, len(macro.steps)))
            return True
        return False

    def edit_macro(self):
        name = self._chosen()
        macro = next((m for m in self._macros() if m.name == name), None)
        if macro is None:
            return
        dialog = MacroDialog(self.bindings.catalog, macro, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            new = dialog.macro()
            self.save_macros([new if m.name == name else m for m in self._macros()])

    def delete_macro(self):
        name = self._chosen()
        if name and QMessageBox.question(self, 'Макрос', 'Видалити макрос «{}»?'.format(name),
                                         QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                         QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes:
            self.save_macros([m for m in self._macros() if m.name != name])

    def run_macro(self):
        name = self._chosen()
        if name:
            self.bindings.catalog.run('macro:' + name, 'Екран')


__all__ = ['ActionBindings', 'BindingDialog', 'BindingsSection', 'MacroDialog', 'key_control', 'macros_from_json']
