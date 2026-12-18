"""User functions in teleop (S8.4): the radio's controls (robot.control_input) -> the robot's outputs
(robot.aux_outputs). Qt-free; the model a later UI reuses (S8.7: a «Функції» block, a click toggles).

    aux = AuxSender(link, journal, robot='robot2').start()
    aux.set_robot(config.key, AuxOutputStore().load(config.key))    # on every configuration read
    pwms = aux.update(control_input, armed)    # teleop send thread: {rc: pwm} to put into RC_CHANNELS_OVERRIDE
    aux.stop()                                 # STOP / DISARM: only stop_off outputs go off
    aux.set('лампа', 1.0, 'Екран')             # a software change (the UI), until the radio's control moves
    aux.status_text()                          # «лампа ON · сирена off (не перевірено)»

What is sent, per function (a name with an output on this robot):
- its state is the control's share (ControlInput.aux_values), or a software / startup / stop value until the control
  moves. Nothing is sent for a function until its control changed in this session, it has a `startup` state, or the
  same robot came back after a reconnect (its last state is sent again): connecting never changes a robot's lamp
  behind the operator's back, a reconnect restores what the operator set.
- rc outputs: the PWM goes in teleop's RC_CHANNELS_OVERRIDE every tick (rc_override robots: with the drive channels;
  MANUAL_CONTROL robots: a message with only the function channels, every other field «ignore»: UINT16_MAX on 1..8,
  0 on 9..18, so the rover's sticks and RC failsafe are not touched).
- servo / relay / command outputs: COMMAND_LONG on a change, on the 'teleop-aux' thread (never delays a stick
  command or an ARM), with the link's bounded retries (LinkSettings.command_attempts); a value that failed is not
  sent again until it changes or the robot reconnects. Analog values: at most ANALOG_RATE_HZ, and only a change above
  ANALOG_MIN_CHANGE of the range.
- when_disarmed False: nothing while teleop has not granted ARM.
- STOP / DISARM change nothing, except stop_off outputs: off until their control moves again.
- A control kind the output cannot follow (a slider on a relay) is not sent; journaled once.
Journal: the operator's change comes from ControlMapper (source «Пульт: SC»); here: each command result of a
discrete output (failures of analog ones), «не перевірено» once per function and robot per session, a control
bound on this PC but not on this robot once.
"""
import dataclasses
import threading
import time

from robot import aux_outputs as ao
from robot.control_input import BUILTIN_AUX
from robot.journal import INFO, WARNING
from robot.link import CommandTimeout, _RateLimitedLog, enum_name

ANALOG_RATE_HZ = 10.0
ANALOG_MIN_CHANGE = 0.01          # of the range
NOT_CONFIGURED = 'не налаштовано на цьому роботі'
UNVERIFIED = 'не перевірено'


def state_text(output, share):
    """«ON» / «off», «2/3», «40 %» (S8.4 status)."""
    if share is None:
        return '?'
    if output.analog:
        return '{:.0f} %'.format(share * 100)
    n = output.states()
    if n == 2:
        return 'ON' if output.index(share) else 'off'
    return '{}/{}'.format(output.index(share) + 1, n)


@dataclasses.dataclass(frozen=True)
class FunctionRow:
    """S8.7: one function as a UI «Функції» block shows it (a click: AuxSender.set(name, share))."""
    name: str
    output: str                   # «rc 9: 1100 / 1900 мкс», or NOT_CONFIGURED
    control: str                  # the radio's control («SC»), '' = none on this PC
    kind: str                     # toggle / hold / levels / analog (the control's), '' = no control
    state: str                    # «ON», «off», «2/3», «40 %», '?' = not sent yet
    verified: bool
    result: str                   # the robot's answer to the last command (servo / relay / command), None
    link_loss: str                # what the robot does with it when the link is lost (aux_outputs.link_loss)
    stop_off: bool


