"""S10 U4: the robot part of the window in its own process (the user's decision: pybgs SuBSENSE holds the GIL for a
whole frame, so a control loop in the window's process fell to 2.2 Hz with 1.2 s gaps; alone it keeps 25 Hz).

    python -m robot.teleop_process <the console teleop's arguments>      # the window starts it (ui.robot_client)

It is the console teleop (tools.teleop.TeleopTool: the same joystick, link, telemetry, journal, Teleop, questions,
readiness, stand test, P, records), with the console swapped for a JSON-lines channel:

  stdout (one JSON object per line) -> the window:
    {"ev": "status", ...}            5 times a second: status_dict()
    {"ev": "camera_swap", "source"}  one per mapped press, independent of ARM
    {"ev": "journal", "level", "source", "text", "time"}
    {"ev": "line", "text"}           a console line that is not a journal entry («пульт підключено», results)
    {"ev": "question", "prompt", "lines", "label", "yes_no", "hold", "yes" (the button's text)} / {"ev": "question_closed", "result"}
    {"ev": "readiness", "lines": [[mark, name, text], ...], "reason": "connect" / "first_arm" / "asked"}
    {"ev": "exit", "code", "summary": [...], "hint_code" (robot.link.HINTS: why the link gave up)}
  stdin <- the window: {"cmd": "stop", "source": "Екран: кнопка СТОП"}, {"cmd": "answer", "prompt", "text"},
    {"cmd": "readiness"}, {"cmd": "fix"} (P), {"cmd": "stand"} (S), {"cmd": "aux", "name", "share", "source"},
    {"cmd": "record", "on": true / false, "target": FILE|DIR}, {"cmd": "quit"}.

The end of stdin (the window closed or crashed) is a quit: neutral 3 times, no disarm (Teleop.close()). Anything
else this process prints goes to stderr: stdout carries the channel only. Addresses are masked as on the console.
"""
import collections
import json
import logging
import os
import sys
import threading
import time

from robot import privacy, readiness
from robot.control_input import CAMERA_SWAP, MAIN_FUNCTIONS, smoothing_level_text

log = logging.getLogger(__name__)
CHANNEL = None                      # the protocol stream (set by main)


def control_armed(status):
    """True when the sticks drive the robot: the autopilot is armed, or (RC override with a software ARM: the
    autopilot stays disarmed) the operator's ARM allowed control (S10 U10: both are «ARM» on the screen)."""
    if status.get('armed') is True:
        return True
    return status.get('software_armed') is True        # accepted, not just «no DISARM yet» (Teleop starts so)


def why_not_moving(status, link_state, joystick_connected):
    """S10 U4: one line for the HUD: why the robot does not move now, '' when nothing stops it (pure)."""
    if link_state not in ('CONNECTED', 'DEGRADED'):
        return 'немає зв’язку з роботом'
    if status.get('board'):                      # S17: another board than last time, or not checked yet
        return 'ARM заборонено: ' + status['board']
    if not status.get('sending'):
        return status.get('not_sending') or 'керування не надсилається'
    if status.get('output_note'):
        return 'нейтраль: ' + status['output_note']
    if status.get('robot_blocked'):
        return status['robot_blocked']
    if status.get('arm_refused'):
        return 'ARM заборонено: ' + status['arm_refused']
    if not joystick_connected:
        return 'пульт не підключено'
    if status.get('armed') is False and not control_armed(status):
        return 'не озброєно: перемикач ARM (SF) → ARM'
    return ''


HAT_DIRECTIONS = (('up', 1), ('right', 2), ('down', 4), ('left', 8))


def joy_pressed(state):
    """{'B0', 'H0 up', ...}: the buttons and hat directions held (names as robot.control_input.Source.short)."""
    pressed = {'B{}'.format(i) for i, down in enumerate(state.buttons) if down}
    for i, bits in enumerate(state.hats):
        pressed.update('H{} {}'.format(i, name) for name, bit in HAT_DIRECTIONS if bits & bit)
    return pressed


