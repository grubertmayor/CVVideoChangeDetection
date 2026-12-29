"""User functions on a robot (S8.3): where «лампа», «сирена», ... go on this robot.

    pixi run robot_aux robot2 discover                          # what the robot already has (read-only)
    pixi run robot_aux robot2 add лампа rc 9 1100 1900          # an RC channel, off / on PWM
    pixi run robot_aux robot2 add режим_світла rc 10 1100 1500 1900          # 3 levels
    pixi run robot_aux robot2 add сирена relay 0                # MAV_CMD_DO_SET_RELAY
    pixi run robot_aux robot2 add прожектор servo 10 1000 2000 --kind analog  # MAV_CMD_DO_SET_SERVO, a range
    pixi run robot_aux robot2 add захват command 31010 0 1      # advanced: COMMAND_LONG, params per state
    pixi run robot_aux robot2 list | show лампа | remove лампа
    pixi run robot_aux robot2 check лампа                       # on the stand: states in turn, «спрацювало?»
    pixi run robot_aux robot2 --copy-from robot1 | --export FILE | --import FILE

The robot is a profile name or a connection (S6.10: addresses masked). Outputs are saved per robot identity in
aux_outputs.json next to rc_mapping.json (robot.aux_outputs); the radio control of a function is set with
`pixi run joy_probe --learn-aux NAME`. A function works from teleop at once; `check` is strongly recommended and marks
it «перевірено на підставці» (S8.0). Copied / imported functions are unverified. They stay separate from robot_setup's
--copy-from / --export / --import: the drive mapping and the functions are checked on their own, and copying the
wheels of robot1 must not bring a siren relay that is a motor output on robot2.

`add` refuses an rc channel the drive mapping uses, an ARM / mode channel (RCn_OPTION, MODE_CH) and a servo output that
drives a motor, unless --allow-special. `discover` reads the parameters and writes nothing.

Exit codes: 0 done, 1 not done (not confirmed, no such function, the check failed), 2 no robot, 6 bad arguments.
"""
if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

import dataclasses  # noqa: E402
import glob  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

from robot import aux_outputs as ao  # noqa: E402
from robot import link_loss_audit as loss_audit  # noqa: E402
from robot import privacy  # noqa: E402
from robot import vehicle_config as vc  # noqa: E402
from robot.control_input import AUX_KINDS, BUILTIN_AUX, MappingStore  # noqa: E402
from robot.link import CommandTimeout, MavLink, enum_name  # noqa: E402
from robot.mapping_transfer import known_keys, looks_like_file, write_file  # noqa: E402
from robot.mavlink_v2 import mavlink  # noqa: E402
from robot.rc_monitor import RcMonitor, diagnose  # noqa: E402
from robot.rc_override import RcMappingStore, override_message  # noqa: E402
from robot.robot_profiles import ProfileStore, resolve  # noqa: E402
from robot.autodetect import watch_profile  # noqa: E402
from robot.settings import TRANSPORTS  # noqa: E402
from tools.cli_help import (CONNECTION_HELP, MAPPING_DIR_HELP, Parser, REDETECT_HELP, SHOW_ADDRESSES_HELP,  # noqa: E402
                            SYSID_HELP, redetect_seconds)
from tools.robot_setup import CONFIG_TIMEOUT_S, masked_log_handler, wait_config  # noqa: E402

EXIT_OK, EXIT_NOT_DONE, EXIT_NO_ROBOT, EXIT_SETUP = 0, 1, 2, 6
ACTIONS = ('add', 'list', 'show', 'remove', 'check', 'discover')
FILE_FORMAT, FILE_VERSION = 'frameguard-aux-outputs', 1
PAUSE_S = 2.0                     # check: each state this long
RC_RESEND_S = 0.1                 # check: RC override of an rc output this often while a state is held
N_RELAYS = 6
CHECK_QUESTION = 'Функція {}: спрацювало? (так/ні): '
KIND_TEXT = {'toggle': 'toggle', 'hold': 'hold', 'levels': 'рівні', 'analog': 'плавно'}