class AuxSender:
    def __init__(self, link, journal, robot=None, rate_hz=ANALOG_RATE_HZ):
        self.link = link
        self.journal = journal
        self.robot = robot or ao_placeholder()
        self.min_interval_s = 1.0 / rate_hz
        self._lock = threading.Condition()
        self._key = None
        self._params = {}
        self._outputs = {}
        self._controls = {}               # name -> (label, kind) of the last ControlInput (S8.7 rows)
        self._seen = {}                   # name -> the control's share when this robot was set (None = no control)
        self._active = set()              # functions that may be sent (changed / startup / reconnect)
        self._override = {}               # name -> (share, the control's share it was set at): until it moves
        self._shares = {}                 # name -> the share in effect (status)
        self._attempted = {}              # command outputs: name -> (value, share, time) last sent / tried
        self._results = {}                # name -> the last command result
        self._want = {}                   # name -> (value, share): commands waiting for the worker
        self._noted = set()               # (key, name, what) journaled once
        self._stopped = set()             # stop_off functions turned off by STOP / DISARM (sent even while disarmed)
        self._suspended = False           # a new connection: nothing until set_robot() (maybe another robot)
        self._errors = _RateLimitedLog('aux: ')
        self._stop = threading.Event()
        self._thread = None

    # -- lifecycle -------------------------------------------------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._run, name='teleop-aux', daemon=True)
        self._thread.start()
        return self

    def close(self, timeout=0.5):
        self._stop.set()
        with self._lock:
            self._lock.notify_all()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def set_robot(self, key, outputs, params=None):
        """This robot's outputs ({name: AuxOutput}). The same key again (a reconnect, a configuration re-read): the
        states set are sent again; another robot: nothing until a control moves (or `startup`)."""
        with self._lock:
            same = key == self._key
            self._suspended = False
            self._outputs = dict(outputs or {})
            self._params = dict(params or {})
            if same:
                for name in self._active:
                    self._attempted.pop(name, None)       # resend the state the operator set
                resent = sorted(n for n in self._active if n in self._outputs)
            else:
                self._key = key
                self._seen, self._active, self._override, self._stopped = {}, set(), {}, set()
                self._shares, self._attempted, self._results, self._want = {}, {}, {}, {}
                for name, output in self._outputs.items():
                    if output.startup is not None:
                        self._override[name] = (float(output.startup), _UNSET)
                        self._active.add(name)
                resent = []
            self._lock.notify_all()
        if resent:
            self.journal.add(INFO, 'teleop', 'Той самий робот (перепідключення або параметри прочитано знову): стани функцій надіслано знову '
                                             '({})'.format(', '.join(resent)))

    def suspend(self):
        """A new connection (review S8.4): maybe another robot at the same address; nothing is sent until set_robot()
        names it (the same key: the states are sent again)."""
        with self._lock:
            self._suspended = True
            self._want = {}

    # -- the send thread -------------------------------------------------------------------------------------------
    def update(self, c, armed, now=None):
        """{rc: pwm} of the rc outputs to send now; command outputs are queued. Never blocks on the link."""
        now = time.perf_counter() if now is None else now
        values = dict(getattr(c, 'aux_values', None) or {})
        kinds = dict(getattr(c, 'aux_kinds', None) or {})
        notes, pwms = [], {}
        labels = getattr(c, 'labels', None) or {}
        with self._lock:
            if self._suspended:
                return {}
            self._controls = {name: (labels.get(name, ''), kinds.get(name, '')) for name in values
                              if name not in BUILTIN_AUX}
            for name in values if self._key is not None else ():     # not before this robot's functions are read
                if name not in self._outputs and name not in BUILTIN_AUX:
                    notes.append((name, 'none', 'Функція {}: на пульті є, але {} (pixi run robot_aux {} add {} ...)'
                                  .format(name, NOT_CONFIGURED, self.robot, name)))
            for name, output in self._outputs.items():
                share = self._share(name, values.get(name))
                if share is None:
                    continue
                kind = kinds.get(name)
                why = ao.compatible(kind, output) if kind else None
                if why:
                    notes.append((name, 'kind', 'Функція {}: {}; не надсилаю'.format(name, why)))
                    continue
                self._shares[name] = share
                if not output.when_disarmed and not armed and name not in self._stopped:
                    continue                               # review S8.4: a STOP's «off» goes out while disarmed
                if not output.verified:
                    notes.append((name, 'unverified', 'Функція {} {} на підставці: pixi run robot_aux {} check {}'
                                  .format(name, UNVERIFIED, self.robot, name)))
                if output.type == 'rc':
                    pwms[output.number] = output.value(share)
                else:
                    self._queue(name, output, share, now)
            if self._want:
                self._lock.notify_all()
        for name, what, text in notes:
            self._note(name, what, text)
        return pwms

    def _share(self, name, value):
        """The share in effect for `name`, None while nothing may be sent (lock held)."""
        if self._seen.get(name) is None:
            self._seen[name] = value                      # the control's state when first seen: not a change
        override = self._override.get(name)
        if override is not None:
            if override[1] is _UNSET:
                self._override[name] = (override[0], value)
                return override[0]
            if value == override[1] or value is None:
                return override[0]
            del self._override[name]                       # the control moved: it is in charge again
            self._stopped.discard(name)
            self._active.add(name)
            return value
        if value is None:                                  # no control (the joystick went): the last state stays
            return self._shares.get(name) if name in self._active else None
        if name not in self._active:
            if value == self._seen[name]:
                return None
            self._active.add(name)
        return value

    def _queue(self, name, output, share, now):
        value = output.value(share)
        last = self._attempted.get(name)
        if last is not None:
            if last[0] == value:
                return
            if output.analog and (now - last[2] < self.min_interval_s or abs(share - last[1]) <= ANALOG_MIN_CHANGE):
                return
        self._attempted[name] = (value, share, now)
        self._want[name] = (value, share)

    def stop(self):
        """STOP / DISARM: stop_off outputs to their off state until their control moves; the rest unchanged."""
        with self._lock:
            names = [n for n, o in self._outputs.items() if o.stop_off]
            for name in names:
                self._override[name] = (0.0, _UNSET)
                self._active.add(name)
                self._stopped.add(name)
        if names:
            self.journal.add(INFO, 'teleop', 'СТОП / DISARM: вимкнено {}'.format(', '.join(sorted(names))))

    def set(self, name, share, source='Екран'):
        """A software change (S8.7: the UI's click), until the radio's control moves."""
        with self._lock:
            if name not in self._outputs:
                raise KeyError(name)
            self._override[name] = (max(0.0, min(1.0, float(share))), _UNSET)
            self._active.add(name)
            self._stopped.discard(name)
            text = state_text(self._outputs[name], share)
        self.journal.add(INFO, 'operator', '{} → {} {}'.format(source, name, text))

    # -- the worker ------------------------------------------------------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                while not self._want and not self._stop.is_set():
                    self._lock.wait(0.2)
                if self._stop.is_set():
                    return
                name = next(iter(self._want))
                value, share = self._want.pop(name)
                output = self._outputs.get(name)
                key = self._key
            if output is None:
                continue
            try:
                result = self._send(output, value)
            except Exception as exc:              # a bug must not stop the functions silently
                self._errors('send', 'aux %s failed: %s', name, exc)
                result = 'ERROR'
            with self._lock:
                if key != self._key or self._suspended:
                    continue
                self._results[name] = result
            text = '{} {} → {}: {}'.format(output.type if output.type != 'command' else 'команда', output.number,
                                           value if output.type != 'command' else ','.join('{:g}'.format(x)
                                                                                           for x in value), result)
            if result != 'ACCEPTED':
                self.journal.add(WARNING, 'teleop', 'Функція {}: {} — робот не підтвердив'.format(name, text))
            elif not output.analog:
                self.journal.add(INFO, 'teleop', 'Функція {}: {}'.format(name, text))

    def _send(self, output, value):
        try:
            if output.type == 'servo':
                ack = self.link.command(ao.MAV_CMD_DO_SET_SERVO, output.number, value)
            elif output.type == 'relay':
                ack = self.link.command(ao.MAV_CMD_DO_SET_RELAY, output.number, value)
            else:
                ack = self.link.command(output.number, *value)
        except CommandTimeout:
            return 'TIMEOUT'
        return enum_name('MAV_RESULT', ack.result).replace('MAV_RESULT_', '')

    # -- status ----------------------------------------------------------------------------------------------------
    def _note(self, name, what, text):
        with self._lock:
            key = (self._key, name, what)
            if key in self._noted:
                return
            self._noted.add(key)
        self.journal.add(WARNING if what != 'none' else INFO, 'teleop', text)

    def status_text(self):
        """«лампа ON · сирена off (не перевірено)»; '' without functions on this robot."""
        with self._lock:
            parts = []
            for name in sorted(self._outputs):
                output = self._outputs[name]
                text = '{} {}'.format(name, state_text(output, self._shares.get(name)))
                result = self._results.get(name)
                if result not in (None, 'ACCEPTED'):
                    text += ' ({})'.format(result)
                if not output.verified:
                    text += ' ({})'.format(UNVERIFIED)
                parts.append(text)
        return ' · '.join(parts)

    def rows(self):
        """S8.7: [FunctionRow] of this robot's functions and of the controls on this PC, by name."""
        with self._lock:
            names = sorted(set(self._outputs) | set(self._controls))
            out = []
            for name in names:
                output = self._outputs.get(name)
                label, kind = self._controls.get(name, ('', ''))
                out.append(FunctionRow(
                    name, output.describe() if output else NOT_CONFIGURED, label, kind,
                    state_text(output, self._shares.get(name)) if output else '', bool(output and output.verified),
                    self._results.get(name), ao.link_loss(output, self._params)[1] if output else '',
                    bool(output and output.stop_off)))
        return out

    def summary(self):
        """(configured, unverified) on this robot."""
        with self._lock:
            return len(self._outputs), sum(1 for o in self._outputs.values() if not o.verified)

    def states(self):
        with self._lock:
            return dict(self._shares)


class _Unset:
    def __repr__(self):
        return '<unset>'


_UNSET = _Unset()


def ao_placeholder():
    from robot.rc_override import ROBOT_PLACEHOLDER
    return ROBOT_PLACEHOLDER