def joy_used(mapping):
    """{'B5': 'arm', 'A3': 'throttle', ...}: the remote's controls the joystick mapping gives a function (S10 U6:
    an action binding warns on them; the arm control is refused)."""
    if mapping is None:
        return {}
    out = {}
    for key in (*MAIN_FUNCTIONS, *mapping.aux_names()):
        entry = mapping.entry(key)
        if entry is not None:
            out[entry.source.short()] = key
    return out


def _masked(value):
    if isinstance(value, str):
        return privacy.mask(value)
    if isinstance(value, list):
        return [_masked(v) for v in value]
    return value


def _num(value, digits=1):
    return None if value is None else round(float(value), digits)


class EventConsole:
    """tools.teleop.Console's interface, written as channel events."""

    def __init__(self, tool, emit):
        self.tool = tool
        self.emit = emit
        self.show = False
        self.in_place = False
        self._asking = False

    def line(self, text):
        self.emit({'ev': 'line', 'text': privacy.mask(str(text))})

    def block(self, _lines):
        while self.tool.camera_swaps:
            self.emit({'ev': 'camera_swap', 'source': privacy.mask(self.tool.camera_swaps.popleft())})
        self.emit(self.tool.status_dict())

    def ask_open(self, lines, label):
        self._asking = True
        prompt, own, hold, yes = self.tool._asking
        self.emit({'ev': 'question', 'prompt': prompt, 'lines': [privacy.mask(x) for x in own],
                   'label': label, 'yes_no': label == self.tool.YES_NO_LABEL, 'hold': hold, 'yes': yes})

    def ask_typed(self, _typed):
        pass

    def ask_close(self, result=None):
        if not self._asking:
            return
        self._asking = False
        self.emit({'ev': 'question_closed', 'result': privacy.mask(result) if result else None})

    @property
    def asking(self):
        return self._asking


