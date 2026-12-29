"""Console teleoperation: the TX12 drives the robot (robot.teleop) with a live status block and the journal.

    pixi run teleop tcp_client 127.0.0.1 5762                   # ArduPilot SITL, SERIAL1
    pixi run teleop udp_client 10.0.0.5 14550 --device TX12 --seconds 600 --journal
    pixi run teleop tcp:127.0.0.1:5762 --record --observe-after-quit 5     # logs/robot/{date}_{time}_{robot}.csv

Joystick (robot.joystick + robot.control_input, mapping from `pixi run joy_probe --learn`), link,
telemetry, streams, journal and teleop together. A status block 5 times a second (overwritten in place
when the console supports it, else appended):

    LINK CONNECTED  RTT 3 ms  loss 0.0%  | ARMED MANUAL | >>> REVERSE <<<
    THR +0.50 STR -0.20 -> z 500 y -200 | згладж. 40 % | 25.0 Hz p95 41 ms | надсилаю
    BAT 12.3 V 80% | SPD 1.20 m/s | HDG 123

Journal lines are printed as they arrive. Keys (Windows console): Space = STOP (neutral + DISARM, works
with the TX12 unplugged; not latched: to drive again SF up -> down), R = readiness block (S6.10.6), q = quit: neutral 3 times and stop sending; the robot is NOT disarmed (its own timeout stops it).

--record FILE writes a CSV sample every 50 ms (input, sent fields, armed, mode, speed, heading, ...) for
measurements; --observe-after-quit S keeps the link and the recording S seconds after teleop stopped (the
robot coming to rest on its own timeout). --journal [FILE] as in mav_probe.

Exit codes: 0 connected for the whole run, 2 never connected, 3 connected but LOST at some point,
6 bad arguments or missing packages (pymavlink, pysdl2).
"""
if __name__ == '__main__':      # before pymavlink / sdl2 are imported: one clear line if one is missing
    from tools.robot_deps import require_pymavlink, require_sdl2
    require_pymavlink()
    require_sdl2()

import argparse  # noqa: E402
import csv  # noqa: E402
import dataclasses  # noqa: E402
import datetime  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import queue  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from robot.control_input import ControlMapper, MappingStore, smoothing_level_text  # noqa: E402
from robot.joystick import JoystickPoller  # noqa: E402
from robot import link_loss_audit as loss_audit  # noqa: E402
from robot.journal import INFO, WARNING, Journal  # noqa: E402
from robot.link import FATAL_HINTS, LinkState, MavLink  # noqa: E402
from robot.settings import (CONTROL_METHODS, DEFAULT_JOURNAL_FILE, RC_ARM_MODES, TRANSPORTS, JournalSettings,  # noqa: E402
                            JoystickSettings, LinkSettings, TelemetrySettings, TeleopSettings, parse_expo_levels)
from robot.known_board import OTHER_BOARD, PROMPTS, YES_LABEL, BoardGuard, KnownRobots  # noqa: E402
from robot.robot_profiles import ProfileStore, resolve  # noqa: E402
from robot.autodetect import watch_profile  # noqa: E402
from robot.streams import Streams  # noqa: E402
from robot.tunnel import TunnelPath, TunnelWatch  # noqa: E402
from robot.telemetry import Telemetry  # noqa: E402
from robot.rc_override import guess_prompt  # noqa: E402
from robot.rc_override import (FORCE_ACK_NEEDED, FORCE_ACK_PROMPT, FORCE_ACK_SUFFIX, GUESS_ACK_PROMPT,  # noqa: E402
                                MAPPING_ACK_PROMPT, ROBOT_PLACEHOLDER, WAIT_CONFIG, ControlPlan, MappingGuard,
                                RcMappingStore, accept_guess, choose_plan, is_guess)
from robot.dropout import DropoutWatch, Sample  # noqa: E402
from robot.aux_outputs import AuxOutputStore, audit_channels, usable  # noqa: E402
from robot.motor_delay import MotorDelay  # noqa: E402
from robot.rc_monitor import RcMonitor, receiver_text  # noqa: E402
from robot import readiness  # noqa: E402
from robot.stand_wizard import StandTest  # noqa: E402
from robot.teleop import Teleop  # noqa: E402
from robot.vehicle_config import ConfigCache, IdentityStore, VehicleConfigWatch  # noqa: E402
from robot import privacy, run_files  # noqa: E402
from robot.run_lock import RunLock  # noqa: E402
from tools.cli_help import (CONNECTION_HELP, Parser, REDETECT_HELP, SHOW_ADDRESSES_HELP, SYSID_HELP,  # noqa: E402
                            redetect_seconds)
from tools.mav_probe import fmt_field  # noqa: E402

EXIT_OK, EXIT_NEVER_CONNECTED, EXIT_LOST, EXIT_SETUP = 0, 2, 3, 6
KEY_SPACE = 'Клавіатура: Пробіл'      # the journal's source of the Space key (S4.6.1)
STAND_KEYS = ('s', 'S', 'і', 'І', 'ы', 'Ы')
REREAD_WAIT_S = 15.0              # S6.10.3: after P, the risk question waits this long for the configuration re-read
def connection_identity(status):
    """S12 B2: what makes a reconnect «the same robot» before its board uid is read: the connection's transport and
    address, the vehicle's sysid, compid, autopilot and type. None for an unverified UDP replacement source."""
    target = getattr(status, 'target', None)
    if target is None or getattr(target, 'replacement_source', ''):
        return None
    return (status.transport, status.address, target.sysid, target.compid, target.autopilot, target.mav_type)


DEFERRED_NOTE = 'питань чекає DISARM: {}'                                                  # S12 B3
DEFERRED_JOURNAL = 'Оператор керує роботом: питання відкладено до DISARM, робот не зупиняю: {}'
DEFERRED_ASK_AFTER_S = 2.0           # S12 B3: after a DISARM the kept questions wait this long (a quick re-ARM wins)
def replan_question(prompt):
    """S12 B3: a question _replan asks by itself whenever it is still needed."""
    return (prompt in (MAPPING_ACK_PROMPT, loss_audit.ACK_PROMPT, FORCE_ACK_PROMPT)
            or prompt.startswith((GUESS_ACK_PROMPT[:30], loss_audit.REARM_PROMPT[:40])))


WORKING_METHODS = ('manual_control', 'rc_override')


QUESTION_HOLD = 'спершу дайте відповідь на питання в консолі (Enter / Esc)'      # S6.10.3: ARM refused meanwhile
STATUS_HZ = 5
OTHER_PROGRAM_PROMPT = ('Цим роботом уже керує {} на цьому ПК. Якщо керувати звідси, команди надсилатимуть дві '
                        'програми. Керувати звідси? («так» — керувати; інше — вийти)')
FOREIGN_PROMPT = ('Інша програма надсилає роботу команди керування ({}); її команди перекривають наші. Керувати '
                  'звідси все одно? («так» — керувати; інше — вийти)')
READINESS_DELAY_S = 2.0            # S6.10.6: after the configuration is read, wait this long (battery, RC_CHANNELS)
RECORD_NAME_WAIT_S = 3.0           # S6.10.9: --record without a name waits this long for the robot's sysid
READINESS_MAX_WAIT_S = 5.0         # and at most this long for RC_CHANNELS (then: receiver «невідомо»)
RECORD_HZ = 20
VFR_HUD_HZ = 10.0                 # speed / heading for the measurements (the default 2 Hz is too coarse)
CONNECTED = (LinkState.CONNECTED, LinkState.DEGRADED, LinkState.LOST)
RECORD_FIELDS = ('t', 'link', 'joystick', 'thr_in', 'str_in', 'blocked', 'neutral', 'reverse',
                 'sending', 'x', 'y', 'z', 'r',
                 'sent_age', 'armed', 'mode', 'speed', 'speed_age', 'heading', 'rate_hz', 'p95_ms',
                 # S6.8.4 (rc_override): what we sent, what the robot's RC inputs / outputs show, the link
                 'rc_sent', 'rc_in', 'servo_out', 'servo_age_ms', 'rtt_ms', 'silence_ms', 'tx_100ms', 'rx_100ms',
                 'dropout')
WATCH_HZ = 10.0                   # S6.8.4: output dropout watch (RC_CHANNELS / SERVO_OUTPUT_RAW at RcMonitor's 10 Hz)
MONITOR_RETRY_S = 3.0             # no RC_CHANNELS for this long: ask again (a reboot forgets the request)


def stamp():
    return datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3]


def enable_vt(stream):
    """True when `stream` is a console that understands ANSI cursor moves (Windows 10+: turned on here)."""
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if os.name != 'nt':
        return True
    try:
        import ctypes
        import msvcrt
        kernel = ctypes.windll.kernel32
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel.SetConsoleMode(handle, mode.value | 0x0004))     # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except (ImportError, OSError, AttributeError, ValueError):
        return False


class Console:
    """Journal lines scroll above a status block; the block is redrawn in place when `in_place`.

    S6.10.3: while a question is open (ask_open .. ask_close) the status block is not drawn; the question is printed
    once and the last line is the input line `label + typed`, rewritten on every key. Journal lines arriving
    meanwhile go above it (in place) or wait until the answer (a console without cursor moves)."""

    def __init__(self, write, in_place, width=None):
        self.write = write
        self.in_place = in_place
        self.width = width                # in place: lines are cut to this (a wrapped line breaks the redraw)
        self.show = False                 # --show-addresses (S6.10.2)
        self._lock = threading.Lock()
        self._block = []
        self._shown = 0                   # lines of the block on screen (in place mode)
        self._prompt = None               # [label, typed] while a question is open
        self._held = []                   # journal lines held while a question is open (no cursor moves)

    def _clear(self):
        if self.in_place and self._shown:
            self.write('\x1b[{}F\x1b[J'.format(self._shown))
            self._shown = 0

    def _draw(self):
        if self.in_place and self._block:
            width = self.width or shutil.get_terminal_size((120, 24)).columns
            # masked before the cut: a cut address would no longer match the masking rules (S6.10.2)
            self.write(''.join(privacy.mask(line, show=self.show)[:max(10, width - 1)] + '\n' for line in self._block))
            self._shown = len(self._block)

    def line(self, text):
        with self._lock:
            if self._prompt is not None:
                if self.in_place:         # above the input line, which is drawn again below it
                    self.write('\r\x1b[K' + text + '\n' + self._prompt[0] + self._prompt[1])
                else:
                    self._held.append(text)
                return
            self._clear()
            self.write(text + '\n')
            self._draw()

    def block(self, lines):
        with self._lock:
            if self._prompt is not None:  # the status redraw pauses while a question is open
                self._block = list(lines)
                return
            self._clear()
            self._block = list(lines)
            if self.in_place:
                self._draw()
            else:
                self.write(''.join('{} {}\n'.format(stamp(), line) for line in lines))


    # -- a question with a visible input line (S6.10.3) ------------------------------------------------
    def ask_open(self, lines, label):
        with self._lock:
            if self._prompt is not None:
                self.write('\n')
            else:
                self._clear()
            self.write(''.join(line + '\n' for line in lines) + label)
            self._prompt = [label, '']

    def ask_typed(self, typed):
        with self._lock:
            if self._prompt is None:
                return
            old, self._prompt[1] = self._prompt[1], typed
            if self.in_place:
                self.write('\r\x1b[K' + self._prompt[0] + typed)
                return
            same = 0
            while same < min(len(old), len(typed)) and old[same] == typed[same]:
                same += 1
            self.write('\b \b' * (len(old) - same) + typed[same:])

    def ask_close(self, result=None):
        with self._lock:
            if self._prompt is None:
                return
            self._prompt = None
            held, self._held = self._held, []
            self.write('\n' + ''.join(t + '\n' for t in held) + (result + '\n' if result else ''))
            self._draw()

    @property
    def asking(self):
        return self._prompt is not None


