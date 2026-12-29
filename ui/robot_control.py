"""S10 U4: the robot part of the IP window wired together: RobotController (the process), the top bar's robot chips,
the HUD over the main camera, the robot row of Керування, the readiness panel, the questions, G = readiness.

    robot = RobotControl(window)      # window: app.MainWindow with its ip_page, journal, actions, settings_store
    robot.attach_hud()                # after the camera tiles change
    robot.disconnect()                # leaving the IP window / closing
"""
import dataclasses

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut

from robot import privacy
from robot.robot_profiles import ProfileStore
from robot.search import NOT_FOUND_S
from robot.settings import LISTEN_TRANSPORTS
from robot.teleop_process import control_armed
from ui import robot_view as view
from ui.journal_model import INFO, SOURCE_KEYBOARD, SOURCE_SCREEN, WARNING
from ui.robot_list import SEVERAL_S, RobotListDialog, SilentDialog
from ui.robot_pages import confirm
from ui.robot_panel import HUD_DEFAULTS, QuestionDialog, RobotController, RobotHud, hud_menu_button
from ui.top_bar import set_chip

# robot.link.HINTS: nobody answered at the address so far, by type: Auto, UDP client, UDP listen, TCP client, TCP listen
SILENT = ('not_found', 'udp_no_heartbeat', 'udp_listen_silent', 'tcp_no_heartbeat', 'tcp_refused', 'tcp_timeout',
          'tcp_listen_silent', 'only_other_sources', 'resolve_failed')
SEARCH_ON_S = 14.0            # the typed address is still asked while the list is open: 20 s with the 6 s before it
HUD_KEYS = {'visible': 'ui/hud_visible', 'size': 'ui/hud_size', 'opacity': 'ui/hud_opacity'}