def _tool_class():
    from robot import link_loss_audit
    from tools.teleop import TeleopTool

    class ProcessTeleop(TeleopTool):
        YES_NO_LABEL = link_loss_audit.PROMPT_LABEL

        def __init__(self, args, emit, joystick_factory=None, **kwargs):
            self._asking = (None, [], True, None)
            super().__init__(args, write=lambda _text: None, keys=lambda: None, joystick_factory=joystick_factory,
                             in_place=False, **kwargs)
            self.emit = emit
            self.console = EventConsole(self, emit)
            # Never wait for stdout on the control thread.
            self.camera_swaps = collections.deque()
            self.teleop.on_camera_swap = self.camera_swaps.append
            self.lock_who = 'Frameguard'
            self.ask_foreign = True
            self._record_stop = None
            self._record_thread = None
            self._readiness_reason = 'asked'
            self._started = time.perf_counter()
            self._pressed = None                         # S10 U6: the buttons / hat directions held, for 'joy'
            self.poller.subscribe('state', self._joy_state)
            self.poller.subscribe('disconnected', lambda *_a: self._joy_released())

        # -- S10 U6: the remote's buttons for the window's action bindings ------------------------------------------
        def _joy_state(self, state):
            """Poll thread: each press / release of a button or a hat direction as {'ev': 'joy', 'control': 'B5',
            'down': True}. The first read after a connect only records (a button held then is no press)."""
            pressed = joy_pressed(state)
            before, self._pressed = self._pressed, pressed
            if before is None:
                return
            new = pressed - before
            mapping = self.mapper.mapping
            swap = mapping.switch(CAMERA_SWAP) if mapping else None
            mapped = swap.source.short() if swap else None
            for control in sorted(new):
                # TX12 SA can report two buttons in the same sample. Keep unrelated bindings.
                mirror = {control, mapped} == {'B0', 'B4'} and mapped in pressed
                self.emit({'ev': 'joy', 'control': control, 'down': True,
                           'camera_swap': control == mapped or mirror})
            for control in sorted(before - pressed):
                self.emit({'ev': 'joy', 'control': control, 'down': False})

        def _joy_released(self):
            before, self._pressed = self._pressed, None
            for control in sorted(before or ()):
                self.emit({'ev': 'joy', 'control': control, 'down': False})

        # -- the journal and the questions as events ----------------------------------------------------------
        def _on_entry(self, entry):
            if entry.text.startswith(readiness.TITLE):
                return
            self.emit({'ev': 'journal', 'level': entry.level, 'source': entry.source,
                       'text': privacy.mask(entry.text + (' | ' + ' | '.join(entry.related) if entry.related else '')),
                       'time': entry.time.strftime('%H:%M:%S.%f')[:-3]})

        def answer(self, prompt, text):
            """The window's dialog: «Так» -> 'так', «Скасувати» -> ''; False when that question is no longer open."""
            with self._lock:
                line = self._line
                if line is None or line[0] != prompt:
                    return False
                self._close_locked()
            threading.Thread(target=self._answer, args=(line[1], text or ''), name='teleop-answer',
                             daemon=True).start()
            return True

        def show_readiness(self, journal=False):
            lines = super().show_readiness(journal)
            reason = 'asked' if self._readiness_reason is None else self._readiness_reason
            self.emit({'ev': 'readiness', 'reason': reason,
                       'lines': [[x.mark, x.name, privacy.mask(x.text)] for x in lines]})
            return lines

        def _readiness_tick(self):
            self._readiness_reason = 'first_arm' if self._ready_shown else 'connect'
            try:
                super()._readiness_tick()
            finally:
                self._readiness_reason = None

        # -- the window's commands ------------------------------------------------------------------------------
        def command(self, cmd):
            kind = cmd.get('cmd')
            if kind == 'stop':
                self.mapper.software_stop(source=cmd.get('source') or 'Екран: СТОП')
                with self._lock:
                    stand = self._stand
                if stand is not None:
                    stand.abort()
            elif kind == 'answer':
                self.answer(cmd.get('prompt'), cmd.get('text'))
            elif kind == 'readiness':
                self._readiness_reason = 'asked'
                try:
                    self.show_readiness()
                finally:
                    self._readiness_reason = None
            elif kind == 'fix':
                self._fix_key()
            elif kind == 'stand':
                self._stand_key()
            elif kind == 'aux':
                self.teleop.aux.set(cmd['name'], float(cmd.get('share', 0.0)), source=cmd.get('source') or 'Екран')
            elif kind == 'reverse':                     # S10 U6: an action of the window
                self.mapper.screen_reverse(bool(cmd.get('on')), cmd.get('source') or 'Екран')
            elif kind == 'smoothing':
                if not self.mapper.screen_smoothing(int(cmd.get('level', 0)), cmd.get('source') or 'Екран'):
                    self.console.line('згладжування задає повзунок пульта: рівень з вікна не застосовано')
            elif kind == 'record':
                self.set_record(bool(cmd.get('on')), cmd.get('target') or '')
            elif kind == 'quit':
                self._quit.set()
            else:
                self.console.line('невідома команда вікна: {}'.format(kind))

        def set_record(self, on, target=''):
            """«Запис поїздки»: the console's --record CSV (target: as --record FILE|DIR; '' = logs/robot), started /
            stopped during the run."""
            if on and self._record_thread is None:
                self._record_stop = threading.Event()
                self._record_thread = threading.Thread(target=self._record, args=(target, self._record_stop),
                                                       name='teleop-record', daemon=True)
                self._record_thread.start()
            elif not on and self._record_thread is not None:
                self._record_stop.set()           # the CSV thread ends by itself: a STOP right after is never held
                self._record_thread = None
                self.console.line('запис поїздки зупинено: {}'.format(self.record_path))

        # -- the status for the window --------------------------------------------------------------------------
        def status_dict(self):
            s = self.link.status()
            t = self.telemetry.snapshot()
            tp = self.teleop.status()
            js = self.mapper.snapshot()
            state = s.state.value
            out = {
                'ev': 'status', 'profile': getattr(self.args, 'profile', None),
                'link': state, 'rtt_ms': _num(s.rtt_last_s * 1000 if s.rtt_last_s is not None else None, 0),
                'loss': _num(s.loss_window, 3), 'silence_s': _num(s.rx_silence_s),
                'quality': tp.link_quality, 'quality_text': tp.link_quality_text, 'flaps': self.journal.flap_count(),
                'connected_ever': self.was_connected,
                'since_start_s': _num(time.perf_counter() - self._started),
                'armed': tp.armed, 'armed_stale': tp.armed_stale, 'mode': tp.mode, 'mode_stale': tp.mode_stale,
                'battery_v': _num(t.battery_voltage.value, 2) if t.battery_voltage.known else None,
                'battery_pct': _num(t.battery_remaining.value, 0) if t.battery_remaining.known else None,
                'battery_level': tp.battery_level, 'battery_warning': tp.battery_warning,
                'joystick': js.connected, 'joystick_name': js.device,
                'throttle': _num(tp.throttle_in, 3), 'steering': _num(tp.steering_in, 3),
                'reverse': tp.reverse, 'reverse_pending': tp.reverse_pending,
                'smoothing': (smoothing_level_text(tp.smoothing_level, tp.expo or 0.0) if tp.smoothing_level is not None
                              else '{:.0f} %'.format(tp.smoothing * 100) if tp.smoothing is not None else None),
                'unverified': tp.unverified, 'sending': tp.sending, 'not_sending': tp.not_sending,
                'output_note': tp.output_note, 'robot_blocked': tp.robot_blocked, 'arm_refused': tp.arm_refused,
                'method': tp.control_method, 'software_arm': tp.software_arm,
                'board': self.board.refused(time.perf_counter()),
                'neutral_until_arm': tp.neutral_until_arm, 'software_armed': tp.software_armed,
                'rate_hz': _num(tp.rate_hz),
                'p95_ms': _num(tp.interval_p95_s * 1000 if tp.interval_p95_s is not None else None, 0),
                # S10 U10: the send period of the last 10 s, as p50 / max too (the load measurement)
                'p50_ms': _num(tp.interval_p50_s * 1000 if tp.interval_p50_s is not None else None, 1),
                'max_ms': _num(tp.interval_max_s * 1000 if tp.interval_max_s is not None else None, 1),
                'motor_delay': self.motor_delay.summary().text().split(': ', 1)[-1],
                'aux': tp.aux, 'aux_rows': [dict(vars(r)) for r in self.teleop.aux.rows()],
                'recording': self.record_path if self._record_thread is not None else None,
                'journal_path': self.journal.file_path,
            }
            out.update(self._details(s, t))
            out['deferred'] = tp.deferred
            out['why'] = why_not_moving(out, state, js.connected) or (tp.deferred or '')   # S12 B3: visible
            return {k: _masked(v) if k not in ('ev', 'link', 'aux_rows') else v for k, v in out.items()}

        def _details(self, s, t):
            """S10 U5: what the Робот pages show live (Зв'язок, Безпека обриву, Схема коліс)."""
            with self._lock:
                audit, config = self._audit, self._config
            plan = self.teleop._plan_now()
            mapping = plan.mapping if plan is not None else None
            watch = getattr(self, 'tailscale', None)
            path = watch.path() if watch is not None else None
            return {
                'hb_age_s': _num(s.heartbeat_age_s), 'loss_total': _num(s.loss_total, 3),
                'rtt_p95_ms': _num(s.rtt_p95_s * 1000 if s.rtt_p95_s is not None else None, 0),
                'rx_per_s': _num(s.rx_msgs_per_s), 'connects': s.connects, 'hint': s.hint, 'hint_code': s.hint_code,
                'bad_data': s.bad_data, 'others': [str(o) for o in s.other_sources][:5],
                'foreign': ['sysid {} ({})'.format(sysid, kind) for sysid, _c, kind in
                            self.link.foreign_controllers(readiness.FOREIGN_RECENT_S)],
                'tunnel': path.journal_text() if path is not None else None,
                'speed': _num(t.ground_speed.value, 2) if t.ground_speed.known else None,
                'heading': _num(t.heading.value, 0) if t.heading.known else None,
                'audit_level': audit.level if audit is not None else None,
                'audit_text': audit.text if audit is not None else None,
                'audit_receiver': audit.receiver_text if audit is not None else None,
                'audit_fix': bool(audit.fix) if audit is not None else False,
                'mapping': mapping.describe() if mapping is not None else None,
                'mapping_origin': mapping.origin() if mapping is not None else None,
                'mapping_verified': bool(mapping.verified) if mapping is not None else None,
                'plan_why': plan.why if plan is not None else None,
                'robot_key': config.key if config is not None else None,
                'joy_used': joy_used(self.mapper.mapping),
                'question': self._line[0] if self._line is not None else None,
                'stand': self._stand is not None,
            }

    return ProcessTeleop


