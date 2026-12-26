"""S10 U6: the catalog of the program's actions (Appendix A §5) and what each does in the window.

    catalog = ActionCatalog(window)
    catalog.entries()          # [(id, group, title), ...]: fixed ones, one per camera, one per robot function, macros
    catalog.run('detector.toggle', 'Клавіша F2')        # the result text, journaled «Клавіша F2 → детекція увімк»
    catalog.run('aux:лампа:on', 'Пульт B3', phase='end')  # hold: 'start' on press, 'end' on release

Never in the catalog: throttle, steering, ARM, the robot's parameters (an action cannot move the robot or change how
it stops). Robot actions go to the control process as the screen's own buttons do. A macro runs its steps in order with
their pauses (a QTimer chain, the window stays live); STOP cancels a running macro.
"""
import logging
import time
from pathlib import Path

from PySide6.QtCore import QObject, QTimer

from ui import detection_state, strings as S
from ui.bindings import Macro, macros_from_json
from ui.journal_model import INFO, OPERATOR, WARNING

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent
SMOOTHING_LEVELS = (('0', 'вимк'), ('1', 'середнє'), ('2', 'сильне'))
G_VIDEO, G_DETECTOR, G_RECORD, G_ROBOT, G_MACRO, G_SCRIPT = 'Відео', 'Детектор', 'Запис', 'Робот', 'Макроси', 'Скрипти'
FIXED = (
    ('video.main_stream', G_VIDEO, 'основна камера: HD ↔ SD'),
    ('video.swap', G_VIDEO, 'поміняти камери (наступна стає основною)'),
    ('video.pause_extras', G_VIDEO, 'пауза додаткових камер'),
    ('video.reconnect', G_VIDEO, 'перепідключити відео'),
    ('video.hud', G_VIDEO, 'HUD: показати / сховати'),
    ('view.driving', G_VIDEO, 'режим їзди: увімк / вимк'),
    ('detector.on', G_DETECTOR, 'детекція увімк'),
    ('detector.off', G_DETECTOR, 'детекція вимк'),
    ('detector.toggle', G_DETECTOR, 'детекція увімк / вимк'),
    ('detector.preset_day', G_DETECTOR, 'пресет «день»'),
    ('detector.preset_night', G_DETECTOR, 'пресет «ніч»'),
    ('detector.zones', G_DETECTOR, 'зони: показати / сховати'),
    ('detector.confirm', G_DETECTOR, 'підтвердити зміну (вимкнути звук тривоги)'),
    ('detector.mute', G_DETECTOR, 'звук тривоги вимк / увімк'),
    ('record.ride', G_RECORD, 'запис поїздки старт / стоп'),
    ('record.video', G_RECORD, 'запис відео старт / стоп'),
    ('record.screenshot', G_RECORD, 'знімок основної камери'),
    ('record.sample', G_RECORD, 'записати приклад для розбору (що бачив детектор)'),
    ('robot.stop', G_ROBOT, 'СТОП'),
    ('robot.readiness', G_ROBOT, 'готовність'),
    ('robot.reverse', G_ROBOT, 'реверс увімк / вимк'),
    ('script.python', G_SCRIPT, 'скрипт Python (буде пізніше)'),
) + tuple(('robot.smoothing:' + level, G_ROBOT, 'згладжування: ' + text) for level, text in SMOOTHING_LEVELS)
UNAVAILABLE = {'script.python': 'скрипти Python — пізніше'}