class RobotControl(QObject):
    def __init__(self, window, controller=None):
        super().__init__(window)
        self.window = window
        self.page = window.ip_page
        self.journal = window.journal
        self.controller = controller or RobotController(self.journal, parent=self)
        self.status = None
        self.dialog = None
        self.pages = None                     # ui.robot_pages.RobotPages (U5), set by attach_pages()
        self.list = self.silent = None        # S17 F: «Показати роботів», «Робот мовчить»
        self._first = False                   # this profile was never connected: a silent address opens the list
        self._serial = False                  # a COM port has no addresses: neither of the two windows
        self._told = False                    # «Робот мовчить» was shown for this connection
        self.maybe_armed = set()              # profiles whose robot was armed when it was last heard
        self.hud = RobotHud()
        self.hud_settings = self._load_hud()
        self.hud.set_style(self.hud_settings['size'], self.hud_settings['opacity'])
        self.hud.setVisible(self.hud_settings['visible'])
        page = self.page
        page.hud_button_slot.addWidget(hud_menu_button(self._hud_changed, self.hud_settings))
        page.connect_robot_button.clicked.connect(self.connect)
        page.disconnect_robot_button.clicked.connect(lambda: self.disconnect(SOURCE_SCREEN))
        page.redetect_button.clicked.connect(self._redetect)
        page.record_ride_button.toggled.connect(self._record_toggled)
        page.readiness_button.clicked.connect(lambda: self.readiness(SOURCE_SCREEN))
        page.readiness_panel.refresh.connect(lambda: self.controller.send('readiness'))
        page.readiness_panel.stepChosen.connect(page.show_robot_step)
        page.functions_bar.changed.connect(self._function)
        page.top_bar.chipClicked.connect(lambda name: page.show_robot_step(view.CHIP_STEP.get(name, view.STEP_LINK)))
        self.shortcut = QShortcut(QKeySequence('G'), page)
        self.shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.shortcut.activated.connect(lambda: self.readiness(SOURCE_KEYBOARD))
        window.actions.stop_handlers.append(self.controller.stop)
        self.controller.status.connect(self._status)
        self.controller.question.connect(self._question)
        self.controller.questionClosed.connect(self._question_closed)
        self.controller.readiness.connect(self._readiness)
        self.controller.exited.connect(self._exited)
        self.controller.gone.connect(self._process_gone)
        self.update_buttons()

    def attach_pages(self, pages):
        """S10 U5: the Робот tab's pages get the status, STOP stops their tools too."""
        self.pages = pages
        self.controller.status.connect(pages.set_status)
        self.controller.exited.connect(lambda *_a: pages.set_status(None))
        self.window.actions.stop_handlers.append(pages.stop_tools)
        pages.set_status(None)

    # -- the operator's buttons ---------------------------------------------------------------------------------
    def connect(self):
        profile = self.window.ip_profile
        if not profile:
            self.journal.add(WARNING, 'робот', 'робота не вибрано: оберіть профіль у Робот → Профіль')
            return False
        self.close_list()
        self.journal.operator(SOURCE_SCREEN, 'підключити робота {}'.format(profile))
        self._first = self._told = self._serial = False
        try:
            store = ProfileStore()
            saved = store.get(profile)
            if saved.type in LISTEN_TRANSPORTS and not saved.host:       # S17: nobody is picked without the operator
                return self.list_allowed() and self.show_robots()
            self._serial = saved.type == 'serial'
            self._first = saved.type not in ('serial', 'tcp_client') and not store.worked_before(saved)
        except (OSError, ValueError) as error:       # the robot process reads the profile itself and says what is wrong
            self.journal.add(WARNING, 'робот', 'профіль не прочитано: {}'.format(error))
        ok = self.controller.connect_robot(profile)
        self.update_buttons()
        return ok

    # -- S17 F: «Показати роботів» --------------------------------------------------------------------------------
    def show_robots(self, typed_s=0.0, several=False):
        """The list for the open profile; one click there puts the address into the profile and connects."""
        name = self.window.ip_profile
        self.close_list()
        if self.controller.client is not None or not name:
            return False
        try:
            store = ProfileStore()
            profile = store.get(name)
            settings = profile.settings()
        except (OSError, ValueError) as error:
            self.journal.add(WARNING, 'робот', 'профіль не прочитано: {}'.format(error))
            return False
        self.journal.operator(SOURCE_SCREEN, 'список роботів відкрито (профіль {})'.format(name))
        self.list = RobotListDialog(self.window, settings.local_port or settings.port, profile.type, profile.bind_host, store, name,
                                    typed=settings if typed_s else None, typed_s=typed_s, take=not several)
        self.list.profile = name
        self.list.setModal(False)
        self.list.picked.connect(self._picked)
        self.list.answered.connect(self._typed_answered)
        self.list.finished.connect(self._list_closed)
        self.list.show()
        self.list.raise_()
        self.update_buttons()
        return True

    def close_list(self):
        for dialog in (self.list, self.silent):
            if dialog is not None:
                dialog.reject()
        self.list = self.silent = None

    def _list_closed(self, _result):
        self.list = None
        self.update_buttons()

    def _picked(self, row):
        """The picked address replaces the one in the profile: type, IP and port always show the truth."""
        privacy.register(row.ip)
        name = self.list.profile if self.list is not None else self.window.ip_profile
        try:
            store = ProfileStore()
            old = store.get(name)
            store.add(dataclasses.replace(old.with_connection(old.type, row.ip, old.port), sysid=row.sysid), previous=old)
        except (OSError, ValueError) as error:
            self.journal.add(WARNING, 'робот', 'профіль не збережено: {}'.format(error))
            return
        self.journal.operator(SOURCE_SCREEN, 'вибрано зі списку: {} ({}) → профіль {}'.format(row.ip, row.robot, name))
        if self.pages is not None:
            self.pages.profile_page.refresh()
        QTimer.singleShot(0, self.connect)               # after the list has closed

    def _typed_answered(self, _method):
        self.journal.add(INFO, 'робот', 'введена адреса відповіла: підключаю її')
        QTimer.singleShot(0, self.connect)

    def list_allowed(self, parent=None):
        """Never while a robot is connected; one that was armed when it fell silent needs the operator's word."""
        if self.controller.client is not None:
            return False
        if not self.maybe_armed:
            return True
        if not confirm(parent or self.window, 'Показати роботів',
                       'Робот {} був озброєний (ARM), коли зв’язок обірвався. Краще підключитися до нього й зробити DISARM.\n'
                       'Він точно вимкнений або роззброєний?'.format(', '.join(sorted(self.maybe_armed)))):
            return False
        self.maybe_armed.clear()
        return True

    def _show_silent(self, text):
        if self.silent is None:
            self.silent = SilentDialog(text, self.window)
            self.silent.showRobots.connect(self._list_after_silence)
            self.silent.finished.connect(self._silent_closed)
            self.silent.show()
        else:
            self.silent.set_text(text)

    def _silent_closed(self, _result):
        self.silent = None

    def _list_after_silence(self):
        self.disconnect(SOURCE_SCREEN)
        if self.list_allowed():
            self.show_robots()

    def _watch_silence(self, status):
        """Nobody answers at the address of the profile: the list for a new one, the reasons for one that worked before."""
        name = self.controller.profile
        if status.get('connected_ever'):
            self._first = False
            if status.get('link') in view.LIVE:
                if self.silent is not None:
                    self.silent.reject()
                (self.maybe_armed.add if control_armed(status) else self.maybe_armed.discard)(name)
            return
        if self._serial or status.get('hint_code') not in SILENT or (status.get('since_start_s') or 0) < NOT_FOUND_S:
            return
        if self._first and not self.maybe_armed:
            self._first = False
            self.disconnect()
            self.show_robots(typed_s=SEARCH_ON_S)
        elif self.silent is not None or not self._told:
            self._told = True
            self._show_silent((status.get('hint') or '').removeprefix('Робота не знайдено. '))

    def disconnect(self, origin=None):
        self.close_list()
        if not self.controller.connected and self.controller.client is None:
            return
        if origin:
            self.journal.operator(origin, 'відключити робота (нейтраль, без роззброєння)')
        self.controller.disconnect_robot()
        self._question_closed()
        self.update_buttons()

    def readiness(self, origin):
        panel = self.page.readiness_panel
        panel.show()
        if self.controller.connected:
            self.controller.send('readiness')
        else:
            panel.verdict.setText('робот не підключений')
            if origin == SOURCE_KEYBOARD:
                self.journal.operator(origin, 'G → готовність (робот не підключений)')

    def _redetect(self):
        """The robot never answered: stop trying with the saved connection, detect it again (Робот → Профіль)."""
        self.journal.operator(SOURCE_SCREEN, 'визначити підключення знову')
        if self.controller.client is not None:
            self.disconnect()
        if self.pages is not None:
            self.pages.redetect()
        else:
            self.page.show_robot_step(view.STEP_PROFILE)

    def _record_toggled(self, on):
        if not self.controller.send('record', on=on):
            blocked = self.page.record_ride_button.blockSignals(True)
            self.page.record_ride_button.setChecked(False)
            self.page.record_ride_button.blockSignals(blocked)
            return
        self.journal.operator(SOURCE_SCREEN, 'запис поїздки {}'.format('почати' if on else 'зупинити'))

    def _function(self, name, share):
        self.controller.send('aux', name=name, share=share, source=SOURCE_SCREEN)

    def update_buttons(self):
        page = self.page
        connected = self.controller.client is not None
        if self.list is not None and self.list.profile != self.window.ip_profile:
            self.close_list()                # another profile was chosen
        page.connect_robot_button.setEnabled(not connected and bool(self.window.ip_profile))
        page.disconnect_robot_button.setEnabled(connected)
        page.record_ride_button.setEnabled(connected)
        page.redetect_button.setVisible(view.needs_redetect(self.status))
        if not connected:
            page.functions_bar.set_rows([])

    # -- the process' events ------------------------------------------------------------------------------------
    def _status(self, status):
        self.status = status
        bar = self.page.top_bar
        video = getattr(self.window, 'video_record', None)          # built after this one
        chips = view.robot_chips(status, video.time_text() if video is not None else '')
        for name, label in (('link', bar.link_chip), ('remote', bar.remote_chip), ('arm', bar.arm_chip),
                            ('battery', bar.battery_chip), ('record', bar.record_chip)):
            text, state = chips[name]
            set_chip(label, text, state)
            if name in ('battery', 'record'):
                label.setVisible(bool(text))
        self.hud.set_status(status)
        recording = bool(status and status.get('recording'))
        if self.page.record_ride_button.isChecked() != recording and status is not None:
            blocked = self.page.record_ride_button.blockSignals(True)
            self.page.record_ride_button.setChecked(recording)
            self.page.record_ride_button.blockSignals(blocked)
        if status is not None:
            self.page.functions_bar.set_rows(status.get('aux_rows') or [])
            self._watch_silence(status)
        self.update_buttons()

    def _question(self, event):
        self._question_closed()
        dialog = QuestionDialog(event, self.window)
        dialog.answered.connect(lambda prompt, text: self._answered(prompt, text))
        self.dialog = dialog
        dialog.show()
        dialog.raise_()

    def _answered(self, prompt, text):
        self.journal.operator(SOURCE_SCREEN, 'відповідь: {}'.format('так' if text == 'так' else text or 'скасувати'))
        self.controller.send('answer', prompt=prompt, text=text)
        self.dialog = None

    def _question_closed(self):
        dialog, self.dialog = self.dialog, None
        if dialog is not None:
            dialog.dismiss()

    def _readiness(self, event):
        panel = self.page.readiness_panel
        panel.set_lines(event.get('lines') or [])
        panel.show()

    def _exited(self, code, summary):
        self._question_closed()
        if self.silent is not None:
            self.silent.set_searching(False)
        self.update_buttons()

    def _process_gone(self):
        """The robot process has ended by itself: its port is free now."""
        if self.controller.gave_up == 'several' and not self.maybe_armed:
            self.controller.gave_up = None
            self.show_robots(typed_s=SEVERAL_S, several=True)
        self.update_buttons()

    # -- HUD ----------------------------------------------------------------------------------------------------
    def _load_hud(self):
        store = self.window.settings_store
        out = {}
        for key, name in HUD_KEYS.items():
            value = store.value(name, HUD_DEFAULTS[key])
            if key == 'visible':
                value = value if isinstance(value, bool) else str(value).lower() in ('true', '1')
            elif key == 'opacity':
                try:
                    value = min(1.0, max(0.1, float(value)))
                except (TypeError, ValueError):
                    value = HUD_DEFAULTS[key]
            out[key] = value
        return out

    def _hud_changed(self, key, value):
        self.hud_settings[key] = value
        self.window.settings_store.setValue(HUD_KEYS[key], value)
        self.hud.set_style(self.hud_settings['size'], self.hud_settings['opacity'])
        self.hud.setVisible(bool(self.hud_settings['visible']))

    def attach_hud(self):
        """Over the main camera's tile (it may change: «Зробити основною», another profile)."""
        view_ = self.page.cameras_view
        tile = view_.tiles.get(view_.main)
        host = tile.canvas if tile is not None else None
        if host is not None and host.isAncestorOf(self.window.canvas):
            host = self.window.canvas          # the detector camera: over its picture, not its hint lines
        self.hud.attach(host)
        self.hud.setVisible(bool(self.hud_settings['visible']))   # shown only while over a tile (RobotHud)