def parse_args(argv=None):
    p = Parser(prog='pixi run robot_aux',
               description='Додаткові функції робота (лампа, сирена, сервопривід...): куди кожна йде на цьому '
                           'роботі — канал RC, вихід, реле або команда.',
               epilog='Приклади:\n'
                      '  pixi run robot_aux robot2 discover                    що вже є на роботі\n'
                      '  pixi run robot_aux robot2 add лампа rc 9 1100 1900    канал RC: вимк / увімк\n'
                      '  pixi run robot_aux robot2 add сирена relay 0          реле\n'
                      '  pixi run robot_aux robot2 add прожектор servo 10 1000 2000 --kind analog\n'
                      '  pixi run robot_aux robot2 check лампа                 перевірка на підставці\n'
                      '  pixi run robot_aux robot2 list | show НАЗВА | remove НАЗВА\n'
                      'Контрол на пульті: pixi run joy_probe --learn-aux НАЗВА. Коди виходу: 0 — готово, 1 — не '
                      'виконано, 2 — немає робота, 6 — неправильні параметри. Розширені: --help-advanced.')
    p.add_argument('words', nargs='+', metavar='РОБОТ ДІЯ',
                   help=CONNECTION_HELP.format(' | '.join(TRANSPORTS)) + '; дія: ' + ' | '.join(ACTIONS))
    p.add_argument('--kind', choices=AUX_KINDS, default=None,
                   help='NEW. add: analog — плавне значення (повзунок): два PWM — мін і макс; toggle / hold / levels — '
                        'стани (як контрол на пульті)')
    p.add_argument('--copy-from', default='', metavar='ДЖЕРЕЛО',
                   help='NEW. скопіювати функції іншого робота: профіль, підключення або файл --export (не перевірені)')
    p.add_argument('--export', default='', metavar='ФАЙЛ',
                   help='NEW. записати функції цього робота у файл, без адрес; робот не потрібен')
    p.add_argument('--import', dest='import_file', default='', metavar='ФАЙЛ',
                   help='NEW. функції з файлу --export (не перевірені)')
    p.add_advanced('--allow-special', action='store_true',
                   help='NEW. add: дозволити канал / вихід керування, ARM або режиму (з попередженням)')
    p.add_advanced('--stop-off', action='store_true',
                   help='NEW. add: СТОП (Пробіл) і DISARM вимикають цю функцію (захват, механізм). Ні (за замовчуванням): '
                        'світло лишається')
    p.add_advanced('--not-when-disarmed', action='store_true',
                   help='NEW. add: не надсилати, поки робот не озброєний. Надсилається завжди (за замовчуванням) (світло на '
                        'стоянці)')
    p.add_advanced('--on-link-loss', choices=[x for x in ao.LINK_LOSS if x], default='',
                   help='NEW. add: що, на вашу думку, робот робить з функцією при обриві: hold — тримає, off — '
                        'вимикає, trim — нейтраль, unknown. Лише для довідки й аудиту; за типом виходу (за замовчуванням)')
    p.add_advanced('--startup', type=float, default=None, metavar='ЧАСТКА',
                   help='NEW. add: стан, який надіслати при підключенні: 0 — вимк, 1 — увімк, 0.5 — середина / '
                        'середній рівень, 0..1. Не надсилати (за замовчуванням) (робот лишається як був)')
    p.add_advanced('--pause', type=float, default=PAUSE_S,
                   help='check: скільки тримати кожен стан, 0.2..10 с, {:.0f} (за замовчуванням)'.format(PAUSE_S))
    p.add_advanced('--sysid', type=int, default=0, help=SYSID_HELP)
    p.add_advanced('--mapping-dir', default='', help=MAPPING_DIR_HELP)
    p.add_advanced('--show-addresses', action='store_true', help=SHOW_ADDRESSES_HELP)
    p.add_advanced('--redetect-hint-s', type=redetect_seconds, default=10.0, metavar='С', help=REDETECT_HELP)
    args = p.parse_intermixed_args(argv)
    try:
        _split(args)
        resolved = resolve(args.connection, ProfileStore(args.mapping_dir or None), target_sysid=args.sysid)
        args.settings, args.profile, args.profile_hint = resolved.settings, resolved.name, resolved.hint
        args.detected = resolved.detected                              # S9.2
        args.robot = args.profile or ' '.join(args.connection)
    except ValueError as exc:
        p.error(privacy.mask(exc))
    return args