def console_keys():
    """A non-blocking key reader for the Windows console (None when there is no console keyboard)."""
    try:
        import msvcrt
    except ImportError:
        return None
    try:
        if not sys.stdin.isatty():
            return None
    except (AttributeError, ValueError):
        return None

    def read():
        if not msvcrt.kbhit():
            return None
        key = msvcrt.getwch()
        if key in ('\x00', '\xe0'):           # function / arrow keys: two characters
            msvcrt.getwch()
            return None
        return key
    return read


class MaskedCsv:
    """A csv writer whose text cells are masked (privacy.mask); numbers are written as they are."""
    NUMBER = re.compile(r'^-?[\d.]*$')

    def __init__(self, writer):
        self.writer = writer

    def writerow(self, row):
        self.writer.writerow([privacy.mask(c) if isinstance(c, str) and not self.NUMBER.match(c) else c for c in row])


def fmt_signed(value):
    return '{:+.2f}'.format(value or 0.0)


class TeleopTool:
    _ident = ''                              # S17: the profile's id; '' (a typed connection): no board is remembered

    def __init__(self, args, write=None, keys=None, joystick_factory=None, in_place=None, tailscale_cli='auto',
                 wg_cli='auto'):
        self.args = args
        raw = write or (lambda text: (sys.stdout.write(text), sys.stdout.flush()))
        show = bool(getattr(args, 'show_addresses', False))

        def write(text):                     # S6.10.2: no address or port on the console (unless --show-addresses)
            raw(privacy.mask(text, show=show))
        self.console = Console(write, enable_vt(sys.stdout) if in_place is None else in_place)
        self.console.show = show
        self.keys = keys
        js = JoystickSettings(joystick_device=args.device or '', joystick_mapping_dir=args.mapping_dir or '',
                              expo_max=args.expo_max, expo_levels=args.expo_levels)
        self.js = js.validate()
        if joystick_factory is None:
            from robot.joystick import SdlJoystickSource
            joystick_factory = SdlJoystickSource
        self.poller = JoystickPoller(joystick_factory, self.js)
        self.mapper = ControlMapper(self.js, MappingStore(self.js.mapping_dir()))
        self.mapper.attach(self.poller)
        self.poller.subscribe('connected', lambda info: self.console.line('{} пульт підключено: {}'.format(
            stamp(), info.name)))
        self.poller.subscribe('disconnected', lambda info, reason: self.console.line(
            '{} пульт відключено: {} ({})'.format(stamp(), info.name, reason)))
        self.link = MavLink(args.settings)
        self.telemetry = Telemetry(self.link, TelemetrySettings(
            rate_vfr_hud_hz=VFR_HUD_HZ, battery_hysteresis_v=args.battery_hysteresis,
            battery_hold_s=args.battery_hold, rate_servo_hz=getattr(args, 'servo_rate_hz', 5.0)))
        # S7 C4: SERVO_OUTPUT_RAW (any control method) -> servo_out in --record and the stick -> motor delay
        self.motor_delay = MotorDelay()
        self._servo_last = None              # ({output: pwm}, arrival) of the last SERVO_OUTPUT_RAW of the target
        self.link.subscribe('message', self._on_servo_message)
        self.streams = Streams(self.link, self.telemetry)
        self.journal = Journal(self.link, streams=self.streams, robot_name=getattr(args, 'profile', None),
                               settings=JournalSettings(journal_file=args.journal or ''))
        # S6.10.6: the readiness entry is already on the console as its block: not twice
        self.journal.subscribe('entry', self._on_entry)
        self.teleop = Teleop(self.link, self.telemetry, self.journal, self.mapper,
                             TeleopSettings(control_rate_hz=args.rate, reverse_steering=args.reverse_steering,
                                            throttle_slew_per_s=args.throttle_slew,
                                            steering_slew_per_s=args.steering_slew, control_method=args.control,
                                            arm_force=args.arm_force, rc_arm=args.rc_arm))
        # S6.7.1: the robot's own configuration (motor outputs, failsafe), read after CONNECTED, own thread
        # S6.9.1: the board uid per address remembered next to the RC mappings (a reconnect keeps the robot's key)
        self.vehicle = VehicleConfigWatch(self.link, self.journal, self.telemetry,
                                          cache=ConfigCache(args.mapping_dir or None),
                                          identity=IdentityStore(args.mapping_dir or None))
        # S6.7.2: the control method from it (--control), the RC mapping from the robot settings folder
        self.rc_store = RcMappingStore(args.mapping_dir or None)
        self.aux_store = AuxOutputStore(args.mapping_dir or None)     # S8.4: this robot's user functions
        self._aux_noted = set()
        # S6.7.4: the link-loss audit of this robot, the operator's «так» to its risk, the P fix
        self.ack_store = loss_audit.AckStore(args.mapping_dir or None)
        self._config = self._audit = None
        self._audited = set()
        self.guard = MappingGuard()          # S6.9.1: the mapping in use never changes silently (under self._lock)
        self._guard_change = None            # the change waiting for the operator's «так»
        self._line = None                    # (prompt, on_answer): the keys are typed into a line until Enter
        self._typed = ''
        self._rereading = None               # S6.10.3: P wrote parameters: until this time the re-read is awaited
        self._stand = None                   # S6.7.5: the stand test running (StandTest), teleop sends nothing
        self.stand_pulse_s = 1.0
        self.stand_monitor = True              # S6.8.2: RC input / output diagnostics during the stand test
        self._watch_state = (None, None, None)  # S6.8.4: (Sample, {rc: dropout cause}, outputs {rc: [out]})
        self.teleop.on_sent = self.motor_delay.on_sent          # S7 C4
        self._watch_thread = None
        self._rc_monitor = None              # S6.10.6: the output watch's RcMonitor while it runs (receiver)
        self._config_t = None                # S6.10.6: when the first configuration came
        self._ready_shown = False            # shown on connect (and journaled once)
        self._ready_arm = None               # the arm request count at start; the first new one shows it again
        self._ready_monitor = None           # RcMonitor of the on-connect block when the output watch has none
        self._last_rc_snap = None            # S11 A3: keep last known receiver answer across reconnect/monitor gaps
        self._unverified_told = set()        # S8.0: robots whose unchecked mapping was told on the console
        self._arms_seen = None               # S8.0: the arm request count at the last readiness tick
        self.vehicle.subscribe(self._on_vehicle_config)
        self.vehicle.on_same_robot(self._on_same_robot)
        self.vehicle.on_other_robot(self._on_other_robot)
        # S17 D: the board this profile's robot had last time (a COM port has no address to be mistaken in)
        self.known = KnownRobots(args.mapping_dir or None)
        self._ident = getattr(args, 'profile_ident', '') if args.settings.method != 'serial' else ''
        known = self.known.get(self._ident) if self._ident else None
        self.board = BoardGuard(known.uid if known else '')
        self._learned = None                 # what is stored about the robot of this session
        self._board_seen = None              # the refusal the operator was told about
        self._board_in_plan = None           # the refusal the plan in use was made with
        self._plan_lock = threading.RLock()  # a plan and its board check are one step
        self._board_arms = None
        self.vehicle.on_board(self._on_board)
        self.vehicle.wants_board = lambda: self.board.wanted
        self._set_plan(self._first_plan())
        if args.settings.transport == 'auto' and getattr(args, 'rate_by_method', False):
            self.link.subscribe('target', lambda _target: self.teleop.set_rate(rate_for(self.link.method)))     # S17
        self._last_connection = None         # S12 B2: (transport, address, sysid, compid, autopilot, type) last live
        self.link.subscribe('state', self._on_link_state)
        self._deferred = {}                  # S12 B3: prompt -> _ask arguments kept while the operator drives
        self.teleop.on_drive_end = self._on_drive_end
        # S6.6 / S7 V1: the tunnel to the robot (Tailscale direct / DERP relay by address or name, WireGuard
        # handshake age, else not checked), every 30 s on its own thread. The attribute keeps its S6.6 name.
        self.tailscale = None
        if args.tailscale:
            watch = TunnelWatch(args.settings.host, on_change=self._on_tailscale, ts_cli=tailscale_cli, wg_cli=wg_cli)
            self.tailscale = watch if watch.available else None
        self._lock = threading.Lock()
        self.was_connected = self.was_lost = False
        self.link.subscribe('state', self._on_state)
        self._quit = threading.Event()
        self._teleop_closed = False
        self._recorder = None
        self.record_path = None              # S6.10.9: the record file of this run
        self._journal_path = None
        self.t0 = None
        self.lock_who = 'консольний teleop'   # S10 U4: what another program sees in the run lock
        self.ask_foreign = False            # S10 U4: the window asks before driving beside another GCS
        self._foreign_asked = set()
        self._run_lock = None
        self._lock_conflict = None

    def _on_entry(self, entry):
        """A journal entry on the console (the window's robot process sends it as it is, S10 U4)."""
        if not entry.text.startswith(readiness.TITLE):
            self.console.line(entry.line())

    # -- one program per robot (S10 U4) ------------------------------------------------------------------
    def _lock_key_connection(self):
        s = self.args.settings
        if s.transport == 'udp':
            return 'udp_{}_{}_{}_{}'.format(s.bind_host, s.local_port, s.host, s.port)
        return '{}_{}_{}'.format(s.transport, s.host, s.port)

    def _lock_key_robot(self, config):
        """S11 A5: robot identity key once known (board uid, else sysid/compid/type from heartbeat)."""
        if config.key:
            # Real board-uid key (sysidN-<uid>) is stable across transports; address-based fallback is not.
            key = str(config.key)
            if getattr(config, 'identity', None) in ('read', 'remembered') and not ('.' in key or ':' in key):
                return 'robot:{}'.format(key)
            # address-based/unknown identity: fall through to heartbeat target identity when available.
        target = self.link.status().target
        if target is None:
            return None
        return 'robot:sysid{}:comp{}:type{}'.format(target.sysid, target.compid, target.mav_type)

    def _take_lock(self):
        """Another teleop / Frameguard on this PC drives the same robot: ask before sending (neutral meanwhile)."""
        self._switch_run_lock(self._lock_key_connection())

    def _switch_run_lock(self, wanted):
        """Called at startup, then by the config reader. Never drop a lock for an unavailable key."""
        old = self._run_lock
        if old is not None and old.key == wanted and old.held:
            self._lock_conflict = None
            return
        new = RunLock(wanted, who=self.lock_who)
        if new.acquire():
            if not new.held:
                return
            # The reader can outlive vehicle.close()'s bounded join. Only swap references
            # under the mutex, keeping all filesystem operations off the control path.
            with self._lock:
                if self._quit.is_set():
                    release = new
                else:
                    self._run_lock = new
                    release = old
                self._lock_conflict = None
            if release is not None:
                release.release()
            return
        conflict = (wanted, new.holder)
        if not self._quit.is_set() and self._lock_conflict != conflict:
            self._lock_conflict = conflict
            self.journal.add(WARNING, 'teleop', 'Цим роботом уже керує {} на цьому ПК: питаю оператора'.format(new.holder))
            self._ask(OTHER_PROGRAM_PROMPT.format(new.holder), self._on_other_program)

    def _on_other_program(self, answer):
        if loss_audit.confirmed(answer):
            self.journal.add(WARNING, 'operator', 'Оператор: керувати звідси, попри іншу програму керування')
        else:
            self.console.line('{} не керую: роботом керує інша програма — вихід'.format(stamp()))
            self._quit.set()

    def _foreign_tick(self):
        """S6.9.3 (asked only where ask_foreign: the window): another GCS sends control commands to this robot."""
        if not self.ask_foreign:
            return
        seen = set(self.link.foreign_controllers(readiness.FOREIGN_RECENT_S)) - self._foreign_asked
        with self._lock:
            free = self._line is None
        if not seen or not free:
            return
        self._foreign_asked |= seen
        who = ', '.join('sysid {} ({})'.format(sysid, kind) for sysid, _compid, kind in sorted(seen))
        self.journal.add(WARNING, 'teleop', 'Інша програма надсилає роботу команди керування: {}'.format(who))
        self._ask(FOREIGN_PROMPT.format(who), self._on_other_program)

    def _on_state(self, old, new, status):
        with self._lock:
            self.was_connected = self.was_connected or new in CONNECTED
            self.was_lost = self.was_lost or new == LinkState.LOST

    def _on_link_state(self, old, new, status):
        """S6.7.2: a new connection (not a DEGRADED -> CONNECTED recovery): confirm the robot before RC override.
        S12 B2: one address and port = one robot: the same address, sysid, autopilot and vehicle type as before the
        loss go on with the first packet (no trim, no ARM block); the board uid is checked in the background and a
        different one drops control (_on_other_robot)."""
        ident = connection_identity(status)
        if new == LinkState.CONNECTED and old != LinkState.DEGRADED:
            if ident is not None and ident == self._last_connection:
                self.journal.add(INFO, 'link', 'Зв’язок повернувся: та сама адреса і той самий робот (sysid {}): '
                                               'керування одразу, плату перевіряю у фоні'.format(ident[2]))
            else:
                self.teleop.reconfirm()
        if new in (LinkState.CONNECTED, LinkState.DEGRADED) and ident is not None:
            self._last_connection = ident

    def _on_other_robot(self, key, old_key):
        """S12 B2: after a reconnect to the same address another board answered: neutral at once; it is driven only
        after its own configuration is read and a new ARM."""
        self.teleop.other_robot()
        self.journal.add(WARNING, 'vehicle', 'Після перепідключення за тією самою адресою інша плата ({}, була {}): '
                                             'нейтраль; керування — після читання її налаштувань і нового ARM'.format(
                                                 key, old_key))

    # -- the board of this profile's robot (S17 D) ---------------------------------------------------------
    def _first_plan(self):
        return ControlPlan('manual_control') if self.args.control == 'manual_control' else WAIT_CONFIG

    def _set_plan(self, plan, config=None):
        """teleop.set_plan with ARM refused (neutral meanwhile) while the board is another one or not checked yet, or
        while the configuration in use is not the one of the board that answers."""
        robot = config.key if config is not None else None
        if not self._ident:
            self.teleop.set_plan(plan, robot=robot)
            return
        with self._plan_lock:
            why = self._board_in_plan = self.board.refused(time.perf_counter())
            if (why is None and self.board.read and config is not None and config.identity in ('read', 'remembered')
                    and config.key.split('-', 1)[-1] != self.board.read):
                why = WAIT_CONFIG.why
            if why is not None and plan.method in WORKING_METHODS:
                plan = dataclasses.replace(plan, arm_refused=why)
            self.teleop.set_plan(plan, robot=robot)

    def _on_board(self, uid):
        """Link thread: the robot said which board it is. Another one: neutral at once; the rest in _board_tick."""
        if not self._ident:
            return                                   # a connection typed on the console: the rules of S12 alone
        before = self.board.refused(time.perf_counter())
        self.board.board(uid, time.perf_counter())
        if self.board.refused(time.perf_counter()) == OTHER_BOARD and before != OTHER_BOARD:
            self.teleop.other_robot()

    def _board_tick(self):
        """What a change of the board means: store it, plan again, ask the operator (the tool's own loop)."""
        if not self._ident:
            return
        now = time.perf_counter()
        status = self.link.status()
        if status.target is not None and self.link.state in CONNECTED[:2]:
            self.board.connected(now)
            self._learn(status.target)
        why = self.board.refused(now)
        if why != self._board_seen:
            if why == OTHER_BOARD:
                self.teleop.other_robot()            # again: a plan made meanwhile must not wait for DISARM
                self.journal.add(WARNING, 'vehicle', 'За адресою профілю інша плата, ніж минулого разу: нейтраль, ARM '
                                                     'заборонено, доки оператор не підтвердить робота')
            self._board_seen = why
            with self._lock:
                stand = self._stand
            if stand is not None and why is not None:
                stand.abort()                        # its pulses would turn the wheels of another robot
            with self._lock:
                if self._line is not None and self._line[0] in PROMPTS.values() and self._line[0] != PROMPTS.get(why):
                    self._close_locked('{} питання закрито: плату робота перевірено'.format(stamp())
                                       if why is None else None)
        if why != self._board_in_plan:
            self._replan()
        arms = self.mapper.snapshot().arm_requests
        if self._board_arms is not None and arms != self._board_arms:
            self.board.asked_to_arm()                # declined, but the operator wants to drive: ask again
        self._board_arms = arms
        question = self.board.question(now)
        if question is not None:
            self._ask(PROMPTS[question], self._on_board_answer, replace=True, defer=False, yes=YES_LABEL)

    def _board_blocks(self, key):
        """S17: S turns the wheels and P writes parameters: not on a board that is not known to be our robot's."""
        why = self.board.refused(time.perf_counter()) if self._ident else None
        if why is not None:
            self.console.line('{} {}: {}'.format(stamp(), key, why))
        return why is not None

    def _learn(self, target):
        """The first connection of a profile is remembered without a question: the board, its number and type, the way it
        was reached. Never while another board answers."""
        if not self._ident or self.board.refused(time.perf_counter()):
            return
        found = {'sysid': target.sysid, 'mav_type': target.mav_type, 'method': self.link.method or ''}
        if self.board.verified:
            found['uid'] = self.board.known
        if found != self._learned:
            self._learned = found
            self.known.update(self._ident, **found)

    def _on_board_answer(self, answer):
        if loss_audit.confirmed(answer):
            uid = self.board.confirmed()
            self.journal.add(WARNING, 'operator', 'Оператор підтвердив: це мій робот ({})'.format(
                'нову плату збережено' if uid else 'плату не вдалося перевірити'))
        else:
            self.board.declined()
            self.console.line('{} робота не підтверджено: ARM заборонено; перевірте IP або ввімкніть ARM, щоб відповісти '
                              'знову'.format(stamp()))
        self._board_tick()

    def _on_same_robot(self, key):
        """S6.8.4: the reconnect reached the same board (uid): RC override goes on at once, no trim while the
        parameters are read again (seconds on a weak link: SITL, 1.6-7.5 s of our own trim per reconnect)."""
        with self._lock:
            config = self._config
        if config is None or config.key != key:
            return
        self.journal.add(INFO, 'vehicle', 'Після перепідключення той самий робот ({}): керування продовжується, '
                                          'параметри перечитую у фоні'.format(key))
        self._set_aux(config)                  # S8.4: the same robot: its functions' states are sent again
        self._replan()

    def _on_vehicle_config(self, config):
        """S6.7.2: the method for this robot; S6.7.4: its link-loss audit (reader thread)."""
        aux_rc = set() if config.identity_doubt else audit_channels(     # S8.5: a lamp is not a wheel
            self.aux_store.load(config.key), self.rc_store.load(config.key))
        audit = loss_audit.audit_config(config, aux_rc)
        self.motor_delay.set_motors(motor_outputs(config))           # S7 C4
        with self._lock:
            self._config, self._audit = config, audit
            self._rereading = None
            if self._config_t is None:
                self._config_t = time.perf_counter()
            first = (config.key, audit.text) not in self._audited
            self._audited.add((config.key, audit.text))
        # A config alone does not start a control session. Only run() does.
        if self.t0 is not None and not self._quit.is_set():
            wanted = self._lock_key_robot(config)
            if wanted:
                self._switch_run_lock(wanted)
        if first:
            self.journal.add(loss_audit.journal_level(audit), 'vehicle', audit.text)
            if audit.level != 'unknown' and audit.receiver_text:
                self.journal.add(INFO, 'vehicle', 'Обрив зв’язку ' + audit.receiver_text)
        if audit.level == 'safe':
            self.ack_store.clear(config.key)
        self._set_aux(config)
        self._replan()

    def _set_aux(self, config):
        """S8.4: the user functions of this robot to the sender; journaled once per robot."""
        outputs = self.aux_store.load(config.key)
        self.teleop.aux.robot = self._robot_name()
        if getattr(config, 'identity_doubt', None):
            # review S8.4: maybe another robot behind the remembered uid: never its functions (as its mapping)
            self.teleop.aux.set_robot('?' + config.key, {})
            if outputs and ('?', config.key) not in self._aux_noted:
                self._aux_noted.add(('?', config.key))
                self.journal.add(WARNING, 'teleop', 'Додаткові функції не надсилаються: робота не впізнано напевно '
                                                    '({})'.format(config.identity_doubt))
            return
        outputs, refused = usable(outputs, self.rc_store.load(config.key), config.params, config.outputs.method)
        for name, why in refused:              # S8.5 review: never a busy output, whatever the file says
            if (config.key, name, why) not in self._aux_noted:
                self._aux_noted.add((config.key, name, why))
                self.journal.add(WARNING, 'teleop', 'Функцію {} не надсилаю: {}'.format(name, why))
        self.teleop.aux.set_robot(config.key, outputs, config.params)
        if outputs and config.key not in self._aux_noted:
            self._aux_noted.add(config.key)
            unverified = sorted(n for n, o in outputs.items() if not o.verified)
            self.journal.add(WARNING if unverified else INFO, 'teleop', 'Додаткові функції: {}{}'.format(
                '; '.join('{} → {}'.format(n, o.describe()) for n, o in sorted(outputs.items())),
                '; не перевірено: {} (pixi run robot_aux {} check НАЗВА)'.format(', '.join(unverified),
                                                                                 self._robot_name())
                if unverified else ''))

    def _replan(self):
        with self._lock:
            config, audit, stand = self._config, self._audit, self._stand
        if config is None:
            if self._ident:
                self._set_plan(self._first_plan())
            return
        if stand is not None:
            self.teleop.set_plan(ControlPlan('blocked', why='перевірка на підставці'))
            return
        aux_rc = {o.number for o in self.aux_store.load(config.key).values() if o.type == 'rc'}
        plan = choose_plan(self.args.control, config, self.rc_store.load(config.key), rc_arm=self.args.rc_arm,
                           robot=self._robot_name(), aux_rc=aux_rc)
        if self._ident and self.board.refused(time.perf_counter()) is not None:      # S17: first of all: is it this robot at all?
            self._set_plan(plan, config)
            return
        with self._lock:
            plan, change = self.guard.check(config.key, plan)
            if change is None and plan.method not in ('manual_control', 'rc_override'):
                change = self._guard_change     # wait / blocked: nothing recognised yet, the change stays open
            new_change = change is not None and change != self._guard_change
            resolved = change is None and self._guard_change is not None
            self._guard_change = change
            if resolved and self._line is not None and self._line[0] == MAPPING_ACK_PROMPT:
                self._close_locked('{} питання закрито: робота впізнано'.format(stamp()))
        if new_change:
            self.journal.add(WARNING, 'teleop', '{}; {}'.format(change, plan.arm_refused))
        if change is not None:          # asked again after another question closed (never blocked without one)
            self._ask(MAPPING_ACK_PROMPT, self._on_mapping_ack)
        if resolved:
            self.journal.add(INFO, 'teleop', 'Робота впізнано: мапінг каналів RC той самий, що й у використанні')
        if change is not None and plan.method == 'rc_override':
            self._set_plan(plan, config)
            return
        need_ack = (audit is not None and audit.level == 'critical' and plan.method in ('manual_control', 'rc_override')
                    and not self.ack_store.acked(config.key))
        with self._lock:
            rereading = self._rereading is not None and time.perf_counter() < self._rereading
        wanted, wanted_hold = None, True
        if need_ack:
            plan = dataclasses.replace(plan, ack_needed=loss_audit.ACK_NEEDED)
            wanted = (loss_audit.ACK_PROMPT, self._on_ack)
        elif plan.arm == 'force' and plan.method == 'rc_override' and not self._force_acked(config.key):
            plan = dataclasses.replace(plan, ack_needed=FORCE_ACK_NEEDED)
            wanted = (FORCE_ACK_PROMPT, self._on_force_ack)
        elif plan.guess and plan.method == 'rc_override':
            # S8.0: the program's guess drives only after the stand check (S) or the operator's «так»
            wanted = (guess_prompt(plan.mapping, plan.params_choice),           # S9.3: confidence and reasons
                      lambda answer, guess=plan.mapping, key=config.key: self._on_guess_ack(answer, key, guess))
        elif (audit is not None and audit.level == 'rearm' and audit.link_fix and plan.method in WORKING_METHODS
              and not self.ack_store.acked(config.key + loss_audit.REARM_SUFFIX)):
            # S12 B4: the robot would disarm / leave MANUAL on a link loss: the fix is offered once, never a block
            link_only = dataclasses.replace(audit, fix=audit.link_fix)     # S12 B5: never the battery's here
            wanted = (loss_audit.rearm_prompt(audit), lambda answer, a=link_only, key=config.key: self._on_rearm(
                answer, key, a), loss_audit.fix_text(link_only)[:-1])
            wanted_hold = False          # AGENTS.md: offered as a fix, never a block (neutral and ARM stay free)
        with self._lock:                 # S6.10.3: a risk question no longer needed (the audit became safe) closes
            if (self._line is not None and (self._line[0] in (loss_audit.ACK_PROMPT, FORCE_ACK_PROMPT)
                                            or self._line[0].startswith(GUESS_ACK_PROMPT[:30])
                                            or self._line[0].startswith(loss_audit.REARM_PROMPT[:40]))
                    and (wanted is None or wanted[0] != self._line[0])):
                self._close_locked('{} питання закрито: підтвердження більше не потрібне'.format(stamp()))
        if wanted is not None and not rereading:     # not while the parameters P wrote are read again
            self._ask(*wanted, hold=wanted_hold)
        self._set_plan(plan, config)     # S9.0: with the uid, for the neutral while blocked

    def _on_mapping_ack(self, answer):
        """S6.9.1: «так» accepts the changed mapping (a guess still refuses ARM on its own)."""
        with self._lock:
            change = self._guard_change
            accepted = loss_audit.confirmed(answer) and change is not None
            if accepted:
                self.guard.accept()
                self._guard_change = None
        if accepted:
            self.journal.add(WARNING, 'operator', 'Оператор прийняв новий мапінг: ' + change.split(': ', 1)[-1])
        else:
            self.console.line('{} новий мапінг не прийнято: керування заблоковано'.format(stamp()))
            with self._lock:
                self._guard_change = None      # the next _replan asks again (never blocked without a prompt)
        self._replan()

    def _robot_name(self):
        """The robot's profile name for the commands we suggest (S8.0); never an address."""
        return getattr(self.args, 'profile', None) or ROBOT_PLACEHOLDER

    def _guess_asked(self):
        """S8.0: the open question is the program's guess (S starts the stand check instead of being typed)."""
        with self._lock:
            return self._line is not None and self._line[0].startswith(GUESS_ACK_PROMPT[:30])

    def _on_guess_ack(self, answer, key, guess):
        """S8.0: «так» saves the program's guess as the operator's mapping (unverified); it then drives with the
        unchecked-mapping warnings. Anything else: ARM stays refused, the question comes back with the next replan."""
        if loss_audit.confirmed(answer):
            stored = self.rc_store.load(key)
            if stored is None or is_guess(stored):       # a stand check saved meanwhile wins
                self.rc_store.save(key, accept_guess(guess))
                self.journal.add(WARNING, 'operator', 'Оператор прийняв схему-припущення як свою (не перевірено): '
                                 + guess.describe())
        else:
            self.console.line('{} схему-припущення не прийнято: ARM заборонено (перевірка на підставці: S)'.format(
                stamp()))
        self._replan()

    def _unverified_arm_note(self):
        """S8.0: once per robot per session, before its first ARM: the unchecked mapping in words (no block)."""
        plan = self.teleop._plan_now()
        with self._lock:
            config = self._config
            if plan is None or not plan.unverified or config is None or config.key in self._unverified_told:
                return
            self._unverified_told.add(config.key)
        self.console.line('{} Увага: {}. Можна їхати, але перевірка на підставці дуже рекомендована.'.format(
            stamp(), plan.unverified))

    def _force_acked(self, key):
        return self.ack_store.acked(key + FORCE_ACK_SUFFIX)

    def _on_force_ack(self, answer):
        """S6.8.5: --arm force, «так» once per robot."""
        with self._lock:
            config = self._config
        if loss_audit.confirmed(answer) and config is not None:
            self.ack_store.ack(config.key + FORCE_ACK_SUFFIX)
            self.journal.add(WARNING, 'operator', 'Оператор підтвердив примусовий ARM (21196) для {}'.format(config.key))
        else:
            self.console.line('{} примусовий ARM не підтверджено: ARM заблоковано'.format(stamp()))
        self._replan()

    def _on_rearm(self, answer, key, audit):
        """S12 B4: «так» writes the fix (FS_ACTION 0 ...); anything else drives as is, with a note. Asked once."""
        self.ack_store.ack(key + loss_audit.REARM_SUFFIX)
        if loss_audit.confirmed(answer):
            self._apply_fix(audit, answer)
            return
        self.journal.add(WARNING, 'vehicle', loss_audit.REARM_REFUSED.format(
            audit.mode_change.split(' (', 1)[0], self.teleop._arm_hint().split(':', 1)[0]))
        self._replan()

    def _on_ack(self, answer):
        with self._lock:
            config = self._config
        if loss_audit.confirmed(answer) and config is not None:
            self.ack_store.ack(config.key)
            self.journal.add(WARNING, 'operator', 'Оператор підтвердив: «при обриві робот може їхати далі» ({})'.format(
                config.key))
        else:
            self.console.line('{} не підтверджено: ARM заблоковано'.format(stamp()))
        self._replan()

    # -- typed lines (S6.7.4; S6.10.3: a visible input line, the status redraw paused, control held) ----------
    def _ask(self, prompt, on_answer, lines=(), replace=False, label=loss_audit.PROMPT_LABEL, hold=True,
             defer=True, yes=None):
        """yes: another text for the window's «Так» button. Open a question: `lines` and the prompt printed once, then the input line `label + typed`. Another open
        question is kept unless replace (the P key, the stand test): the one not asked now is asked again by the
        next _replan, which every answer runs. While it is open teleop sends neutral and refuses ARM (hold).
        S12 B3: a question never stops a robot that is being driven: while the operator drives it waits for DISARM
        (one journal line, a note in the status) unless defer=False (the operator's own key: asked without hold)."""
        if hold and self.teleop.driving():
            if defer:
                self._defer(prompt, (prompt, on_answer, lines, replace, label, hold, True, yes))
                return
            hold = False
        text = [stamp() + ' ' + prompt] + ([loss_audit.HOLD_TEXT] if hold else [])
        with self._lock:                 # the line, the console prompt and the hold change together (no race)
            if self._line is not None and (self._line[0] == prompt or not replace):
                return
            self._line, self._typed = (prompt, on_answer), ''
            self._deferred.pop(prompt, None)
            note = self._deferred_note_locked()
            self.teleop.hold(QUESTION_HOLD if hold else None)
            self._asking = (prompt, list(lines), hold, yes)  # the window's dialog reads it in ask_open
            self.console.ask_open(list(lines) + text, label)
        self.teleop.set_deferred_question(note)

    def _defer(self, prompt, args):
        with self._lock:
            fresh = prompt not in self._deferred
            self._deferred[prompt] = args
            note = self._deferred_note_locked()
        self.teleop.set_deferred_question(note)
        if fresh:
            self.journal.add(WARNING, 'teleop', DEFERRED_JOURNAL.format(prompt.split('\n')[0]))

    def _deferred_note_locked(self):
        return DEFERRED_NOTE.format(len(self._deferred)) if self._deferred else None

    def _on_drive_end(self):
        """S12 B3 (tick thread): driving ended; the questions kept for DISARM are asked a little later, unless the
        operator arms again at once (SF DISARM -> ARM after the robot disarmed itself needs no question)."""
        timer = threading.Timer(DEFERRED_ASK_AFTER_S, self._ask_deferred)
        timer.daemon = True
        timer.start()

    def _ask_deferred(self):
        if self._quit.is_set() or self.teleop.driving():
            return
        with self._lock:
            waiting = bool(self._deferred)
        if not waiting:
            return
        with self._lock:                 # _replan asks its own questions again, only if still needed
            for prompt in [p for p in self._deferred if replan_question(p)]:
                del self._deferred[prompt]
        self._replan()
        with self._lock:
            pending = list(self._deferred.values())
        for args in pending:
            self._ask(*args)

    def _close_locked(self, result=None):
        """Close the open question: the line, the input line on the console, the hold. Caller holds self._lock."""
        self._line, self._typed = None, ''
        self.console.ask_close(result)
        self.teleop.hold(None)

    def _typing(self):
        with self._lock:
            return self._line is not None and bool(self._typed)

    def _type(self, key):
        """A key while a line is asked: True when it was taken (Space stays STOP, never typed)."""
        with self._lock:
            line = self._line
            if line is None:
                return False
            if key in ('\r', '\n'):
                answer = self._typed
                self._close_locked()
            elif key == '\x1b':
                answer = ''
                self._close_locked('{} скасовано (Esc)'.format(stamp()))
            else:
                if key in ('\x08', '\x7f'):
                    self._typed = self._typed[:-1]
                elif key >= ' ':
                    self._typed += key
                typed = self._typed
                self.console.ask_typed(typed)
                return True
        threading.Thread(target=self._answer, args=(line[1], answer), name='teleop-answer', daemon=True).start()
        return True

    def _answer(self, on_answer, answer):
        try:
            on_answer(answer)
        except Exception as exc:          # an answer must never stop the keys
            self.console.line('{} помилка: {}'.format(stamp(), exc))
        self._ask_deferred()              # S12 B3: the next question kept for DISARM

    def _stand_key(self):
        """S: the stand test (S6.7.5) inside teleop; teleop sends nothing meanwhile; Space aborts it."""
        if self._board_blocks('S'):
            return
        with self._lock:
            config, running = self._config, self._stand is not None
        if config is None or running:
            self.console.line('{} S: {}'.format(stamp(), 'вже триває' if running else 'конфігурацію ще не прочитано'))
            return
        # S6.8.5: as teleop; --arm is for RC override robots, a manual_control robot keeps the stand test's rule
        arm = None if self.args.rc_arm == 'auto' or config.outputs.method == 'manual_control' else self.args.rc_arm
        if arm == 'force' and not self._force_acked(config.key):
            self.console.line('{} S: спершу підтвердіть примусовий ARM («так»)'.format(stamp()))
            return
        self.mapper.software_stop(source='Клавіатура: S')               # our DISARM first: trim / neutral
        answers = queue.Queue()

        def ask(question):
            if test._aborted.is_set():
                return ''
            self._ask(question, answers.put, replace=True, label='Відповідь і Enter (Esc — скасувати): ', hold=False)
            while not test._aborted.is_set():
                try:
                    return answers.get(timeout=0.2)
                except queue.Empty:
                    continue
            return ''

        monitor = self._new_rc_monitor() if self.stand_monitor and config.outputs.method != 'manual_control' else None
        test = StandTest(self.link, config, ask, lambda text: self.console.line('{} {}'.format(stamp(), text)),
                         pulse_s=self.stand_pulse_s, monitor=monitor,
                         mapping=self.rc_store.load(config.key),       # S6.8.2: a stored mapping is checked
                         offer_deadband=True, arm=arm)
        with self._lock:
            self._stand = test
        self._replan()
        threading.Thread(target=self._run_stand, args=(test, config), name='stand-test', daemon=True).start()

    def _run_stand(self, test, config):
        try:
            if test.monitor is not None:
                test.monitor.start(wait=False)
            mapping = test.run()
            if mapping is not None:
                self.rc_store.save(config.key, mapping)
                with self._lock:
                    self.guard.accept()            # S6.9.1: the operator's own new mapping is the one in use
                self.journal.add(INFO, 'vehicle', 'Перевірка на підставці: мапінг збережено — ' + mapping.describe())
        except Exception as exc:               # never leave teleop blocked
            self.console.line('{} перевірка на підставці: помилка {}'.format(stamp(), exc))
        finally:
            if test.monitor is not None:
                try:
                    test.monitor.stop(wait=False)
                except Exception as exc:       # the streams stay on: only bandwidth, never the keys
                    self.console.line('{} RC_CHANNELS / SERVO_OUTPUT_RAW не вимкнено: {}'.format(stamp(), exc))
            with self._lock:
                self._stand = None
                if self._line is not None:
                    self._close_locked()
            self._replan()

    def _fix_key(self):
        """P: the minimal parameter changes that make a link loss safe; written only after «так»."""
        if self._board_blocks('P'):
            return
        with self._lock:
            audit = self._audit
        if audit is None:
            self.console.line('{} P: конфігурацію робота ще не прочитано'.format(stamp()))
            return
        if not audit.fix:
            self.console.line('{} P: {}'.format(stamp(), 'змінювати нічого не треба' if audit.level == 'safe' else
                                                'програма не знає безпечних змін для цього робота'))
            return
        text = loss_audit.fix_text(audit)                    # the same text as robot_audit (S6.10.3)
        self._ask(text[-1], lambda answer: self._apply_fix(audit, answer), lines=text[:-1], replace=True,
                  defer=False)                               # the operator's own key: asked, never held

    def _apply_fix(self, audit, answer):
        if loss_audit.confirmed(answer) and self._board_blocks('P'):      # another board came while the question was open
            return
        results = loss_audit.apply_fix(self.link, audit.fix, lambda: answer, self.journal)
        if results is not None:
            with self._lock:             # the risk question waits for the re-read, REREAD_WAIT_S at most
                self._rereading = time.perf_counter() + REREAD_WAIT_S
            timer = threading.Timer(REREAD_WAIT_S + 0.1, self._replan)
            timer.daemon = True                  # never keeps the process alive at exit
            timer.start()
            for line in loss_audit.result_lines(results):
                self.console.line(line)
            self.journal.add(INFO, 'vehicle', 'Параметри обриву записано; перечитую конфігурацію робота')
            self.vehicle.refresh()
        self._replan()

    def _on_tailscale(self, old, new):
        """S6.6 / S7 V1: a tunnel change (Tailscale direct / relay / no reply, WireGuard handshake fresh / stale)
        goes to the journal."""
        if not isinstance(new, TunnelPath):
            new = TunnelPath.from_tailscale(new)
        level = INFO if new.readiness()[0] == '✓' else WARNING
        self.journal.add(level, 'link', new.journal_text())

    # -- status ---------------------------------------------------------------------------------
    def status_lines(self):
        s = self.link.status()
        t = self.telemetry.snapshot()
        tp = self.teleop.status()
        rtt = '{:.0f} ms'.format(s.rtt_last_s * 1000) if s.rtt_last_s is not None else 'n/a'
        loss = '{:.1%}'.format(s.loss_window) if s.loss_window is not None else 'n/a'
        armed = {True: 'ARMED', False: 'DISARMED', None: 'ARMED?'}[tp.armed] + ('?' if tp.armed_stale and
                                                                                 tp.armed is not None else '')
        mode = (tp.mode or '--') + ('?' if tp.mode_stale and tp.mode else '')
        line1 = 'LINK {}  RTT {}  loss {}'.format(s.state.value, rtt, loss)
        if tp.link_quality_text:
            line1 += ' | ' + tp.link_quality_text                # S6.4: the grade and its main reasons
        watch = getattr(self, 'tailscale', None)
        ts = watch.path() if watch is not None else None
        if ts is not None and ts.short():
            line1 += ' | ' + ts.short()                          # S6.6: TS direct 35 ms / TS relay fra 120 ms
        line1 += ' | {} {}'.format(armed, mode)
        if tp.control_method == 'rc_override':
            line1 += ' | RC override'                             # S6.7.2: the method in use
            if tp.unverified:
                line1 += ' (не перевірено)'                       # S8.0: driving with an unchecked mapping
            plan = self.teleop._plan_now()
            if plan is not None and plan.mapping is not None and plan.mapping.deadband_text():
                line1 += ', ' + plan.mapping.deadband_text()      # S6.8.3: the compensation in use
        if tp.software_arm:                                      # S6.7.3: our gate, not the autopilot's arm
            line1 += ' | програмний {}'.format('DISARM' if tp.neutral_until_arm else 'ARM')
        if tp.reverse:
            line1 += ' | >>> REVERSE <<<'                     # S4.6.4: impossible to miss
        if tp.reverse_pending:
            line1 += ' | реверс зміниться, коли стіки будуть у центрі'
        if tp.battery_warning:
            line1 += ' | !!! {} !!!'.format(tp.battery_warning)  # S5.3: warning only, no action on the robot
        if tp.robot_blocked:
            line1 += ' | УВАГА: ' + tp.robot_blocked
        if tp.arm_refused:
            line1 += ' | ARM заборонено: ' + tp.arm_refused          # S6.9.1: why, until it is resolved
        if tp.deferred:
            line1 += ' | ' + tp.deferred                             # S12 B3: kept for DISARM, the robot drives on
        audit = getattr(self, '_audit', None)
        if audit is not None and audit.status_text:
            line1 += ' | ' + audit.status_text                   # S6.7.4: persistent until the audit is safe
        if tp.last_rc:                                           # S6.7.2: RC override on our channels
            sent = ' '.join('RC{} {}'.format(rc, pwm) for rc, pwm in sorted(tp.last_rc.items()))
        elif tp.last_fields:
            f = tp.last_fields
            sent = 'x {} y {} z {} r {}'.format(f['x'], f['y'], f['z'], f['r'])
        else:
            sent = '--'
        rate = ('{:.1f} Hz p95 {:.0f} ms'.format(tp.rate_hz, tp.interval_p95_s * 1000)
                if tp.rate_hz is not None and tp.interval_p95_s is not None else 'n/a')
        what = ('надсилаю' + (' нейтраль: ' + tp.output_note if tp.output_note else '')) if tp.sending \
            else 'не надсилаю: {}'.format(tp.not_sending)
        if tp.smoothing_level is not None:                       # S4.6.7: SB levels
            smooth = 'згладж. ' + smoothing_level_text(tp.smoothing_level, tp.expo or 0.0)
        else:
            smooth = 'згладж. {:.0f} %'.format(tp.smoothing * 100) if tp.smoothing is not None else 'згладж. --'
        line2 = 'THR {} STR {} -> {} | {} | {} | {}'.format(fmt_signed(tp.throttle_in), fmt_signed(tp.steering_in),
                                                              sent, smooth, rate, what)
        notes = [n for n in (tp.throttle_blocked and 'газ: ' + tp.throttle_blocked,
                             tp.steering_blocked and 'кермо: ' + tp.steering_blocked, tp.arm_blocked) if n]
        line3 = 'BAT {} V {}% | SPD {} m/s | HDG {}{}'.format(
            fmt_field(t.battery_voltage), fmt_field(t.battery_remaining, '{:.0f}'), fmt_field(t.ground_speed),
            fmt_field(t.heading, '{:.0f}'), ' | ' + '; '.join(notes) if notes else '')
        if tp.last_command:
            line3 += ' | {} {}'.format(tp.last_command, tp.last_result)
        if tp.aux:
            line3 += ' | ' + tp.aux                                # S8.4: «лампа ON · сирена off (не перевірено)»
        return [line1, line2, line3]

    # -- readiness before a ride (S6.10.6) ---------------------------------------------------------
    def readiness_facts(self):
        """robot.readiness.Facts from what teleop knows now (reusable: the R key, a later UI)."""
        s = self.link.status()
        t = self.telemetry.snapshot()
        tp = self.teleop.status()
        plan = self.teleop._plan_now()
        js = self.mapper.snapshot()
        with self._lock:
            config, audit = self._config, self._audit
        monitor = self._rc_monitor or self._ready_monitor
        snap = monitor.snapshot() if monitor is not None else None
        # S11 A3: keep last known receiver answer until proven otherwise (reconnect/monitor gap).
        if snap is not None and snap.rc_t is not None:
            self._last_rc_snap = snap
        elif self._last_rc_snap is not None:
            snap = self._last_rc_snap
        battery = tp.battery_warning
        if battery is None and t.battery_voltage.known:
            battery = '{} V, {} %'.format(fmt_field(t.battery_voltage), fmt_field(t.battery_remaining, '{:.0f}'))
        watch = getattr(self, 'tailscale', None)
        return readiness.Facts(
            link_state=s.state.value, rtt_p95_s=s.rtt_p95_s, loss=s.loss_window,
            method=plan.method if plan is not None else None, plan_why=plan.why if plan is not None else None,
            arm_refused=plan.arm_refused if plan is not None else None,
            ack_needed=plan.ack_needed if plan is not None else None,
            mapping=plan.mapping if plan is not None else None, audit=audit,
            acked=config is not None and self.ack_store.acked(config.key),
            battery_level=tp.battery_level, battery_text=battery,
            receiver=receiver_text(snap) if snap is not None else None,
            receiver_count=snap.rc_count if snap is not None and snap.rc_t is not None else None,
            foreign=self.link.foreign_controllers(readiness.FOREIGN_RECENT_S),
            joystick=js.connected, joystick_name=js.device, arm_switch=js.arm_switch,
            arm_needs_reset=js.arm_switch_needs_reset, sticks_centred=js.throttle == 0 and js.steering == 0,
            tunnel=watch.path() if watch is not None else None,
            aux=self.teleop.aux.summary() if config is not None else None,
            motor_delay=self.motor_delay.summary())

    def _stop_ready_monitor(self):
        monitor, self._ready_monitor = self._ready_monitor, None
        if monitor is not None:
            monitor.stop(wait=False)

    def _readiness_errors(self, exc):
        now = time.perf_counter()
        if now - getattr(self, '_readiness_error_t', -1e9) >= 60.0:
            self._readiness_error_t = now
            self.console.line('{} готовність не показано: {}'.format(stamp(), exc))

    def show_readiness(self, journal=False):
        lines = readiness.readiness(self.readiness_facts())
        text = readiness.text_lines(lines)
        for line in text:
            self.console.line('{} {}'.format(stamp(), line) if line is text[0] else line)
        if journal:
            self.journal.add(INFO, 'teleop', '{} {}'.format(text[0], '; '.join(str(x).strip() for x in lines)))
        return lines

    def _readiness_tick(self):
        """On connect (READINESS_DELAY_S after the first configuration; journaled once) and at the first ARM request."""
        now = time.perf_counter()
        with self._lock:
            config_t = self._config_t
        if not self._ready_shown:
            if config_t is not None and self.link.state in CONNECTED[:2]:
                if self._rc_monitor is None and self._ready_monitor is None:
                    self._ready_monitor = self._new_rc_monitor()     # RC_CHANNELS for the receiver line, any robot
                    self._ready_monitor.start(wait=False)
                monitor = self._rc_monitor or self._ready_monitor
                heard = monitor.snapshot().rc_t is not None
                if (heard and now - config_t >= READINESS_DELAY_S) or now - config_t >= READINESS_MAX_WAIT_S:
                    self._ready_shown = True
                    self.show_readiness(journal=True)
                    self._stop_ready_monitor()
        arms = self.mapper.snapshot().arm_requests
        if self._arms_seen is not None and arms != self._arms_seen:
            self._unverified_arm_note()              # S8.0: before the first ARM of each robot
        self._arms_seen = arms
        if self._ready_arm is None:
            self._ready_arm = arms
        elif arms != self._ready_arm and self._ready_arm >= 0:
            self._ready_arm = -1                     # once: the first ARM of the run
            self.console.line('{} перше ARM у цьому сеансі:'.format(stamp()))
            self.show_readiness(journal=not self._ready_shown)
            self._ready_shown = True

    # -- output dropouts (S6.8.4) -------------------------------------------------------------------
    def _sample(self, monitor, now):
        tp = self.teleop.status()
        s = self.link.status()
        snap = monitor.snapshot()
        sending = tp.sending and tp.last_rc
        return Sample(t=now, sent=dict(tp.last_rc) if sending else None,
                      sent_age_s=tp.last_sent_age_s if sending else None,
                      rc_in=snap.rc_in, rc_age_s=now - snap.rc_t if snap.rc_t else None,
                      servo=snap.servo, servo_age_s=now - snap.servo_t if snap.servo_t else None,
                      link=s.state.value, rx_silence_s=s.rx_silence_s, rtt_s=s.rtt_last_s)

    def _watch_outputs(self, stop):
        """While driving by RC override: the robot's RC inputs / outputs at 10 Hz (RcMonitor), dropouts journaled."""
        monitor = watch = None
        asked = 0.0
        try:
            while not stop.wait(1.0 / WATCH_HZ):
                now = time.perf_counter()
                plan = self.teleop._plan_now()
                with self._lock:
                    config, stand = self._config, self._stand
                active = (plan is not None and plan.method == 'rc_override' and plan.mapping is not None
                          and config is not None and stand is None and self.link.state in CONNECTED[:2])
                if not active:
                    if monitor is not None:
                        monitor.stop(wait=False)
                        monitor = watch = None
                        self._rc_monitor = None
                        self._watch_state = (None, None, None)
                    continue
                if monitor is None:
                    monitor = self._new_rc_monitor()
                    monitor.start(wait=False)
                    asked = now
                    self._rc_monitor = monitor
                rc_t = monitor.snapshot().rc_t
                if (rc_t is None or now - rc_t > MONITOR_RETRY_S) and now - asked > MONITOR_RETRY_S:
                    monitor.start(wait=False)
                    asked = now
                if watch is None or watch.mapping != plan.mapping:
                    watch = DropoutWatch(plan.mapping, config.params)
                sample = self._sample(monitor, now)
                for event in watch.update(sample):
                    self._dropout_journal(event)
                self._watch_state = (sample, watch.active_causes(), watch.outputs)
        finally:
            if monitor is not None:
                monitor.stop(wait=False)

    def _dropout_journal(self, event):
        """A dropout / gap into the journal; RCn_DZ ones (the stick passing its centre) once a minute at most."""
        if event.cause == 'rc_dz':
            now = time.perf_counter()
            if now - getattr(self, '_rc_dz_journaled', -1e9) < 60.0:
                return
            self._rc_dz_journaled = now
        self.journal.add(WARNING, 'vehicle', event.text)

    # -- recording ------------------------------------------------------------------------------
    def _rc_columns(self):
        """The S6.8.4 columns: '' when not driving by RC override."""
        sample, causes, outputs = self._watch_state
        tx, rx = self.link.recent_counts(0.1)
        s = self.link.status()
        rtt = '{:.0f}'.format(s.rtt_last_s * 1000) if s.rtt_last_s is not None else ''
        silence = '{:.0f}'.format(s.rx_silence_s * 1000) if s.rx_silence_s is not None else ''
        if sample is None:
            servo, age = self._servo_columns(time.perf_counter())
            return ['', '', servo, age, rtt, silence, tx, rx, '']

        def pairs(values, keys):
            return ' '.join('{}:{}'.format(k, values[k]) for k in keys if values and k in values)
        rcs = sorted(outputs)
        outs = sorted({o for rc in rcs for o in outputs[rc]})
        return [pairs(sample.sent, rcs), pairs(sample.rc_in, rcs), pairs(sample.servo, outs),
                '{:.0f}'.format(sample.servo_age_s * 1000) if sample.servo_age_s is not None else '',
                rtt, silence, tx, rx, ' '.join('RC{}:{}'.format(rc, c) for rc, c in sorted(causes.items()))]

    def _new_rc_monitor(self):
        """An RcMonitor that gives SERVO_OUTPUT_RAW back at --servo-rate-hz on stop (S7 C4), not off."""
        return RcMonitor(self.link, restore_hz={'SERVO_OUTPUT_RAW': self.telemetry.settings.rate_servo_hz})

    def _on_servo_message(self, msg, now):
        """S7 C4 (link thread): the target's SERVO_OUTPUT_RAW -> the motor delay and the record."""
        if msg.get_type() != 'SERVO_OUTPUT_RAW':
            return
        target = self.link.status().target
        if target is not None and msg.get_srcSystem() != target.sysid:
            return
        values = {n: getattr(msg, 'servo{}_raw'.format(n), 0) for n in range(1, 17)}
        values = {n: v for n, v in values.items() if v}
        self._servo_last = (values, now)
        self.motor_delay.on_servo(now, values)

    def _servo_columns(self, now):
        """S7 C4: servo_out / servo_age_ms from SERVO_OUTPUT_RAW when the RC-override watch has none: the motors'
        outputs (all when not known)."""
        last = self._servo_last
        if last is None:
            return '', ''
        values, t = last
        motors = self.motor_delay.motors
        shown = ' '.join('{}:{}'.format(n, v) for n, v in sorted(values.items()) if not motors or n in motors)
        return shown, '{:.0f}'.format((now - t) * 1000)

    def _record_robot(self, waited):
        """S6.10.9: the robot part of the record's name: the profile, sysidN, or None while still waiting for the
        robot (RECORD_NAME_WAIT_S at most, then «robot»)."""
        a = self.args
        target = self.link.status().target
        if getattr(a, 'profile', None) or a.settings.target_sysid or target is not None:
            return run_files.robot_label(getattr(a, 'profile', None),
                                         a.settings.target_sysid or (target.sysid if target is not None else None))
        return 'robot' if waited >= RECORD_NAME_WAIT_S else None

    def _record(self, arg, stop):
        """CSV rows at RECORD_HZ from the start; S6.10.9: a generated name waits for the robot's name (the rows of
        that wait are kept and written first), an explicit file is opened at once."""
        started = datetime.datetime.now()
        t_start = time.perf_counter()
        held, f, out = [], None, None
        period = 1.0 / RECORD_HZ
        next_t = time.perf_counter()
        try:
            while True:
                if f is None:
                    robot = 'robot' if run_files.is_explicit(arg) else self._record_robot(time.perf_counter() - t_start)
                    if robot is not None or stop.is_set():
                        f = self._record_open(arg, robot or 'robot', started)
                        if f is None:
                            return
                        out = MaskedCsv(csv.writer(f))         # S6.10.2: the text columns masked
                        out.writerow(RECORD_FIELDS)
                        for row in held:
                            out.writerow(row)
                        held = []
                if stop.is_set():
                    return
                row = self._record_row(time.perf_counter())
                if out is None:
                    held.append(row)
                else:
                    out.writerow(row)
                next_t += period
                stop.wait(max(0.0, next_t - time.perf_counter()))
        finally:
            if f is not None:
                f.close()

    def _record_open(self, arg, robot, started):
        path = run_files.record_path(arg, robot, started)
        try:
            if run_files.is_explicit(arg):
                directory = os.path.dirname(path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                f = open(path, 'w', newline='', encoding='utf-8')
            else:
                f, path = run_files.open_new(path, newline='', encoding='utf-8')
        except OSError as exc:
            self.console.line('{} --record {}: {}'.format(stamp(), path, exc))
            return None
        self.record_path = path
        self.console.line('{} запис: {}'.format(stamp(), path))
        return f

    def _record_row(self, now):
        c = self.mapper.snapshot(now)
        tp = self.teleop.status()
        t = self.telemetry.snapshot()
        fields = tp.last_fields if tp.sending and tp.last_fields else {}
        return [
            '{:.3f}'.format(now - self.t0), self.link.state.value, int(c.connected),
            '{:.3f}'.format(c.throttle), '{:.3f}'.format(c.steering), c.throttle_blocked or c.steering_blocked or '',
            int(tp.neutral_until_arm), int(tp.reverse),
            int(tp.sending and not self._teleop_closed),
            *[fields.get(k, '') for k in ('x', 'y', 'z', 'r')],
            '{:.3f}'.format(tp.last_sent_age_s) if tp.last_sent_age_s is not None else '',
            '' if tp.armed is None else int(tp.armed), tp.mode or '',
            '{:.3f}'.format(t.ground_speed.value) if t.ground_speed.known else '',
            '{:.3f}'.format(t.ground_speed.age_s) if t.ground_speed.known else '',
            '{:.1f}'.format(t.heading.value) if t.heading.known else '',
            '{:.2f}'.format(tp.rate_hz) if tp.rate_hz else '',
            '{:.1f}'.format(tp.interval_p95_s * 1000) if tp.interval_p95_s else '',
            *self._rc_columns()]

    # -- run ------------------------------------------------------------------------------------
    def _keys(self):
        while not self._quit.is_set():
            try:
                key = self.keys() if self.keys else None
            except (OSError, ValueError) as exc:
                self.console.line('{} клавіатура недоступна: {}'.format(stamp(), exc))
                return
            if key == ' ':                                       # always STOP, also while a line is typed
                self.mapper.software_stop(source=KEY_SPACE)
                with self._lock:
                    stand = self._stand
                if stand is not None:
                    stand.abort()
                self.console.line('{} Space: СТОП (нейтраль + DISARM; щоб їхати: SF: DISARM → ARM)'.format(stamp()))
            elif key in ('q', 'Q', 'й', 'Й'):                   # never typed into an answer
                self.console.line('{} q: вихід (нейтраль, без роззброєння)'.format(stamp()))
                self._quit.set()
            elif key in ('p', 'P', 'з', 'З') and self._stand is None and not self._typing():
                self._fix_key()            # also while the risk prompt waits, until a letter is typed into it
            elif key in STAND_KEYS and self._stand is None and not self._typing() and self._guess_asked():
                self._stand_key()          # S8.0: the guess question recommends S: it replaces the question
            elif key is not None and self._type(key):
                continue
            elif key in STAND_KEYS:
                self._stand_key()
            elif key in ('r', 'R', 'к', 'К'):
                try:
                    self.show_readiness()                   # S6.10.6, not while a question is open
                except Exception as exc:                    # information only: the keys (Space!) keep working
                    self._readiness_errors(exc)
            elif key is None:
                time.sleep(0.02)

    def run(self):
        self.t0 = time.perf_counter()
        a = self.args
        where = privacy.describe(a.settings, getattr(a, 'profile', None), show=getattr(a, 'show_addresses', False))
        self.console.line('{} {} (our ids {}/{}); пульт: {}; Space = СТОП, P = параметри обриву, S = підставка, '
                          'R = готовність, q = вихід'.format(stamp(), where, a.settings.gcs_sysid, a.settings.gcs_compid,
                                             a.device or 'перший знайдений'))
        if getattr(a, 'profile_hint', None):
            self.console.line('{} {}'.format(stamp(), a.profile_hint))          # S6.10.1, once per run
        self._take_lock()                                                       # S10 U4
        # S9.2: a detected profile that does not connect: one hint to detect again (no transport switch)
        self._connect_watch = watch_profile(a, self.link, lambda text: self.console.line('{} {}'.format(stamp(), text)))
        if self.keys is None:
            self.console.line('{} клавіатура консолі недоступна: Space / q не працюють (Ctrl+C = вихід)'.format(
                stamp()))
        stop_record = threading.Event()
        stop_watch = threading.Event()
        started = []
        try:
            for part in (self.poller, self.streams, self.link, self.teleop):
                part.start()
                started.append(part)
            self.vehicle.start()
            if self.tailscale is not None:
                self.tailscale.start()
            if a.record is not None:
                self._recorder = threading.Thread(target=self._record, args=(a.record, stop_record), daemon=True)
                self._recorder.start()
            self._watch_thread = threading.Thread(target=self._watch_outputs, args=(stop_watch,),
                                                  name='teleop-outputs', daemon=True)
            self._watch_thread.start()
            threading.Thread(target=self._keys, name='teleop-keys', daemon=True).start()
            end = self.t0 + a.seconds if a.seconds else None
            while not self._quit.is_set() and (end is None or time.perf_counter() < end):
                try:
                    if self.link.status().hint_code in FATAL_HINTS and self.link.state == LinkState.DISCONNECTED:
                        break
                    self._board_tick()
                    self._readiness_tick()
                    self._foreign_tick()
                except Exception as exc:                     # information only: never stops control
                    self._readiness_errors(exc)
                self.console.block(self.status_lines())
                self._quit.wait(1.0 / STATUS_HZ)
        except KeyboardInterrupt:
            self.console.line('{} Ctrl+C: вихід (нейтраль, без роззброєння)'.format(stamp()))
        finally:
            self._quit.set()
            self._stop_ready_monitor()
            self.vehicle.close()
            if self.tailscale is not None:
                self.tailscale.close()
            summary = None
            try:
                self.teleop.close()                    # also when it never started: nothing to stop
                self._teleop_closed = True
                summary = self.teleop.status()
                if a.observe_after_quit and self.teleop in started:
                    self.console.line('{} керування зупинено; спостерігаю {:.0f} с'.format(
                        stamp(), a.observe_after_quit))
                    end = time.perf_counter() + a.observe_after_quit
                    try:
                        while time.perf_counter() < end:
                            self.console.block(self.status_lines())
                            time.sleep(1.0 / STATUS_HZ)
                    except KeyboardInterrupt:
                        self.console.line('{} Ctrl+C: спостереження перервано'.format(stamp()))
            finally:
                stop_record.set()
                if self._recorder is not None:
                    self._recorder.join(2)
                stop_watch.set()                          # S6.8.4: the monitor's streams off before the link closes
                if self._watch_thread is not None:
                    self._watch_thread.join(2)
                for part in (self.streams, self.telemetry):
                    part.close()
                if self._connect_watch is not None:       # S9.2 review: no redetect hint after the run
                    self._connect_watch.close()
                self.link.close()
                self._journal_path = self.journal.file_path      # close() forgets it
                self.journal.close()
                self.poller.close()
                with self._lock:
                    lock, self._run_lock = self._run_lock, None
                if lock is not None:
                    lock.release()
        self.summary(summary)
        return self.exit_code()

    def exit_code(self):
        if not self.was_connected:
            return EXIT_NEVER_CONNECTED
        return EXIT_LOST if self.was_lost else EXIT_OK

    def summary(self, tp):
        self.console.ask_close('{} питання не відповіли: вихід'.format(stamp()) if self.console.asking else None)
        self.console.in_place = False
        lines = ['== Teleop summary ({:.1f} s)'.format(time.perf_counter() - self.t0)]
        if tp is not None:
            lines.append('sent {} MANUAL_CONTROL, {} send failures, {} skipped slots'.format(
                tp.sent, tp.send_failures, tp.skipped_slots))
            if tp.rate_hz is not None:
                lines.append('rate {:.1f} Hz, interval p50 {:.1f} ms p95 {:.1f} ms max {:.1f} ms (last 10 s)'.format(
                    tp.rate_hz, tp.interval_p50_s * 1000, tp.interval_p95_s * 1000, tp.interval_max_s * 1000))
            if tp.last_command:
                lines.append('last command {}: {}'.format(tp.last_command, tp.last_result))
        lines.append(self.motor_delay.summary().text())               # S7 C4
        if self._journal_path:
            lines.append('journal file {}'.format(self._journal_path))
        if getattr(self, 'record_path', None):
            lines.append('record file {}'.format(self.record_path))
        lines.append('Result: {}'.format({EXIT_OK: 'connected for the whole run',
                                          EXIT_NEVER_CONNECTED: 'never connected',
                                          EXIT_LOST: 'connected, but the link was lost at some point'}[
            self.exit_code()]))
        for line in lines:
            self.console.line(line)


def motor_outputs(config):
    """S7 C4: the SERVOn outputs that drive the wheels: rover motor functions, else the pass-through outputs."""
    outputs = config.outputs
    if outputs.motors:
        return tuple(sorted(o for o, _name in outputs.motors))
    return tuple(sorted(p.output for p in outputs.passthrough))


def expo_levels_arg(text):
    """--expo-levels 0,0.4,0.8 -> (0.0, 0.4, 0.8); the range is checked with the settings."""
    try:
        return parse_expo_levels(text)
    except ValueError:
        raise argparse.ArgumentTypeError('three numbers separated by commas, e.g. 0,0.4,0.8') from None


def parse_args(argv=None):
    parser = Parser(prog='pixi run teleop',
                    description='Керування роботом з пульта TX12 у консолі: рядок стану, журнал, Space — СТОП, P — '
                                'параметри обриву, S — підставка, R — готовність, q — вихід.',
                    epilog='Коди виходу: 0 — зв’язок був увесь час, 2 — не підключився, 3 — був LOST, '
                           '6 — неправильні параметри або немає пакетів. Розширені параметри: --help-advanced.')
    parser.add_argument('connection', nargs='+', help=CONNECTION_HELP.format(' | '.join(TRANSPORTS)))
    parser.add_argument('--device', default='', help="пульт: частина назви або GUID ('' — перший знайдений)")
    parser.add_argument('--seconds', type=float, default=0.0, help='час роботи, с (0 (за замовчуванням) — до q / Ctrl+C)')
    parser.add_argument('--reverse-steering', choices=('camera', 'mirror'), default=TeleopSettings.reverse_steering,
                        help='кермо при REVERSE: camera (за замовчуванням) — задня камера повертає за стіком, mirror — знак '
                             'керма навпаки (S4.6.4)')
    parser.add_argument('--journal', nargs='?', const=DEFAULT_JOURNAL_FILE, default=None, metavar='FILE',
                        help='журнал подій JSON Lines, новий файл на кожен запуск, ' + DEFAULT_JOURNAL_FILE
                             + ' (за замовчуванням)')
    parser.add_argument('--record', nargs='?', const='', default=None, metavar='FILE|DIR',
                        help='CSV-запис кожні 50 мс для вимірів; без назви або з текою — новий файл '
                             '{дата}_{час}_{робот}.csv, logs/robot (за замовчуванням), файл із назвою — як є, перезаписується (S6.10.9). '
                             'Що підвело в поїздці: pixi run ride_report ФАЙЛ.csv --journal ЖУРНАЛ.jsonl '
                             '(docs/weak_link_video.md)')
    parser.add_advanced('--arm', dest='rc_arm', choices=RC_ARM_MODES, default=TeleopSettings.rc_arm,
                        help='ARM для роботів з RC override: auto (програмний ARM, якщо виходи без ARM не '
                             'блокуються), software, autopilot (з перевірками автопілота), force (21196, питає «так» '
                             'один раз на робота; S6.8.5). DISARM завжди роззброює озброєний автопілот. auto (за замовчуванням)')
    parser.add_advanced('--force-arm', dest='arm_force', action='store_true',
                        help='ARM зі значенням 21196 в обхід перевірок автопілота (лише MANUAL_CONTROL; обійдені '
                             'проблеми — у журнал; S6.7.3)')
    parser.add_advanced('--control', choices=CONTROL_METHODS, default=TeleopSettings.control_method,
                        help='auto — з параметрів робота (функції ровера → MANUAL_CONTROL, прохідні канали → '
                             'RC_CHANNELS_OVERRIDE), manual_control, rc_override (auto (за замовчуванням); S6.7.2)')
    parser.add_advanced('--expo-max', type=float, default=JoystickSettings.expo_max,
                        help='expo з повзунком S1 угорі, 0..1 (0.8 (за замовчуванням); S4.6.5)')
    parser.add_advanced('--expo-levels', type=expo_levels_arg, default=JoystickSettings.expo_levels,
                        metavar='OFF,MID,STRONG',
                        help='expo положень SB вимк. / середній / сильний, кожне 0..1 (0,0.4,0.8 (за замовчуванням); S4.6.7)')
    parser.add_advanced('--throttle-slew', type=float, default=TeleopSettings.throttle_slew_per_s, metavar='PER_S',
                        help='найбільший приріст газу за секунду, 0..20 (0 (за замовчуванням) — вимкнено; S4.6.5)')
    parser.add_advanced('--steering-slew', type=float, default=TeleopSettings.steering_slew_per_s, metavar='PER_S',
                        help='найбільший приріст керма за секунду, 0..20 (0 (за замовчуванням) — вимкнено; S4.6.5)')
    parser.add_advanced('--battery-hysteresis', type=float, default=TelemetrySettings.battery_hysteresis_v,
                        metavar='V', help='попередження батареї: на скільки вольт на банку вище порогу, щоб рівень '
                                          'повернувся вгору, 0..0.5 (0.05 (за замовчуванням); S5.3)')
    parser.add_advanced('--battery-hold', type=float, default=TelemetrySettings.battery_hold_s, metavar='S',
                        help='попередження батареї: скільки секунд рівень має триматися, 0..60 (3 (за замовчуванням); S5.3)')
    parser.add_advanced('--tcp-stale-reconnect', type=float, default=LinkSettings.tcp_stale_reconnect_s, metavar='S',
                        help='TCP: стільки секунд нічого від робота на відкритому сокеті → закрити його (старі '
                             'команди відкинуто) і перепідключитися; 0 — вимкнено, %(default)s с (за замовчуванням)')
    parser.add_advanced('--tcp-side-connect', type=float, default=LinkSettings.tcp_side_connect_s, metavar='S',
                        help='[NEW] TCP: стільки секунд нічого від робота → нове з’єднання поруч зі старим (раз на '
                             '1 с); перше з даними від робота несе керування, інше закривається; 0 — вимкнено, '
                             '%(default)s с (за замовчуванням)')
    parser.add_advanced('--tcp-hold-silence', type=float, default=LinkSettings.tcp_hold_silence_s, metavar='S',
                        help='TCP: стільки секунд нічого від робота → одна нейтраль, далі без команд стіків, доки '
                             'робот не відповість (без черги в сокеті); 0 — вимкнено, %(default)s с (за замовчуванням)')
    parser.add_advanced('--servo-rate-hz', type=float, default=TelemetrySettings.rate_servo_hz, metavar='HZ',
                        help='[NEW] частота SERVO_OUTPUT_RAW (виходи моторів), 0..20 Гц, 0 — не просити, '
                             '%(default)s Гц (за замовчуванням). Дає колонки servo_out / servo_age_ms у --record і «затримка стік → вихід '
                             'мотора» в підсумку й готовності. Більше: точніша затримка (крок 1/частота), трафік '
                             '≈ 0.4 кбіт/с на кожен 1 Гц. Менше: менше трафіку, затримка грубіша')
    parser.add_advanced('--dscp-ef', action='store_true',
                        help='[NEW] позначати пакети MAVLink пріоритетом DSCP EF (46), відео — без позначки. '
                             'Допомагає, лише якщо роутер / тунель враховує DSCP (QoS); Windows без групової політики '
                             'QoS може позначку не ставити. Вимкнено (за замовчуванням)')
    parser.add_advanced('--gcs-heartbeat-hz', type=float, default=LinkSettings.gcs_heartbeat_hz, metavar='HZ',
                        help='[NEW] частота нашого HEARTBEAT, 0.5..10 Гц, %(default)s Гц (за замовчуванням). ArduPilot вважає '
                             '«наземна станція на зв’язку», поки приходять HEARTBEAT, MANUAL_CONTROL або '
                             'RC_CHANNELS_OVERRIDE з нашим sysid (SYSID_MYGCS); без стіків — лише HEARTBEAT. Більше: '
                             'GCS failsafe (FS_GCS_ENABLE) не спрацює від коротких втрат, трафік ≈ 0.5 кбіт/с на '
                             'кожен 1 Гц. Менше: трафіку менше, але на поганому зв’язку GCS failsafe ближче')
    parser.add_advanced('--observe-after-quit', type=float, default=0.0, metavar='S',
                        help='тримати зв’язок і запис ще S секунд після зупинки teleop, 0 (за замовчуванням)')
    rate = parser.add_advanced('--rate', type=float, default=None,
                        help='команд керування за секунду, 10..50, UDP {:g} Гц, TCP {:g} Гц (за замовчуванням). На TCP '
                             'частіші команди стають у чергу за втраченими'.format(
                                 TeleopSettings.control_rate_hz, TCP_RATE_HZ))
    rate.default_label = 'UDP {:g} Гц, TCP {:g} Гц'.format(TeleopSettings.control_rate_hz, TCP_RATE_HZ)
    parser.add_advanced('--sysid', type=int, default=0, help=SYSID_HELP)
    parser.add_advanced('--no-tailscale', '--no-tunnel-check', dest='tailscale', action='store_false',
                        help='не перевіряти тунель до робота (Tailscale: напряму / DERP; WireGuard: handshake; '
                             'кожні 30 с)')
    parser.add_advanced('--show-addresses', action='store_true', help=SHOW_ADDRESSES_HELP)
    parser.add_advanced('--redetect-hint-s', type=redetect_seconds, default=10.0, metavar='С', help=REDETECT_HELP)
    parser.add_advanced('--mapping-dir', default='', help='тека мапінгів пульта й налаштувань робота, тека '
                                                          'налаштувань робота (за замовчуванням)')
    args = parser.parse_args(argv)
    try:
        args.control_from_profile = apply_profile_control(parser, args, sys.argv[1:] if argv is None else argv,
                                                          ProfileStore(args.mapping_dir or None))
        if args.rate is not None and 'rate' in args.control_from_profile and args.rate == OLD_RATE_HZ:
            args.rate = None             # S12 F: a profile's 25 Hz was the old default: the transport's default now
        TeleopSettings(control_rate_hz=args.rate or TeleopSettings.control_rate_hz, throttle_slew_per_s=args.throttle_slew,
                       steering_slew_per_s=args.steering_slew).validate()
        JoystickSettings(expo_max=args.expo_max, expo_levels=args.expo_levels).validate()
        if args.journal is not None:
            JournalSettings(journal_file=args.journal).validate()
        if args.seconds < 0 or args.observe_after_quit < 0:
            raise ValueError('--seconds and --observe-after-quit must be >= 0')
        overrides = {'target_sysid': args.sysid, 'tcp_stale_reconnect_s': args.tcp_stale_reconnect,
                     'tcp_hold_silence_s': args.tcp_hold_silence, 'tcp_side_connect_s': args.tcp_side_connect,
                     'gcs_heartbeat_hz': args.gcs_heartbeat_hz,
                     'dscp_ef': args.dscp_ef}
        resolved = resolve(args.connection, ProfileStore(args.mapping_dir or None), **overrides)   # S6.10.1
        args.settings, args.profile, args.profile_hint = resolved.settings, resolved.name, resolved.hint
        args.detected = resolved.detected                              # S9.2
        args.profile_ident = resolved.ident                            # S17: robot.known_board
        args.rate_by_method = args.rate is None                        # S17 Auto: known once the robot is found
        if args.rate is None:
            args.rate = rate_for(args.settings.transport)
    except ValueError as exc:
        parser.error(privacy.mask(exc))
    return args


OLD_RATE_HZ = 25.0          # the default before S12 T2
TCP_RATE_HZ = 25.0          # S12 F: TCP keeps 25 Hz (40 Hz: command age p50 on the replay 3.6-5.1 s against 0.9-2.9 s)


def rate_for(transport):
    """S12 T2/F: the default MANUAL_CONTROL rate of a link: UDP 40 Hz (TeleopSettings), TCP 25 Hz."""
    return TCP_RATE_HZ if str(transport).startswith('tcp') else TeleopSettings.control_rate_hz


def given_dests(parser, argv):
    """The option dests typed on this command line (--rate 30, --rate=30, the store_true flags)."""
    words = [str(w).split('=', 1)[0] for w in argv]
    return {a.dest for a in parser._actions if a.option_strings and set(a.option_strings) & set(words)}


def apply_profile_control(parser, args, argv, store):
    """S10 U5: the control options saved in the robot's profile (Робот → Параметри керування) as this run's values,
    except the keys typed on this command line (they override for one run). Returns the dests taken from the
    profile. A value that does not fit the option raises ValueError (Ukrainian)."""
    if len(args.connection) != 1:
        return []
    try:
        profile = store.get(args.connection[0])
    except (KeyError, ValueError):
        return []
    typed = given_dests(parser, argv)
    by_dest = {a.dest: a for a in parser._actions if a.option_strings}
    taken = []
    for dest, value in profile.control:
        action = by_dest.get(dest)
        if action is None or dest in typed or dest in PROFILE_CONTROL_SKIP:
            continue
        if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
            value = bool(value) if isinstance(value, bool) else str(value).lower() in ('1', 'true', 'так')
            value = value if isinstance(action, argparse._StoreTrueAction) else not value
        elif action.type is not None:
            try:
                value = action.type(str(value))
            except (TypeError, ValueError, argparse.ArgumentTypeError) as exc:
                raise ValueError('профіль {}: {} = {!r}: {}'.format(profile.name, max(action.option_strings, key=len),
                                                                     value, exc)) from None
        if action.choices and value not in action.choices:
            raise ValueError('профіль {}: {} = {!r}: можна {}'.format(profile.name, max(action.option_strings, key=len),
                                                                   value, ', '.join(map(str, action.choices))))
        setattr(args, dest, value)
        taken.append(dest)
    return taken


# options a profile never sets (a run's own: where its files go, how long it runs)
PROFILE_CONTROL_SKIP = ('journal', 'record', 'seconds', 'observe_after_quit', 'mapping_dir', 'show_addresses')


class _ConsoleHandler(privacy.MaskedHandler):
    """robot.* log records through the Console (a direct stderr write would break the in-place block), masked."""

    def __init__(self):
        super().__init__(write=self._line)
        self.console = None

    def _line(self, text):
        if self.console is not None:
            self.console.line(text)
        else:
            sys.stderr.write(text + '\n')


def main(argv=None, write=None, keys='console', joystick_factory=None, in_place=None):
    handler = _ConsoleHandler()
    logging.getLogger('robot').addHandler(handler)
    logging.getLogger('robot').propagate = False
    try:
        try:
            args = parse_args(argv)
        except SystemExit as exc:
            return EXIT_SETUP if exc.code else EXIT_OK
        if keys == 'console':
            keys = console_keys()
        tool = TeleopTool(args, write=write, keys=keys, joystick_factory=joystick_factory, in_place=in_place)
        handler.console = tool.console
        return tool.run()
    finally:
        logging.getLogger('robot').removeHandler(handler)
        logging.getLogger('robot').propagate = True


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(errors='replace')
    except (AttributeError, ValueError):
        pass
    privacy.install_masked_errors()
    sys.exit(main())