def make_tool(args, emit, joystick_factory=None, **kwargs):
    return _tool_class()(args, emit, joystick_factory=joystick_factory, **kwargs)


class Channel:
    """One JSON object per line, thread-safe; a closed pipe (the window gone) stops writing quietly."""

    def __init__(self, stream):
        self.stream = stream
        self._lock = threading.Lock()
        self.broken = False

    def __call__(self, event):
        text = json.dumps(event, ensure_ascii=False, default=str)
        with self._lock:
            if self.broken:
                return
            try:
                self.stream.write(text + '\n')
                self.stream.flush()
            except (OSError, ValueError):
                self.broken = True


def read_commands(tool, stream):
    """The window's commands until the end of stdin, which quits (the window closed or crashed)."""
    try:
        for raw in stream:
            raw = raw.strip()
            if not raw:
                continue
            try:
                cmd = json.loads(raw)
            except ValueError:
                tool.console.line('незрозуміла команда вікна')
                continue
            try:
                tool.command(cmd)
            except Exception as error:              # a bad command never stops the keys (STOP!)
                tool.console.line('команда вікна {} не виконана: {}'.format(cmd.get('cmd'), error))
    finally:
        tool.command({'cmd': 'quit'})


def main(argv=None):
    from tools.robot_deps import require_pymavlink, require_sdl2
    channel_stream = os.fdopen(os.dup(sys.stdout.fileno()), 'w', encoding='utf-8', newline='\n')
    sys.stdout = sys.stderr                     # stray prints never break the channel
    emit = Channel(channel_stream)
    try:
        require_pymavlink()
        require_sdl2()
    except SystemExit as exc:
        emit({'ev': 'exit', 'code': 6, 'summary': ['немає пакета: {}'.format(exc)]})
        return 6
    from tools import teleop
    handler = privacy.MaskedHandler(write=lambda text: emit({'ev': 'line', 'text': text}))
    logging.getLogger('robot').addHandler(handler)
    logging.getLogger('robot').propagate = False
    try:
        args = teleop.parse_args(argv)
    except SystemExit as exc:
        emit({'ev': 'exit', 'code': 6 if exc.code else 0, 'summary': ['неправильні параметри керування']})
        return 6
    test_joystick = os.environ.get('FRAMEGUARD_TEST_JOYSTICK_FILE')        # S10 U10: end-to-end tests only
    factory = None
    if test_joystick:
        from robot.joystick import FileJoystickSource
        factory = lambda: FileJoystickSource(test_joystick)  # noqa: E731
        emit({'ev': 'line', 'text': 'пульт: тестовий файл (FRAMEGUARD_TEST_JOYSTICK_FILE)'})
    tool = make_tool(args, emit, joystick_factory=factory)
    threading.Thread(target=read_commands, args=(tool, sys.stdin), name='window-commands', daemon=True).start()
    summary = collections.deque(maxlen=12)       # the last console lines: the exit summary for the window
    tool.console.line = (lambda original: lambda text: (summary.append(text), original(text)))(tool.console.line)
    code = tool.run()
    link = getattr(tool, 'link', None)
    emit({'ev': 'exit', 'code': code, 'summary': [privacy.mask(x) for x in summary],
          'hint_code': link.status().hint_code if link is not None else None})
    return code


if __name__ == '__main__':
    privacy.install_masked_errors()
    sys.exit(main())