def _split(args):
    """args.connection / action / rest from the words; ValueError (Ukrainian) for a wrong combination."""
    words = list(args.words)
    at = next((i for i, w in enumerate(words) if w in ACTIONS), None)
    transfer = [x for x in (args.copy_from, args.export, args.import_file) if x]
    if len(transfer) > 1:
        raise ValueError('--copy-from, --export і --import — по одному')
    if at is None and not transfer:
        raise ValueError('потрібна дія: {} (або --copy-from / --export / --import)'.format(' | '.join(ACTIONS)))
    if at is not None and transfer:
        raise ValueError('--copy-from / --export / --import ідуть без дії')
    args.connection = words[:at] if at is not None else words
    args.action = words[at] if at is not None else None
    args.rest = words[at + 1:] if at is not None else []
    if not args.connection:
        raise ValueError('спершу робот: назва профілю або підключення')
    add_only = (args.kind, args.allow_special and not args.import_file and not args.copy_from, args.stop_off,
                args.not_when_disarmed, args.on_link_loss, args.startup is not None)
    if args.action != 'add' and any(add_only):
        raise ValueError('--kind, --stop-off, --not-when-disarmed, --on-link-loss і --startup — лише для add')
    if args.action == 'add':
        if len(args.rest) < 2:
            raise ValueError('add НАЗВА ТИП НОМЕР [PWM...], наприклад add лампа rc 9 1100 1900')
        args.output = ao.parse_output(args.rest[0], args.rest[1:], kind=args.kind, **_options(args))
    elif args.action in ('show', 'remove', 'check'):
        if len(args.rest) != 1:
            raise ValueError('{} НАЗВА — одна функція'.format(args.action))
        ao.check_name(args.rest[0])
    elif args.action is not None and args.rest:
        raise ValueError('{} — без аргументів'.format(args.action))
    if not 0.2 <= args.pause <= 10:
        raise ValueError('--pause має бути 0.2..10 с')
    if args.import_file and not os.path.isfile(args.import_file):
        raise ValueError('файл {} не знайдено'.format(args.import_file))


def _options(args):
    out = {'stop_off': args.stop_off, 'when_disarmed': not args.not_when_disarmed, 'on_link_loss': args.on_link_loss}
    if args.startup is not None:
        out['startup'] = args.startup
    return out


def main(argv=None, ask=input, say=print):
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    raw_say, raw_ask = say, ask

    def say(text):                   # S6.10.2: masked (--show-addresses: the console of this run only)
        raw_say(privacy.mask(text, show=args.show_addresses))

    def ask(question):
        return raw_ask(privacy.mask(question, show=args.show_addresses))
    release = masked_log_handler(say)
    try:
        return _main(args, ask, say)
    finally:
        release()


def _main(args, ask, say):
    if args.profile_hint:
        say(args.profile_hint)
    store = ao.AuxOutputStore(args.mapping_dir or None)
    if args.export:
        return _export(args, store, ask, say)
    source = None
    if args.copy_from or args.import_file:
        try:
            source = _source(args.copy_from or args.import_file, args.mapping_dir or None, args.sysid)
        except ValueError as exc:
            say('Не скопійовано: {}'.format(exc))
            return EXIT_NOT_DONE
    link = MavLink(args.settings)
    watch = vc.VehicleConfigWatch(link, cache=vc.ConfigCache(args.mapping_dir or None),
                                  identity=vc.IdentityStore(args.mapping_dir or None))
    got = []
    watch.subscribe(got.append)
    connect_watch = watch_profile(args, link, say)        # S9.2: detected profile, no connection
    link.start()
    watch.start()
    try:
        config = wait_config(got, link)
        if config is None:
            say('Робота не знайдено або конфігурацію не прочитано за {:.0f} с'.format(CONFIG_TIMEOUT_S))
            return EXIT_NO_ROBOT
        robot = Robot(args, config, store, RcMappingStore(args.mapping_dir or None).load(config.key), link)
        try:
            return _act(robot, args, source, ask, say)
        except ValueError as exc:              # aux_outputs.json unreadable: nothing written
            say('Не збережено: {}'.format(exc))
            return EXIT_NOT_DONE
    finally:
        watch.close()
        if connect_watch is not None:          # S9.2 review: no redetect hint after the run
            connect_watch.close()
        link.close()