class ActionCatalog(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.journal = window.journal
        self.screenshot_dir = ROOT / 'screenshots' / 'manual'
        self._macro_timer = QTimer(self)
        self._macro_timer.setSingleShot(True)
        self._macro_timer.timeout.connect(self._macro_step)
        self._macro = None               # (name, source, remaining steps)

    # -- the list ----------------------------------------------------------------------------------------------
    def cameras(self):
        return [c.name for c in self.window.cameras.setup.cameras]

    def functions(self):
        status = self.window.robot_ui.status or {}
        return [row.get('name') for row in status.get('aux_rows') or [] if row.get('name')]

    def macros(self):
        profile = self.window.ip_profile
        if not profile:
            return ()
        from robot.robot_profiles import ProfileStore
        try:
            return macros_from_json(ProfileStore().get(profile).macros)
        except (KeyError, ValueError) as error:
            log.warning('macros of %s not read: %s', profile, error)
            return ()

    def entries(self, with_macros=True):
        out = list(FIXED)
        for name in self.cameras():
            out.append(('camera.stream:' + name, G_VIDEO, 'камера {}: HD ↔ SD'.format(name)))
            out.append(('camera.main:' + name, G_VIDEO, 'камера {} — основна'.format(name)))
        for name in self.functions():
            for state, text in (('toggle', 'перемкнути'), ('on', 'увімк'), ('off', 'вимк')):
                out.append(('aux:{}:{}'.format(name, state), G_ROBOT, 'функція «{}»: {}'.format(name, text)))
        if with_macros:
            out += [('macro:' + m.name, G_MACRO, 'макрос «{}»'.format(m.name)) for m in self.macros()]
        return out

    def title(self, action):
        for entry, _group, title in self.entries():
            if entry == action:
                return title
        if action.startswith('aux:'):                       # a function of a robot not connected now
            name, _sep, state = action[4:].rpartition(':')
            return 'функція «{}»: {}'.format(name, state)
        return action

    # -- doing ---------------------------------------------------------------------------------------------------
    def run(self, action, source, phase='press'):
        """Do the action (phase 'start' / 'end' of a hold; only functions use 'end'); journal «source → result».
        Returns the result text, or None when it was not done."""
        try:
            result = self._do(action, source, phase)
        except Exception as error:          # an action must never break the window; say why
            log.error('action %s failed: %s', action, error)
            self.journal.add(WARNING, 'дії', '{} → {}: помилка: {}'.format(source, action, error))
            return None
        if result is None:
            return None
        ok, text = result
        if ok:
            self.journal.add(INFO, OPERATOR, '{} → {}'.format(source, text))   # «Клавіша F2 → детекція увімк»
        else:
            self.journal.add(WARNING, 'дії', '{} → {}: {}'.format(source, self.title(action), text))
        return text if ok else None

    def _do(self, action, source, phase):
        w = self.window
        page = w.ip_page
        robot = w.robot_ui
        if phase == 'end' and not action.startswith('aux:'):
            return None
        if action in UNAVAILABLE:
            return False, UNAVAILABLE[action]
        if action == 'robot.stop':
            w.actions.stop(source.split(' ', 1)[0], source)
            return None                                  # STOP journals itself
        if action == 'view.driving':
            if not w.driving.toggle(source):
                return False, 'режим їзди працює лише у вікні IP-камер'
            return True, 'режим їзди {}'.format('увімк' if w.driving.active else 'вимк')
        if action == 'robot.readiness':
            robot.readiness(source)
            return True, 'готовність'
        if action.startswith('robot.') or action.startswith('aux:'):
            if not robot.controller.connected:
                return False, 'робот не підключений'
            if action == 'robot.reverse':
                on = not bool((robot.status or {}).get('reverse'))
                robot.controller.send('reverse', on=on, source=source)
                return True, 'реверс {}'.format('увімк' if on else 'вимк')
            if action.startswith('robot.smoothing:'):
                level = int(action.rpartition(':')[2])
                robot.controller.send('smoothing', level=level, source=source)
                return True, 'згладжування {}'.format(dict(SMOOTHING_LEVELS)[str(level)])
            name, _sep, state = action[4:].rpartition(':')
            if name not in self.functions():
                return False, 'у робота немає функції «{}»'.format(name)
            share = self._aux_share(name, state, phase)
            robot.controller.send('aux', name=name, share=share, source=source)
            return True, '{} {}'.format(name, 'увімк' if share else 'вимк')
        if action == 'video.main_stream':
            name = page.cameras_view.main
            if not name:
                return False, 'камер немає'
            w._camera_menu_stream(name)
            return True, 'камера {}: {}'.format(name, self._stream_of(name))
        if action.startswith('camera.stream:'):
            name = action.split(':', 1)[1]
            if name not in self.cameras():
                return False, 'камери {} немає'.format(name)
            w._camera_menu_stream(name)
            return True, 'камера {}: {}'.format(name, self._stream_of(name))
        if action.startswith('camera.main:') or action == 'video.swap':
            names = self.cameras()
            if action == 'video.swap':
                # The profile moves the main camera to the front. Tile order stays stable.
                names = list(page.cameras_view.tiles)
                if len(names) < 2:
                    return False, 'потрібні дві камери'
                current = page.cameras_view.main
                name = names[(names.index(current) + 1) % len(names)] if current in names else names[0]
            else:
                name = action.split(':', 1)[1]
                if name not in names:
                    return False, 'камери {} немає'.format(name)
            w._camera_menu_main(name, from_catalog=True)
            if page.cameras_view.main != name:
                return False, 'не вдалося вибрати камеру {}'.format(name)
            return True, 'основна камера: {}'.format(name)
        if action == 'video.pause_extras':
            page.pause_extras_box.toggle()
            return True, 'пауза додаткових камер {}'.format('увімк' if page.pause_extras_box.isChecked() else 'вимк')
        if action == 'video.reconnect':
            w._disconnect_cameras()
            w._connect_cameras()
            return True, 'відео перепідключено'
        if action == 'video.hud':
            visible = not bool(robot.hud_settings['visible'])
            robot._hud_changed('visible', visible)
            return True, 'HUD {}'.format('показано' if visible else 'сховано')
        if action in ('detector.on', 'detector.off', 'detector.toggle'):
            return self._detection(action)
        if action in ('detector.preset_day', 'detector.preset_night'):
            return self._preset('day' if action.endswith('day') else 'night')
        if action == 'detector.zones':
            w._toggle_show_masks()
            return True, 'зони {}'.format('показано' if w.canvas.show_regions else 'сховано')
        if action == 'detector.confirm':
            w._confirm_change()
            return True, 'зміну підтверджено'
        if action == 'detector.mute':
            muted = not bool(w.settings_values.get('alarm_muted', False))
            w._setting_changed('alarm_muted', muted)
            return True, 'звук тривоги {}'.format('вимк' if muted else 'увімк')
        if action == 'record.sample':
            return w._save_sample()
        if action == 'record.ride':
            button = page.record_ride_button
            if not button.isEnabled():
                return False, 'робот не підключений'
            button.toggle()
            return True, 'запис поїздки {}'.format('старт' if button.isChecked() else 'стоп')
        if action == 'record.video':
            return w.video_record.toggle(source)
        if action == 'record.screenshot':
            return self._screenshot()
        if action.startswith('macro:'):
            return self._start_macro(action[6:], source)
        return False, 'невідома дія'

    def _aux_share(self, name, state, phase):
        """A hold binding: on while held (start 1, end 0); a press: on / off / the opposite of its state now."""
        if phase == 'end':
            return 0.0
        if phase == 'start':
            return 0.0 if state == 'off' else 1.0
        if state in ('on', 'off'):
            return 1.0 if state == 'on' else 0.0
        rows = {row.get('name'): row for row in (self.window.robot_ui.status or {}).get('aux_rows') or []}
        current = str(rows.get(name, {}).get('state', '')).lower()
        return 0.0 if current in ('on', 'увімк') or current.startswith('рівень') else 1.0

    def _stream_of(self, name):
        camera = self.window.cameras.setup.get(name)
        return (camera.url_role if camera is not None else '?').upper()

    def _detection(self, action):
        w = self.window
        running = w.worker is not None and w.worker.isRunning()
        if not running:
            return False, 'відео не підключене'
        on = w.detection_state.shown != detection_state.OFF
        want = {'detector.on': True, 'detector.off': False}.get(action, not on)
        if want and not on:
            w._start_detection()
        elif not want and on:
            w._disable_detection()
        return True, 'детекція {}'.format('увімк' if want else 'вимк')

    def _preset(self, when):
        w = self.window
        name = '{}_{}'.format(w.selected_algorithm, when)
        index = w.preset_combo.findData(name)
        if index < 0:
            return False, 'для алгоритму {} пресету «{}» немає'.format(w.selected_algorithm, when)
        w.preset_combo.setCurrentIndex(index)
        w._reset_to_optimal()
        return True, 'пресет {}'.format(w.preset_combo.currentText())

    def _screenshot(self):
        canvas = self.window.canvas
        image = canvas.grab()
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        path = self.screenshot_dir / time.strftime('manual_%Y%m%d_%H%M%S.png')
        if not image.save(str(path)):
            return False, 'знімок не збережено: {}'.format(path)
        return True, 'знімок {}'.format(path.name)

    # -- macros --------------------------------------------------------------------------------------------------
    def _start_macro(self, name, source):
        macro = next((m for m in self.macros() if m.name == name), None)
        if macro is None:
            return False, 'макросу «{}» немає в профілі'.format(name)
        if self._macro is not None:
            return False, 'макрос «{}» ще виконується'.format(self._macro[0])
        self._macro = (macro.name, source, list(macro.steps))
        self._macro_step()
        return True, 'макрос «{}» ({} кроків)'.format(macro.name, len(macro.steps))

    def _macro_step(self):
        if self._macro is None:
            return
        name, source, steps = self._macro
        if not steps:
            self._macro = None
            return
        action, pause = steps.pop(0)
        self.run(action, '{} (макрос {})'.format(source, name), phase='press')
        if steps:
            self._macro_timer.start(int(float(pause) * 1000))
        else:
            self._macro = None

    def cancel_macro(self, *_args):
        """STOP: a running macro stops at once (the robot's STOP is the controller's)."""
        if self._macro is None:
            return False
        name = self._macro[0]
        self._macro = None
        self._macro_timer.stop()
        self.journal.add(WARNING, 'дії', 'макрос «{}» зупинено (СТОП)'.format(name))
        return False

    @property
    def macro_running(self):
        return self._macro is not None


__all__ = ['ActionCatalog', 'Macro', 'FIXED', 'UNAVAILABLE']
