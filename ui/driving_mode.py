"""S13 U4: «Режим їзди»: the whole screen for the cameras in the chosen layout and one thin line above them.

    driving = DrivingMode(window)        # app.MainWindow with ip_page, robot_ui, journal
    driving.toggle()                     # the button, Q, the catalogue action; Esc leaves

It is the same window with everything else hidden: video, detection, robot control, STOP keys and questions are not
touched, and leaving puts the window back as it was.
"""
import html
import time

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QAbstractItemView, QApplication, QLabel
from shiboken6 import isValid

from ui import robot_view as view
from ui.journal_model import ERROR, SOURCE_KEYBOARD, SOURCE_SCREEN, WARNING

REFRESH_MS = 250
WARNING_S = 8.0                          # a warning of the journal stays this long in the line
COLORS = {view.OK: '#8fe3a0', view.WARN: '#ffd166', view.BAD: '#ff8a8a', view.OFF: '#c9d3e0', 'info': '#e8eef7'}
STYLE = 'background: rgba(8, 13, 22, 150); color: #e8eef7; padding: 2px 10px; font-size: 13px;'
ALERT_STYLE = 'background: rgba(190, 25, 25, 225); color: white; padding: 2px 10px; font-size: 13px; font-weight: bold;'


def line_parts(status, video_ms):
    """[(text, state)]: link · video delay · battery · ARM and mode · speed; what the robot does not send is left out."""
    parts = []
    if status is not None:
        text, state = view.link_chip(status)
        parts.append((text.replace('● ', ''), state))
    if video_ms is not None:
        parts.append(('відео {:.0f} мс'.format(video_ms), 'info'))
    if status is None:
        return parts
    battery, state = view.battery_chip(status)
    if battery:
        parts.append((battery, state))
    if status.get('mode') or status.get('armed') is not None:
        parts.append(view.arm_chip(status))
    if status.get('speed') is not None:
        parts.append(('{:.1f} м/с'.format(status['speed']).replace('.', ','), 'info'))
    return parts


def is_typing():
    from ui.main_window import TEXT_INPUTS
    focus = QApplication.focusWidget()
    if isinstance(focus, QAbstractItemView) and focus.editTriggers() != QAbstractItemView.EditTrigger.NoEditTriggers:
        return True                          # a letter starts editing its cell
    return isinstance(focus, TEXT_INPUTS) and not (hasattr(focus, 'isReadOnly') and focus.isReadOnly())


class DrivingMode(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window, self.page = window, window.ip_page
        self.active = False
        self._before = None
        self._warning = (0.0, '')
        self.line = QLabel(self.page.video_host)
        self.line.setObjectName('drivingLine')
        self.line.setTextFormat(Qt.TextFormat.RichText)
        self.line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.line.hide()
        self.page.video_host.top_line = self.line
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.page.tabs.currentChanged.connect(self._tab_changed)
        self.page.driving_button.clicked.connect(lambda: self.toggle(SOURCE_SCREEN))
        self._unsubscribe = window.journal.subscribe(self._journal_line)
        self.shortcuts = {}
        for key, call in (('Q', lambda: self.toggle(SOURCE_KEYBOARD)), ('Esc', lambda: self.leave(SOURCE_KEYBOARD)),
                          ('C', self._save_layout)):
            shortcut = QShortcut(QKeySequence(key), self.page)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(lambda call=call: None if is_typing() else call())
            self.shortcuts[key] = shortcut
        self.shortcuts['Esc'].setEnabled(False)

    def _save_layout(self):
        """C: only where the cameras are seen."""
        if self.page.tabs.currentIndex() == 0:
            self.window._camera_layout_save()

    def _tab_changed(self, index):
        """Something opened another page (a line of «Готовність» leads to its step): not in full screen."""
        if self.active and index != 0:
            self._before['tab'] = index
            self.leave()

    def _journal_line(self, entry):
        if getattr(entry, 'level', None) in (WARNING, ERROR):
            self._warning = (time.monotonic(), '{}: {}'.format(entry.source, entry.text))

    def toggle(self, origin):
        return (self.leave if self.active else self.enter)(origin)

    def enter(self, origin):
        if self.active or self.window.page_stack.currentWidget() is not self.page:
            return False
        window, page = self.window, self.page
        margins = lambda layout: layout.contentsMargins()
        self._before = {
            'state': window.windowState(), 'geometry': window.geometry(), 'tab': page.tabs.currentIndex(),
            'root': (margins(page.layout()), page.layout().spacing()), 'document': page.tabs.documentMode(),
            'control': (margins(page.control_tab.layout()), page.control_tab.layout().spacing()),
            'focus': QApplication.focusWidget()}
        page.tabs.setCurrentIndex(0)
        area = page.cameras_view
        area.reference = (max(1, area.width()), max(1, area.height()))
        self.active = True
        for widget in (page.top_bar, page.bottom_panel, page.tabs.tabBar()):
            widget.hide()
        page.tabs.setDocumentMode(True)
        for layout in (page.layout(), page.control_tab.layout()):
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
        self.shortcuts['Esc'].setEnabled(True)
        window.showFullScreen()
        area.setFocus()
        area.relayout()
        self._warning = (0.0, '')
        self.line.show()
        self.refresh()
        self.timer.start(REFRESH_MS)
        self.window.journal.operator(origin, 'режим їзди увімкнено')
        return True

    def leave(self, origin=None):
        if not self.active:
            return False
        window, page, before = self.window, self.page, self._before
        self.active = False
        self.timer.stop()
        self.line.hide()
        self.shortcuts['Esc'].setEnabled(False)
        page.cameras_view.reference = None
        for widget in (page.top_bar, page.bottom_panel, page.tabs.tabBar()):
            widget.show()
        page.tabs.setDocumentMode(before['document'])
        for layout, (margins, spacing) in ((page.layout(), before['root']), (page.control_tab.layout(), before['control'])):
            layout.setContentsMargins(margins)
            layout.setSpacing(spacing)
        page.tabs.setCurrentIndex(before['tab'])
        window.setWindowState(before['state'] & ~Qt.WindowState.WindowMinimized)
        if not before['state'] & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen):
            window.setGeometry(before['geometry'])
        page.cameras_view.set_layout(window.cameras.setup.layout)       # C may have saved another one meanwhile
        if before['focus'] is not None and isValid(before['focus']) and before['focus'].isVisible():
            before['focus'].setFocus()
        if origin:
            self.window.journal.operator(origin, 'режим їзди вимкнено')
        return True

    def refresh(self):
        """The line: the state, or the detector's alert in red; a fresh warning follows the state."""
        alert = self.window.active_alert_text()
        parts = line_parts(self.window.robot_ui.status, self.window.video_delay_ms())
        said, warning = self._warning
        if warning and time.monotonic() - said <= WARNING_S:
            parts.append((warning, view.WARN))
        text = ' &nbsp;·&nbsp; '.join(([html.escape(alert)] if alert else []) + [
            '<span style="color:{}">{}</span>'.format('white' if alert else COLORS.get(state, COLORS['info']), html.escape(t))
            for t, state in parts])
        style = ALERT_STYLE if alert else STYLE
        if self.line.styleSheet() != style:
            self.line.setStyleSheet(style)
        self.line.setText(text or 'режим їзди: Q або Esc — вийти')
        self.page.video_host.place_line()

    def shutdown(self):
        self.timer.stop()
        self._unsubscribe()