def _act(robot, args, source, ask, say):
    if source is not None:
        return _copy(robot, source, ask, say)
    if args.action == 'add':
        return _add(robot, args.output, ask, say)
    if args.action == 'list':
        return _list(robot, say)
    if args.action == 'show':
        return _show(robot, args.rest[0], say)
    if args.action == 'remove':
        return _remove(robot, args.rest[0], ask, say)
    if args.action == 'check':
        return _check(robot, args.rest[0], ask, say)
    return _discover(robot, say)


@dataclasses.dataclass
class Robot:
    args: object
    config: object
    store: object
    drive: object                 # RcMapping of this robot or None
    link: object = None

    @property
    def key(self):
        return self.config.key

    @property
    def name(self):
        return self.args.robot

    def outputs(self):
        return self.store.load(self.key)

    def check(self, output):
        """check_output against this robot (warnings, ValueError)."""
        return ao.check_output(output, self.drive, self.config.params, self.args.allow_special,
                               self.config.outputs.method)


def controls(folder):
    """{function name: [(device name, label, kind)]} of every joystick mapping on this PC (S8.3 list)."""
    store = MappingStore(folder)
    out = {}
    for path in sorted(glob.glob(os.path.join(store.folder, 'joystick_*.json'))):
        guid = os.path.basename(path)[len('joystick_'):-len('.json')]
        m = store.load(guid)
        if m is None:
            continue
        labels = m.labels()
        for name in m.aux_names():
            if name not in BUILTIN_AUX:
                out.setdefault(name, []).append((m.name or guid, labels.get(name, '?'), m.aux_kind(name)))
    return out


def _folder(args):
    from robot.settings import default_robot_settings_dir
    return args.mapping_dir or default_robot_settings_dir()


def check_hint(robot, name):
    return ('Можна користуватися одразу (у стані «не перевірено»). Дуже рекомендовано перевірити на підставці: '
            'pixi run robot_aux {} check {}'.format(robot.name, name))


def _add(robot, output, ask, say):
    try:
        warnings = robot.check(output)
    except ValueError as exc:
        say('Не збережено: {}'.format(exc))
        return EXIT_SETUP
    if robot.drive is None and output.type in ('rc', 'servo'):
        say('Увага: схему керування колесами для цього робота ще не збережено (robot_setup): чи не мотор цей канал / '
            'вихід, програма не знає')
    for line in warnings:
        say(line)
    output = dataclasses.replace(output, special=bool(warnings))
    existing = robot.outputs().get(output.name)
    if existing is not None:
        say('Зараз {}: {} ({})'.format(output.name, existing.describe(), existing.origin()))
        if existing.verified and not loss_audit.confirmed(ask('Замінити перевірену функцію? Введіть «так»: ')):
            say('Не змінено')
            return EXIT_NOT_DONE
    robot.store.save(robot.key, output)
    say('Збережено для {}: {} → {} ({})'.format(robot.name, output.name, output.describe(), output.origin()))
    say('Файл: ' + robot.store.path)
    bound = controls(_folder(robot.args)).get(output.name)
    if not bound:
        say('На пульті цю функцію ще не призначено: pixi run joy_probe --learn-aux {}'.format(output.name))
    for _device, label, kind in bound or ():
        why = ao.compatible(kind, output)
        if why:
            say('Увага: пульт ({} {}): {}'.format(label, kind, why))
    say(check_hint(robot, output.name))
    return EXIT_OK


def _flags(output):
    parts = []
    if not output.when_disarmed:
        parts.append('лише коли озброєно')
    if output.stop_off:
        parts.append('СТОП / DISARM вимикає')
    if output.startup is not None:
        parts.append('при підключенні {:.0f} %'.format(output.startup * 100))
    if output.on_link_loss:
        parts.append('при обриві: ' + ao.LINK_LOSS_TEXT[output.on_link_loss])
    return parts


