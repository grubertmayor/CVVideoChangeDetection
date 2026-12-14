"""Console view of a joystick (the RadioMaster TX12 in "USB Joystick (HID)" mode): raw input, the mapped
ControlInput, and the learn / calibrate flows. Nothing is sent to a robot.

    pixi run joy_probe --list                      # devices: name, GUID, axes, buttons, hats
    pixi run joy_probe --seconds 30                # live view, 10 lines/s: raw axes (bars), buttons, hats
                                                   # and the mapped line THR / STR / ARM / conn
                                                   # / CAM main|swapped
    pixi run joy_probe --learn                     # assign throttle, steering, arm, reverse (SD), smoothing (SB),
                                                   # camera
    pixi run joy_probe --learn --with-deadman      # ... and a dead-man control
    pixi run joy_probe --calibrate                 # centre (hands off) and full range per axis
    pixi run joy_probe --device TX12               # a name part or a GUID ('' = the first device)

Mappings are saved per device GUID as joystick_<GUID>.json in the robot settings folder
(robot.settings.default_robot_settings_dir(), or --mapping-dir). Disconnects and reconnects are printed
with timestamps. Exit codes: 0 done, 2 no joystick found, 6 pysdl2 missing / bad arguments.
"""
if __name__ == '__main__':      # before sdl2 is imported: one clear line if it is missing
    from tools.robot_deps import require_sdl2
    require_sdl2()

import datetime  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from robot.control_input import (CAMERA_SWAP, IGNORED_NOTE, MAIN_FUNCTIONS, REMOVED_FUNCTIONS,  # noqa: E402
                                 REVERSE, ControlMapper, DeviceMapping, MappingStore, smoothing_level_text)
from robot.joystick import JoystickPoller  # noqa: E402
from tools.cli_help import Parser  # noqa: E402
from robot.joystick_learn import (DEADMAN, FUNCTIONS, LEFT_IN_POSITION, RADIO_NAMES, calibrate,  # noqa: E402
                                  learn_analog, learn_levels, learn_slider, learn_switch, pick_control)
from robot.settings import JoystickSettings, parse_expo_levels  # noqa: E402

EXIT_OK, EXIT_NO_DEVICE, EXIT_SETUP = 0, 2, 6
VIEW_HZ = 10
BAR = 11                          # characters per axis bar
LEVELS_TIME_FACTOR = 1.5          # --learn: SB off -> medium -> strong gets 1.5 x --learn-seconds
YES = ('', 'т', 'так', 'y', 'yes', 'д')


def stamp():
    return datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3]


def bar(value):
    """[-----|##   ] style: the centre mark, filled from the centre towards the value."""
    half = BAR // 2
    cells = [' '] * BAR
    cells[half] = '|'
    n = int(round(abs(value) * half))
    for i in range(1, n + 1):
        cells[half + i if value > 0 else half - i] = '#'
    return '[' + ''.join(cells) + ']'


def raw_line(state):
    parts = ['A{} {} {:+.2f}'.format(i, bar(v), v) for i, v in enumerate(state.axes)]
    pressed = [str(i) for i, b in enumerate(state.buttons) if b]
    parts.append('B ' + (','.join(pressed) if pressed else '-'))
    if state.hats:
        parts.append('H ' + ','.join(str(h) for h in state.hats))
    return '  '.join(parts)


def control_line(c, deadman_mapped=False):
    arm = ('on' if c.arm_switch else 'off') + ('(reset needed)' if c.arm_switch_needs_reset else '')
    dm = 'DM {} '.format('on' if c.deadman else 'off') if deadman_mapped else ''
    line = 'THR {:+.2f} STR {:+.2f} ARM {} {}conn {}'.format(
        c.throttle, c.steering, arm, dm, 'yes' if c.connected else 'no')
    if CAMERA_SWAP in c.aux:
        line += '  CAM ' + ('swapped' if c.camera_swapped else 'main')
    if REVERSE in c.aux:                                            # S4.6.6
        line += '  REV ' + ('pending' if c.reverse_pending else ('on' if c.reverse else 'off'))
    if c.smoothing_level is not None:                               # S4.6.7: SB levels
        line += '  SMOOTH ' + smoothing_level_text(c.smoothing_level, c.expo or 0.0)
    elif c.smoothing is not None:
        line += '  SMOOTH {:.0f}%'.format(c.smoothing * 100)
    other = sorted((k, v) for k, v in c.aux.items() if k not in (CAMERA_SWAP, REVERSE))
    if other:
        line += '  ' + ' '.join('{} {}'.format(k, 'on' if v else 'off') for k, v in other)
    if c.throttle_blocked:
        line += '  throttle: ' + c.throttle_blocked
    if c.steering_blocked:
        line += '  steering: ' + c.steering_blocked
    return line