def _list(robot, say):
    outputs = robot.outputs()
    bound = controls(_folder(robot.args))
    if not outputs and not bound:
        say('Для {} додаткових функцій немає. Що є на роботі: pixi run robot_aux {} discover'.format(
            robot.name, robot.name))
        return EXIT_OK
    say('Додаткові функції {} ({}):'.format(robot.name, robot.key))
    for name in sorted(outputs):
        output = outputs[name]
        controls_text = '; '.join('пульт: {} ({})'.format(label, kind) for _d, label, kind in bound.get(name, ())) \
            or 'на пульті не призначено (pixi run joy_probe --learn-aux {})'.format(name)
        say('  {}: {}; {}; {}{}'.format(name, output.describe(), output.origin(), controls_text,
                                       ''.join('; ' + f for f in _flags(output) if not f.startswith('при обриві'))))
        say('    при обриві зв’язку: ' + ao.link_loss(output, robot.config.params)[1])      # S8.5
        if not output.verified:
            say('    перевірте на підставці: pixi run robot_aux {} check {}'.format(robot.name, name))
    for name in sorted(set(bound) - set(outputs)):
        say('  {}: не налаштовано на цьому роботі ({}); pixi run robot_aux {} add {} ...'.format(
            name, '; '.join('пульт: {} ({})'.format(label, kind) for _d, label, kind in bound[name]), robot.name, name))
    say('Файл: ' + robot.store.path)
    return EXIT_OK


def _show(robot, name, say):
    output = robot.outputs().get(name)
    if output is None:
        say('Функції {} для {} немає (pixi run robot_aux {} list)'.format(name, robot.name, robot.name))
        return EXIT_NOT_DONE
    say('{}: {} — {}'.format(name, ao.TYPE_TEXT[output.type], output.describe()))
    say('  {}'.format(output.origin()))
    say('  коли не озброєно: {}'.format('так' if output.when_disarmed else 'ні (лише коли озброєно)'))
    say('  СТОП / DISARM: {}'.format('вимикає' if output.stop_off else 'не змінює'))
    say('  при підключенні: {}'.format('не надсилається' if output.startup is None else
                                       '{:.0f} %'.format(output.startup * 100)))
    say('  при обриві зв’язку: ' + ao.link_loss(output, robot.config.params)[1])    # S8.5 (with yours, if set)
    return EXIT_OK


def _remove(robot, name, ask, say):
    output = robot.outputs().get(name)
    if output is None:
        say('Функції {} для {} немає'.format(name, robot.name))
        return EXIT_NOT_DONE
    if not loss_audit.confirmed(ask('Прибрати {} ({}) з {}? Введіть «так»: '.format(name, output.describe(),
                                                                                     robot.name))):
        say('Не змінено')
        return EXIT_NOT_DONE
    robot.store.remove(robot.key, name)
    say('Прибрано. Контрол на пульті лишився (joy_probe --aux-remove {}, щоб прибрати й його)'.format(name))
    return EXIT_OK


# -- check on the stand -----------------------------------------------------------------------------------------------
def check_shares(output):
    """The states to go through: discrete 1 .. n-1 then off; analog 0, 50, 100 %, then 0."""
    n = output.states()
    if n is None:
        return [0.0, 0.5, 1.0, 0.0]
    return [k / (n - 1) for k in range(1, n)] + [0.0]


def _result(ack):
    return enum_name('MAV_RESULT', ack.result).replace('MAV_RESULT_', '')


def _command(link, cmd, *params):
    try:
        return _result(link.command(cmd, *params))
    except CommandTimeout:
        return 'TIMEOUT (немає COMMAND_ACK)'


def _hold_rc(link, output, pwm, seconds):
    """RC override of the function's channel only (others untouched) for `seconds`."""
    sysid, compid = link.target_ids()
    end = time.perf_counter() + seconds
    while True:
        link.send(override_message(sysid, compid, {output.number: pwm}))
        if time.perf_counter() >= end:
            return
        time.sleep(min(RC_RESEND_S, max(0.0, end - time.perf_counter())))


def send_state(link, output, share):
    """One state of a servo / relay / command output (COMMAND_LONG with ACK): (value, result)."""
    value = output.value(share)
    if output.type == 'servo':
        return value, _command(link, ao.MAV_CMD_DO_SET_SERVO, output.number, value)
    if output.type == 'relay':
        return value, _command(link, ao.MAV_CMD_DO_SET_RELAY, output.number, value)
    return value, _command(link, output.number, *value)


def _leave_off(link, output):
    """Review S8.3: after Ctrl+C the function is sent its off state once (best effort); the text says what
    happened."""
    try:
        if output.type == 'rc':
            sysid, compid = link.target_ids()
            link.send(override_message(sysid, compid, {output.number: output.off()}))
            return 'RC{} {} надіслано'.format(output.number, output.off())
        value, result = send_state(link, output, 0.0)
        return 'вимкнено ({}: {})'.format(value, result)
    except Exception as exc:       # the operator must know the function may still be on
        return 'вимкнути не вдалося ({}): функція може лишитися ввімкненою'.format(exc)


def _failed_hint(output, robot):
    if output.type == 'relay':
        n = output.number + 1
        return ('реле {}: на роботі має бути RELAY{}_FUNCTION 1 і RELAY{}_PIN — пін виходу (pixi run robot_aux {} '
                'discover)'.format(output.number, n, n, robot.name))
    if output.type == 'servo':
        return ('вихід {}: робот відхилив DO_SET_SERVO; номер виходу 1..16, вільний (SERVO{}_FUNCTION 0) — pixi run '
                'robot_aux {} discover'.format(output.number, output.number, robot.name))
    return 'робот не прийняв команду {}: перевірте її номер і параметри'.format(output.number)


def _check(robot, name, ask, say):
    output = robot.outputs().get(name)
    if output is None:
        say('Функції {} для {} немає (pixi run robot_aux {} add ...)'.format(name, robot.name, robot.name))
        return EXIT_NOT_DONE
    link, pause = robot.link, robot.args.pause
    say('Перевірка {}: {} ({}). Робот на підставці, механізм вільний; teleop та інші програми керування закрито. '
        'Стани по черзі по {:.1f} с.'.format(name, output.describe(), output.origin(), pause))
    monitor = RcMonitor(link) if output.type in ('rc', 'servo') else None
    failed = False
    try:
        if monitor is not None:
            results = monitor.start()
            if any(r != 0 for r in results.values()):
                say('Робот не дав RC_CHANNELS / SERVO_OUTPUT_RAW: без діагностики входу й виходу')
        for share in check_shares(output):
            if output.type == 'rc':
                pwm = output.value(share)
                _hold_rc(link, output, pwm, pause)
                line, _verdict = diagnose(output.number, pwm, monitor.snapshot(), robot.config.params)
                say('  {:.0f} %: {}'.format(share * 100, line))
                continue
            value, result = send_state(link, output, share)
            text = '{} {} → {}: {}'.format(output.type if output.type != 'command' else 'команда', output.number,
                                           value if output.type != 'command' else ','.join('{:g}'.format(x)
                                                                                           for x in value), result)
            time.sleep(pause)
            if output.type == 'servo' and monitor is not None:
                servo = (monitor.snapshot().servo or {}).get(output.number)
                text += '; вихід {} {}'.format(output.number, '?' if servo is None else servo)
            say('  {:.0f} %: {}'.format(share * 100, text))
            failed = failed or result != 'ACCEPTED'
    except KeyboardInterrupt:
        say('Ctrl+C: перервано; {}; функцію не позначено перевіреною'.format(_leave_off(link, output)))
        return EXIT_NOT_DONE
    finally:
        if monitor is not None:
            monitor.stop()
    if failed:                     # review S8.3: a refused command is never «перевірено»
        say('Робот не прийняв команду: ' + _failed_hint(output, robot))
        say('Не позначено перевіреною: виправте й перевірте ще раз')
        return EXIT_NOT_DONE
    if not loss_audit.confirmed(ask(CHECK_QUESTION.format(name))):
        say('Не позначено перевіреною. Функція працює з пульта (у стані «не перевірено»); підказки: pixi run '
            'robot_aux {} discover'.format(robot.name))
        return EXIT_NOT_DONE
    robot.store.save(robot.key, dataclasses.replace(output, verified=True))
    say('Збережено: {} — перевірено на підставці'.format(name))
    return EXIT_OK


# -- discover ---------------------------------------------------------------------------------------------------------
RELAY_PARAMS = tuple('RELAY{}_{}'.format(n, s) for n in range(1, N_RELAYS + 1) for s in ('FUNCTION', 'PIN'))