def control_names(source):
    """pick_control's exclude names of a control: an axis also as a 2 / 3-position switch."""
    if source.kind in ('axis', 'axis_switch'):
        return ['axis {}'.format(source.index)] + ['axis {} as {}-position switch'.format(source.index, n)
                                                   for n in (2, 3)]
    return [source.describe()]


def same_control(a, b):
    """The same physical control (an axis read as an axis or as a switch counts as one)."""
    axis = ('axis', 'axis_switch')
    kinds_match = a.kind == b.kind or (a.kind in axis and b.kind in axis)
    return kinds_match and a.index == b.index and a.direction == b.direction


class Probe:
    def __init__(self, args, out, ask, source_factory):
        self.args, self.out, self.ask = args, out, ask
        self.settings = JoystickSettings(joystick_device=args.device or '',
                                         joystick_mapping_dir=args.mapping_dir or '',
                                         expo_levels=args.expo_levels).validate()
        self.store = MappingStore(self.settings.mapping_dir())
        self.factory = source_factory
        self.poller = JoystickPoller(source_factory, self.settings)
        self.mapper = ControlMapper(self.settings, self.store, block_at_start=False)     # a viewer, no robot
        self.mapper.attach(self.poller)
        self._rec_lock = threading.Lock()
        self._recording = None
        self.poller.subscribe('connected', self._on_connected)
        self.poller.subscribe('disconnected', self._on_disconnected)
        self.poller.subscribe('state', self._on_state)

    def _on_connected(self, info):
        self.out('{} connected: {} ({}), {} axes, {} buttons, {} hats'.format(
            stamp(), info.name, info.guid, info.axes, info.buttons, info.hats))

    def _on_disconnected(self, info, reason):
        self.out('{} disconnected: {} ({})'.format(stamp(), info.name, reason))

    def _on_state(self, state):
        with self._rec_lock:
            if self._recording is not None:
                self._recording.append(state)

    def record(self, seconds):
        with self._rec_lock:
            self._recording = []
        time.sleep(seconds)
        with self._rec_lock:
            states, self._recording = self._recording, None
        return states

    def wait_connected(self, seconds):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            if self.poller.connected:
                return True
            time.sleep(0.02)
        return self.poller.connected

    # -- modes -------------------------------------------------------------------------------------
    def list_devices(self):
        source = self.factory()
        try:
            devices = source.devices()
        finally:
            source.close()
        if not devices:
            self.out('пульт не знайдено: підключіть TX12 кабелем і виберіть "USB Joystick (HID)"')
            return EXIT_NO_DEVICE
        rows = [(d.name, d.guid, d.axes, d.buttons, d.hats) for d in devices]
        self.table(('name', 'GUID', 'axes', 'buttons', 'hats'), rows)
        return EXIT_OK

    def run(self):
        if self.args.list:
            return self.list_devices()
        self.poller.start()
        try:
            wait = min(self.args.seconds, 2.0) if self.args.seconds and not (self.args.learn or self.args.calibrate) \
                else 3.0
            if not self.wait_connected(wait):
                self.out('пульт не знайдено{}: підключіть TX12 кабелем і виберіть "USB Joystick (HID)"'.format(
                    ' ({})'.format(self.args.device) if self.args.device else ''))
                return EXIT_NO_DEVICE
            if self.args.learn:
                return self.learn()
            if self.args.calibrate:
                return self.calibrate()
            return self.live()
        except KeyboardInterrupt:
            self.out('{} interrupted'.format(stamp()))
            return EXIT_OK
        finally:
            self.poller.close()

    def live(self):
        end = time.perf_counter() + self.args.seconds if self.args.seconds else None
        ready = time.perf_counter() + 1.0                 # the mapper has the device's mapping after a read
        while not self.mapper.snapshot().connected and time.perf_counter() < ready:
            time.sleep(0.01)
        mapping, device = self.mapper.mapping, self.poller.device
        if device is None:
            where = '(пульт відключився)'
        else:
            where = self.store.path(device.guid) if mapping else 'немає (pixi run joy_probe --learn)'
        self.out('mapping: {}'.format(where))
        self.note_ignored(mapping)
        while end is None or time.perf_counter() < end:
            state = self.poller.state()
            if state is not None:
                self.out('{} {}'.format(stamp(), raw_line(state)))
            mapping = self.mapper.mapping
            self.out('{} {}'.format(stamp(), control_line(self.mapper.snapshot(),
                                                          mapping is not None and mapping.deadman is not None)))
            time.sleep(1.0 / VIEW_HZ)
        return EXIT_OK

    def learn(self):
        device = self.poller.device
        if device is None:
            self.out('пульт відключився; підключіть і запустіть ще раз')
            return EXIT_NO_DEVICE
        mapping = self.store.load(device.guid) or DeviceMapping(device.guid, device.name)
        mapping.name = device.name
        self.note_ignored(mapping)
        functions = list(FUNCTIONS)
        if self.args.with_deadman:
            functions.insert(len(functions) - 1, DEADMAN)              # before the spare camera swap
        assigned = []
        for key, label, kind, recommended in functions:
            entry = self.learn_one(key, label, kind, recommended, assigned)
            if entry is None:
                self.out('{}: пропущено'.format(label))
                kept = mapping.entry(key)
                if kept is not None:                # the file's control stays this function's (review S4.6.7)
                    assigned.extend(control_names(kept.source))
                    self.out('{}: лишається з файлу: {}'.format(label, kept.source.describe()))
                continue
            assigned.extend(control_names(entry.source))
            old = mapping.entry(key)
            # S4.6.7: what the user set in the file stays only on the same control (a new layout must not
            # inherit the old control's name or hold mode: reverse moved from the SB switch to the SD button)
            same = old is not None and same_control(old.source, entry.source)
            if same and hasattr(entry, 'button_mode') and old.button_mode:
                entry.button_mode = old.button_mode         # keep a toggle / hold the user set in the file
            if same and old.label:                              # a name the user set in the file stays
                entry.label = old.label
            elif key in RADIO_NAMES:                            # the journal's name (S4.6.6)
                entry.label = RADIO_NAMES[key]
            if entry.label:
                self.out('{}: назва в журналі: {} (інший контрол — змініть "label" у файлі)'.format(
                    label, entry.label))
            if key in MAIN_FUNCTIONS:
                setattr(mapping, key, entry)
                if key == 'smoothing_switch':
                    mapping.smoothing = None                    # the SB levels replace a slider (S4.6.5)
            else:
                mapping.aux[key] = entry
        if self.ask('Зберегти налаштування пульта? [Т/н] ').strip().lower() not in YES:
            self.out('Не збережено.')
            return EXIT_OK
        path = self.store.save(mapping)
        self.mapper.set_mapping(mapping)
        self.out('Збережено: {}'.format(path))
        return EXIT_OK

    def note_ignored(self, mapping):
        """S4.6.2: an old file's removed functions (they are dropped when the mapping is saved again)."""
        if mapping is not None and mapping.ignored:
            self.out(IGNORED_NOTE.format(', '.join(REMOVED_FUNCTIONS[k] for k in mapping.ignored)))

    def learn_one(self, key, label, kind, recommended, assigned):
        how = {'throttle': 'штовхніть стік ВПЕРЕД до упору і відпустіть',
               'steering': 'поверніть стік ВПРАВО до упору і відпустіть',
               'arm': 'перемкніть кілька разів і залиште в положенні «озброїти»',
               'deadman': 'натисніть і відпустіть',
               'reverse': 'натисніть і відпустіть',
               'smoothing_switch': 'поставте SB у положення «вимкнено» (крайнє), потримайте секунду, потім '
                                   'у середнє («середнє»), потримайте, і в інше крайнє («сильне»)',
               'smoothing': 'поставте S1 у МІНІМУМ до упору, потім повільно ведіть до МАКСИМУМУ'}.get(key, 'натисніть / перемкніть і поверніть назад')
        for _attempt in range(3):
            self.out('Не торкайтесь пульта…')
            rest = self.record(self.args.rest_seconds)
            self.out('Рухніть контролом для {}… ({}; рекомендовано: {})'.format(label, how, recommended))
            # three positions to hold in turn take longer than one move
            moved = self.record(self.args.learn_seconds * (LEVELS_TIME_FACTOR if kind == 'levels' else 1))
            pick = pick_control(rest, moved, exclude=assigned)
            if pick is None:
                self.out('Не помітив руху жодного вільного контролу; ще раз.')
                continue
            try:
                if kind == 'analog':
                    far = max(pick.values, key=lambda v: abs(v - rest[-1].axes[pick.source.index]))
                    entry = learn_analog(pick, invert=far < rest[-1].axes[pick.source.index])
                elif kind == 'slider':
                    entry = learn_slider(pick, final_state=moved[-1])
                elif kind == 'levels':
                    entry = learn_levels(pick, rest_state=rest[-1])
                else:
                    entry = learn_switch(pick, final_state=moved[-1], rest_state=rest[-1],
                                         left_in_position=key in LEFT_IN_POSITION)
            except ValueError as exc:
                self.out('Не вийшло: {}; ще раз.'.format(exc))
                continue
            text = entry.source.describe()
            if kind in ('analog', 'slider'):
                text += ', інверсія' if entry.invert else ''
            elif kind == 'levels':
                text += ', вимкнено = положення {}, сильне = положення {}'.format(entry.order[0], entry.order[2])
            else:
                text += ', увімкнено в положенні {}'.format(','.join(str(p) for p in entry.on))
            answer = self.ask('{}: {}. Так? [Т/н/п(ропустити)] '.format(label, text)).strip().lower()
            if answer in YES:
                return entry
            if answer in ('п', 's', 'skip'):
                return None
        return None

    def calibrate(self):
        device = self.poller.device
        if device is None:
            self.out('пульт відключився; підключіть і запустіть ще раз')
            return EXIT_NO_DEVICE
        self.out('Відпустіть стіки (руки геть), не торкайтесь пульта…')
        rest = self.record(self.args.rest_seconds)
        self.out('Рухайте стіки й повзунки до упорів по колу…')
        moved = self.record(self.args.learn_seconds)
        cal = calibrate(rest, moved)
        if not cal:
            self.out('Жодна вісь не пройшла діапазон; нічого не змінено.')
            return EXIT_OK
        self.table(('axis', 'min', 'center', 'max'), [(k, *('{:+.4f}'.format(v) for v in vals))
                                                       for k, vals in sorted(cal.items(), key=lambda kv: int(kv[0]))])
        if self.ask('Зберегти калібрування? [Т/н] ').strip().lower() not in YES:
            self.out('Не збережено.')
            return EXIT_OK
        mapping = self.store.load(device.guid) or DeviceMapping(device.guid, device.name)
        mapping.calibration.update(cal)
        path = self.store.save(mapping)
        self.mapper.set_mapping(mapping)
        self.out('Збережено: {}'.format(path))
        return EXIT_OK

    def table(self, header, rows):
        rows = [tuple(str(c) for c in r) for r in rows]
        widths = [max([len(str(h))] + [len(r[i]) for r in rows]) for i, h in enumerate(header)]
        self.out('  '.join(str(h).ljust(w) for h, w in zip(header, widths)).rstrip())
        self.out('  '.join('-' * w for w in widths))
        for r in rows:
            self.out('  '.join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def parse_args(argv=None):
    parser = Parser(prog='pixi run joy_probe',
                    description='Пульт (TX12): список пристроїв, живий перегляд осей і кнопок, призначення функцій '
                                '(--learn), калібрування (--calibrate).',
                    epilog='Коди виходу: 0 — готово, 2 — пульт не знайдено, 6 — немає pysdl2 або неправильні '
                           'параметри. Розширені параметри: --help-advanced.')
    parser.add_argument('--list', action='store_true', help='показати пристрої і вийти')
    parser.add_argument('--device', default='', help="частина назви або GUID ('' — перший знайдений)")
    parser.add_argument('--learn', action='store_true', help='призначити функції органам керування і зберегти')
    parser.add_argument('--calibrate', action='store_true', help='центр і хід кожної осі, потім зберегти')
    parser.add_argument('--seconds', type=float, default=30.0,
                        help='час живого перегляду, с (типово 30; 0 — до Ctrl+C)')
    parser.add_advanced('--with-deadman', action='store_true',
                        help='--learn питає ще й орган «мертвої руки» (dead-man)')
    parser.add_advanced('--mapping-dir', default='', help='де лежать joystick_<GUID>.json (типово — тека '
                                                          'налаштувань робота)')
    parser.add_advanced('--learn-seconds', type=float, default=4.0, help='--learn / --calibrate: час на рух, с '
                                                                         '(типово 4)')
    parser.add_advanced('--rest-seconds', type=float, default=1.5,
                        help='--learn / --calibrate: час «руки геть», с (типово 1.5)')
    parser.add_advanced('--expo-levels', default='0,0.4,0.8', metavar='OFF,MID,STRONG',
                        help='рівні SB у живому перегляді, як teleop --expo-levels (типово 0,0.4,0.8; S4.6.7)')
    args = parser.parse_args(argv)
    try:
        args.expo_levels = JoystickSettings(expo_levels=parse_expo_levels(args.expo_levels)).validate().expo_levels
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv=None, out=print, ask=input, source_factory=None):
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    if source_factory is None:
        from robot.joystick import SdlJoystickSource
        source_factory = SdlJoystickSource
    return Probe(args, out, ask, source_factory).run()


if __name__ == '__main__':
    import sys
    sys.exit(main(out=lambda line: print(line, flush=True)))