def _discover(robot, say):
    params = dict(robot.config.params)
    reader = vc.ParamReader(robot.link)
    try:
        values, _failed = reader.read(RELAY_PARAMS + ('RELAY_PIN',))
    finally:
        reader.close()
    params.update(values)
    drive_rc = {c.rc for c in robot.drive.channels} if robot.drive is not None else set()
    taken = {o.number: n for n, o in robot.outputs().items() if o.type in ('rc', 'servo')}
    say('Що є на {} для додаткових функцій (лише читаю параметри):'.format(robot.name))
    if robot.drive is None:
        say('  Увага: схему керування колесами не збережено (robot_setup): які прохідні канали — мотори, невідомо')
    say('Прохідні виходи (SERVOn_FUNCTION RCINn / RCINnScaled / RCPassThru), не зайняті керуванням:')
    free = [p for p in robot.config.outputs.passthrough if p.rc not in drive_rc]
    for p in free:
        say('  вихід {} копіює RC{}{}: pixi run robot_aux {} add НАЗВА rc {} 1100 1900{}'.format(
            p.output, p.rc, ' (масштабовано)' if p.scaled else '', robot.name, p.rc,
            ' (вже: {})'.format(taken[p.rc]) if p.rc in taken else ''))
    if not free:
        say('  немає')
    say('Канали з RCn_OPTION (функцію виконує автопілот, коли канал змінюється):')
    found = False
    for rc in range(1, vc.N_RC + 1):
        option = int(params.get('RC{}_OPTION'.format(rc), 0) or 0)
        if not option:
            continue
        found = True
        if option not in ao.RC_OPTION_TEXT:
            say('  RC{}_OPTION {}{}: не для додаткових функцій (ARM, режим або керування)'.format(
                rc, option, ' — ' + ao.ARM_OPTIONS[option] if option in ao.ARM_OPTIONS else ''))
        else:
            say('  RC{}_OPTION {} — {}: pixi run robot_aux {} add НАЗВА rc {} 1100 1900'.format(
                rc, option, ao.RC_OPTION_TEXT[option], robot.name, rc))
    if not found:
        say('  немає')
    say('Реле (MAV_CMD_DO_SET_RELAY):')
    relays = 0
    for n in range(1, N_RELAYS + 1):
        function, pin = params.get('RELAY{}_FUNCTION'.format(n)), params.get('RELAY{}_PIN'.format(n))
        if function is None:
            continue
        if int(function) == 1 and pin is not None and int(pin) >= 0:
            relays += 1
            say('  реле {} (RELAY{}, пін {}): pixi run robot_aux {} add НАЗВА relay {}'.format(
                n - 1, n, int(pin), robot.name, n - 1))
        elif int(function) == 1:
            say('  RELAY{}_FUNCTION 1, але RELAY{}_PIN не задано: реле не працюватиме'.format(n, n))
    if 'RELAY1_FUNCTION' not in params and params.get('RELAY_PIN') is not None and int(params['RELAY_PIN']) >= 0:
        relays += 1
        say('  реле 0 (RELAY_PIN {}, стара прошивка): pixi run robot_aux {} add НАЗВА relay 0'.format(
            int(params['RELAY_PIN']), robot.name))
    if not relays:
        say('  налаштованих немає (RELAYn_FUNCTION 1 і RELAYn_PIN — у параметрах автопілота)')
    unused = [out for out in range(1, vc.N_SERVO + 1)
              if params.get('SERVO{}_FUNCTION'.format(out)) is not None
              and int(params['SERVO{}_FUNCTION'.format(out)]) == 0]
    say('Вільні виходи (SERVOn_FUNCTION 0), для servo (MAV_CMD_DO_SET_SERVO): {}{}'.format(
        _ranges(unused) or 'немає', '; pixi run robot_aux {} add НАЗВА servo N 1000 2000 (що підключено до виходу, '
                                    'програма не бачить)'.format(robot.name) if unused else ''))
    return EXIT_OK


def _ranges(numbers):
    """[2, 4, 5, 6, 8] -> '2, 4..6, 8'."""
    out, run = [], []
    for n in sorted(numbers):
        if run and n == run[-1] + 1:
            run.append(n)
            continue
        if run:
            out.append(_run_text(run))
        run = [n]
    if run:
        out.append(_run_text(run))
    return ', '.join(out)


def _run_text(run):
    if len(run) == 1:
        return str(run[0])
    return '{}, {}'.format(*run) if len(run) == 2 else '{}..{}'.format(run[0], run[-1])


# -- transfer ---------------------------------------------------------------------------------------------------------
def _source_keys(settings, folder):
    """known_keys plus aux-only keys of this address; one sysid when --sysid is given (review S8.3)."""
    keys = known_keys(settings, folder)
    sysid = settings.target_sysid or settings.expected_sysid
    keys += [k for k in ao.AuxOutputStore(folder).keys() if k.endswith('-' + settings.address) and k not in keys
             and (not sysid or k == 'sysid{}-{}'.format(sysid, settings.address))]
    return keys


def _source(text, folder, sysid=0):
    """(label, {name: AuxOutput}) from a file (--export) or a robot (profile / connection, no connecting). A bare
    word is never a file (review S8.3: a stray file «robot1» must not hide the profile)."""
    if looks_like_file(text):
        try:
            with open(text, encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            raise ValueError('файл {} не прочитано: {}'.format(os.path.basename(text), exc)) from None
        if not isinstance(data, dict) or data.get('format') != FILE_FORMAT:
            raise ValueError('файл {} — не функції робота (немає "format": "{}")'.format(os.path.basename(text),
                                                                                         FILE_FORMAT))
        if data.get('version') != FILE_VERSION:
            raise ValueError('файл {}: версія формату {!r}, ця програма читає лише {}'.format(
                os.path.basename(text), data.get('version'), FILE_VERSION))
        try:
            outputs = {name: ao.AuxOutput.from_json(name, entry) for name, entry in data['functions'].items()}
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError('файл {}: функції пошкоджені: {}'.format(os.path.basename(text), exc)) from None
        return os.path.basename(text), outputs
    resolved = resolve(text.split(), ProfileStore(folder), target_sysid=sysid)
    label = resolved.name or 'робот {}'.format(resolved.settings.transport)
    store = ao.AuxOutputStore(folder)
    keys = [k for k in _source_keys(resolved.settings, folder) if store.load(k)]
    if len(keys) > 1:              # review S8.3: never mix two robots' functions
        raise ValueError('за цим підключенням функції кількох роботів ({}): вкажіть --sysid'.format(', '.join(keys)))
    found = store.load(keys[0]) if keys else {}
    if not found:
        raise ValueError('для {} додаткових функцій немає (pixi run robot_aux {} add ...)'.format(label, text))
    return label, found


def _export(args, store, ask, say):
    try:
        label, outputs = _source(' '.join(args.connection), args.mapping_dir or None, args.sysid)
    except ValueError as exc:
        say('Не експортовано: {}'.format(exc))
        return EXIT_NOT_DONE
    if os.path.exists(args.export) and not loss_audit.confirmed(
            ask('Файл {} уже є. Перезаписати? Введіть «так»: '.format(args.export))):
        say('Не експортовано: файл лишився як був')
        return EXIT_NOT_DONE
    data = {'format': FILE_FORMAT, 'version': FILE_VERSION, 'robot': label,
            'functions': {name: o.to_json() for name, o in sorted(outputs.items())}}
    try:
        write_file(args.export, data)
    except OSError as exc:
        say('Не експортовано: {} ({})'.format(args.export, exc.strerror or exc))
        return EXIT_NOT_DONE
    say('Експортовано функції {}: {} → {}. Адрес, портів і uid у файлі немає. На іншому роботі: pixi run robot_aux '
        '<робот> --import {}'.format(label, ', '.join(sorted(outputs)), args.export, args.export))
    return EXIT_OK


def _copy(robot, source, ask, say):
    label, outputs = source
    existing = robot.outputs()
    saved = []
    for name, output in sorted(outputs.items()):
        copy = dataclasses.replace(output, verified=False, source='copied', copied_from=label)
        try:
            warnings = robot.check(copy)
        except ValueError as exc:
            say('{}: не скопійовано: {}'.format(name, exc))
            continue
        for line in warnings:
            say(line)
        old = existing.get(name)
        if old is not None and old.verified and not loss_audit.confirmed(ask(
                'На {} вже є перевірена {} ({}). Замінити скопійованою (не перевіреною)? Введіть «так»: '.format(
                    robot.name, name, old.describe()))):
            say('{}: лишається як була'.format(name))
            continue
        robot.store.save(robot.key, dataclasses.replace(copy, special=bool(warnings)))
        saved.append(name)
        say('Збережено для {}: {} → {} ({})'.format(robot.name, name, copy.describe(), copy.origin()))
    if not saved:
        say('Нічого не скопійовано')
        return EXIT_NOT_DONE
    for name in saved:
        say(check_hint(robot, name))
    return EXIT_OK


if __name__ == '__main__':
    privacy.install_masked_errors()
    sys.exit(main())
