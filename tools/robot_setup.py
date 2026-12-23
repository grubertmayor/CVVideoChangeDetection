"""Stand test wizard (S6.7.5): which RC channel drives which wheels, with the wheels lifted; saves the mapping.

    pixi run robot_setup tcp_client 127.0.0.1 5762
    pixi run robot_setup udp_client 100.64.0.20 14550 --channels 1,3,5,6
    pixi run robot_setup udp_client 100.64.0.20 14550 --manual direct --throttle 3 --steering 1 [--reverse 1]
    pixi run robot_setup udp_client 100.64.0.20 14550 --manual tank --left 1,3 --right 5,6 [--reverse 3,6]
    pixi run robot_setup udp_client 100.64.0.20 14550 --show | --forget
    pixi run robot_setup robot1 --from-params                                   # S9.3: no wheel moves; then --check
    pixi run robot_setup robot2 --copy-from robot1                              # S6.10.4, then --check
    pixi run robot_setup robot1 --export robot1_mapping.json                    # S6.10.5, no robot needed
    pixi run robot_setup robot2 --import robot1_mapping.json                    # as --copy-from, then --check
    pixi run robot_setup udp_client 100.64.0.20 14550 --check [--amplitude 30]
    pixi run robot_setup udp_client 100.64.0.20 14550 --check --arm force     # ARM with 21196, asks «так» once

--manual (S6.8.1) saves the channel roles the operator gives (source user, not verified), PWM per channel from
--pwm RC:MIN:TRIM:MAX, else the robot's RCn_MIN/TRIM/MAX, else 1000/1500/2000. A channel with an RCn_OPTION (an
ARM switch, ...) or the MODE_CH channel is refused unless --allow-special. --deadband 0.25 (every channel) or
--deadband 3:0.25 (repeatable): ESC dead band compensation (S6.8.3), share of the half-range 0..0.5.
--copy-from SOURCE (S6.10.4): the RC mapping of another robot (a profile name, a connection, or a file from
--export) saved for this robot as copied, not verified: it drives at once with warnings, --check is recommended (S8.0). Differences between the
robots (control method, pass-through channels, raw / scaled) are printed as warnings; a verified mapping of this
robot is replaced only after «так». The joystick mapping is not touched.
--from-params (S9.3) reads the robot's parameters (robot.mapping_from_params: SERVOn_FUNCTION, RCMAP_*, RCn_OPTION,
MODE_CH, ...) and shows up to 3 candidates with their confidence and reasons, without moving a wheel; «так» saves the
first, a number another one, as source params, not verified (it drives at once with warnings; --check recommended).
--check (S6.8.2, also right after --manual / --copy-from) drives the stored mapping in four steps (throttle forward / back, steering
right / left) and marks it verified when the wheels did what they should; otherwise it says which channel to reverse
or which roles to swap. --amplitude: the pulse as a percent of the channel's half-range (default 30, 5..60); when no
wheel turns, 45 % and then 60 % are offered. Each pulse shows the autopilot's RC input and output (RC_CHANNELS,
SERVO_OUTPUT_RAW) and where the signal stops.

Connects, reads the robot's configuration (robot.vehicle_config), then robot.stand_wizard.StandTest asks in the
console. The mapping that passes the final check is saved for this robot (robot settings folder, rc_mapping.json)
and teleop uses it from then on (--control auto / rc_override). For a manual_control robot only the directions
are checked. Ctrl+C stops at once (trim / neutral, then silence).

Exit codes: 0 mapping saved or directions right, 1 not completed, 2 no robot / no configuration, 6 bad arguments.
"""
if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

import dataclasses  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

from robot import privacy  # noqa: E402
from robot import vehicle_config as vc  # noqa: E402
from robot.link import LinkState, MavLink  # noqa: E402
from robot.mapping_transfer import compare, copied, export_data, find_source, write_file  # noqa: E402
from robot.rc_monitor import RcMonitor  # noqa: E402
from robot import link_loss_audit as loss_audit  # noqa: E402
from robot.rc_override import (FORCE_ACK_PROMPT, FORCE_ACK_SUFFIX, MAX_DEADBAND, ROLE_TEXT, ROLES, RcMappingStore,  # noqa: E402
                               manual_mapping)
from robot.robot_profiles import ProfileStore, resolve  # noqa: E402
from robot.autodetect import watch_profile  # noqa: E402
from robot.settings import RC_ARM_MODES, TRANSPORTS  # noqa: E402
from robot.stand_wizard import AMPLITUDE_RANGE, STEP_SHARE, StandTest  # noqa: E402
from tools.cli_help import (CONNECTION_HELP, MAPPING_DIR_HELP, Parser, REDETECT_HELP, SHOW_ADDRESSES_HELP,  # noqa: E402
                            SYSID_HELP, redetect_seconds)

EXIT_OK, EXIT_NOT_DONE, EXIT_NO_ROBOT, EXIT_SETUP = 0, 1, 2, 6
CONFIG_TIMEOUT_S = 30.0


ROLE_FLAGS = ('throttle', 'steering', 'left', 'right')


def channel_list(text):
    """'1,3' -> [1, 3]; ValueError for anything that is not a channel number."""
    try:
        return [int(x) for x in text.split(',') if x.strip()]
    except ValueError:
        raise ValueError('channels are numbers separated by commas, e.g. 1,3; got {!r}'.format(text)) from None


def pwm_spec(text):
    """'1:1100:1500:1900' -> (1, (1100, 1500, 1900))."""
    parts = text.split(':')
    try:
        if len(parts) != 4:
            raise ValueError
        rc, lo, mid, hi = (int(x) for x in parts)
    except ValueError:
        raise ValueError('--pwm is RC:MIN:TRIM:MAX, e.g. 1:1100:1500:1900; got {!r}'.format(text)) from None
    return rc, (lo, mid, hi)


def deadband_spec(values):
    """['0.25'] -> 0.25 (all channels); ['3:0.25', '1:0.1'] -> {3: 0.25, 1: 0.1}; [] -> None."""
    if not values:
        return None
    try:
        if len(values) == 1 and ':' not in values[0]:
            share = float(values[0])
            bad = not 0 <= share <= MAX_DEADBAND
            spec = share
        else:
            spec = {}
            for value in values:
                rc, share = value.split(':')
                spec[int(rc)] = float(share)
            bad = any(not 0 <= v <= MAX_DEADBAND for v in spec.values())
    except ValueError:
        bad = True
    if bad:
        raise ValueError('--deadband is a share 0..{0} for all channels (0.25) or RC:SHARE per channel (3:0.25); '
                         'got {1}'.format(MAX_DEADBAND, ' '.join(values)))
    return spec


def parse_args(argv=None):
    p = Parser(prog='pixi run robot_setup',
               description='Перевірка на підставці (колеса в повітрі): який канал RC що крутить; мапінг каналів '
                           'зберігається для цього робота. Також: ролі вручну, копія з іншого робота, файл.',
               epilog='Приклади:\n'
                      '  pixi run robot_setup robot1                       пошук ролей каналів\n'
                      '  pixi run robot_setup robot1 --manual direct --throttle 3 --steering 1\n'
                      '  pixi run robot_setup robot1 --check               перевірити збережений мапінг\n'
                      '  pixi run robot_setup robot2 --copy-from robot1    потім --check\n'
                      'Коди виходу: 0 — збережено / напрямки правильні, 1 — не завершено, 2 — немає робота, '
                      '6 — неправильні параметри. Розширені параметри: --help-advanced.')
    p.add_argument('connection', nargs='+', help=CONNECTION_HELP.format(' | '.join(TRANSPORTS)))
    p.add_argument('--manual', choices=sorted(ROLES), help='ролі каналів вручну (S6.8.1): direct з --throttle / '
                                                           '--steering, tank з --left / --right')
    for role in ROLE_FLAGS:
        p.add_argument('--' + role, default='', help='канал(и) RC для «{}», наприклад 1 або 1,3'.format(
            ROLE_TEXT.get(role, role)))
    p.add_argument('--reverse', default='', help='канали з реверсом, наприклад 3 або 3,6')
    p.add_argument('--check', action='store_true',
                   help='перевірити збережений (або щойно заданий) мапінг у чотири кроки')
    p.add_argument('--from-params', action='store_true',
                   help='NEW. схема з параметрів робота, без руху коліс (S9.3): до 3 варіантів із впевненістю й '
                        'причинами; «так» зберігає перший, номер — інший (не перевірено; рекомендовано --check)')
    p.add_argument('--show', action='store_true', help='показати збережений мапінг цього робота')
    p.add_argument('--forget', action='store_true', help='видалити збережений мапінг цього робота (питає «так»)')
    p.add_argument('--copy-from', default='', metavar='SOURCE',
                   help='скопіювати мапінг іншого робота: назва профілю, підключення або файл (S6.10.4)')
    p.add_argument('--export', default='', metavar='FILE',
                   help='записати мапінг цього робота у файл, без адрес (S6.10.5); робот не потрібен')
    p.add_argument('--import', dest='import_file', default='', metavar='FILE',
                   help='як --copy-from FILE: мапінг з файлу --export, не перевірений (S6.10.5)')
    p.add_advanced('--sysid', type=int, default=0, help=SYSID_HELP)
    p.add_advanced('--channels', default='', help='канали RC для пошуку, наприклад 1,3,5,6 (прохідні канали (за замовчуванням); '
                                                  'невідомий робот: 1..8, крім каналів режиму й опцій)')
    p.add_advanced('--mapping-dir', default='', help=MAPPING_DIR_HELP)
    p.add_advanced('--pulse', type=float, default=1.0, help='тривалість кожного імпульсу, 0.3..3 с, 1 (за замовчуванням)')
    p.add_advanced('--pwm', action='append', default=[], help='RC:MIN:TRIM:MAX для одного каналу (можна кілька '
                                                              'разів; RCn_MIN/TRIM/MAX робота (за замовчуванням))')
    p.add_advanced('--deadband', action='append', default=[],
                   help='мертва зона ESC: 0.25 для всіх каналів або RC:ЧАСТКА (можна кілька разів), 0..0.5 '
                        'пів-ходу (S6.8.3)')
    p.add_advanced('--allow-special', action='store_true',
                   help='дозволити канал з RCn_OPTION або MODE_CH (перемикачі ARM, режиму)')
    p.add_advanced('--amplitude', type=float, default=STEP_SHARE * 100,
                   help='імпульс, відсоток пів-ходу, {:.0f}..{:.0f}, {:.0f} (за замовчуванням)'.format(
                       AMPLITUDE_RANGE[0] * 100, AMPLITUDE_RANGE[1] * 100, STEP_SHARE * 100))
    p.add_advanced('--arm', dest='rc_arm', choices=RC_ARM_MODES, default='auto',
                   help='ARM на час перевірки, як teleop --arm: auto, software, autopilot, force (21196, питає «так» '
                        'один раз на робота; S6.8.5)')
    p.add_advanced('--with-identity', action='store_true', help='--export: також uid плати (ніколи не адресу)')
    p.add_advanced('--show-addresses', action='store_true', help=SHOW_ADDRESSES_HELP)
    p.add_advanced('--redetect-hint-s', type=redetect_seconds, default=10.0, metavar='С', help=REDETECT_HELP)
    args = p.parse_args(argv)
    try:
        resolved = resolve(args.connection, ProfileStore(args.mapping_dir or None), target_sysid=args.sysid)
        args.settings, args.profile, args.profile_hint = resolved.settings, resolved.name, resolved.hint
        args.detected = resolved.detected                              # S9.2   # S6.10.1
        args.channel_list = [int(x) for x in args.channels.split(',') if x.strip()] or None
        if args.channel_list and not all(1 <= c <= 18 for c in args.channel_list):
            raise ValueError('channels must be 1..18')
        if not 0.3 <= args.pulse <= 3:
            raise ValueError('--pulse must be 0.3..3')
        args.roles = {r: channel_list(getattr(args, r)) for r in ROLE_FLAGS if getattr(args, r)}
        args.reverse_list = channel_list(args.reverse)
        args.pwm_map = dict(pwm_spec(x) for x in args.pwm)
        args.deadband_spec = deadband_spec(args.deadband)
        if not AMPLITUDE_RANGE[0] * 100 <= args.amplitude <= AMPLITUDE_RANGE[1] * 100:
            raise ValueError('--amplitude must be {:.0f}..{:.0f}'.format(AMPLITUDE_RANGE[0] * 100,
                                                                      AMPLITUDE_RANGE[1] * 100))
        if sum((args.show, args.forget, args.check)) > 1:
            raise ValueError('--show, --forget and --check do not go together')
        args.copy_source = None
        if args.import_file:
            if args.copy_from:
                raise ValueError('--import and --copy-from do not go together')
            if not os.path.isfile(args.import_file):
                raise ValueError('файл {} не знайдено'.format(args.import_file))
            args.copy_from = os.path.abspath(args.import_file)        # a path: read as a file, never a profile
        if args.export and (args.copy_from or args.manual or args.show or args.forget or args.check):
            raise ValueError('--export goes alone (it only writes the file)')
        if args.with_identity and not args.export:
            raise ValueError('--with-identity needs --export')
        if args.copy_from:
            if args.manual or args.show or args.forget:
                raise ValueError('--copy-from does not go with --manual / --show / --forget')
            args.copy_source = find_source(args.copy_from, args.mapping_dir or None)      # S6.10.4
        if args.manual:
            if args.show or args.forget:
                raise ValueError('--manual does not go with --show / --forget')
            manual_mapping(args.manual, args.roles, args.reverse_list, args.pwm_map, allow_special=True,
                           deadband=args.deadband_spec)
        elif args.roles or args.reverse_list or args.pwm_map or args.allow_special or args.deadband:
            raise ValueError('channel roles, --reverse, --pwm, --deadband and --allow-special need --manual '
                             'direct|tank')
    except ValueError as exc:
        p.error(privacy.mask(exc))
    return args


def _force_ok(args, config, ask, say):
    """S6.8.5: --arm force needs «так» once per robot (the same record as teleop --arm force)."""
    acks = loss_audit.AckStore(args.mapping_dir or None)
    key = config.key + FORCE_ACK_SUFFIX
    if acks.acked(key):
        return True
    if not loss_audit.confirmed(ask(FORCE_ACK_PROMPT + ' ')):
        say('Примусовий ARM (21196) не підтверджено: перевірку не почато')
        return False
    acks.ack(key)
    return True


def main(argv=None, ask=input, say=print, rows=None):
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    raw_say, raw_ask = say, ask
    args.rows = rows

    def say(text):                   # S6.10.2: masked (--show-addresses: the console of this run only)
        raw_say(privacy.mask(text, show=args.show_addresses))

    def ask(question):
        return raw_ask(privacy.mask(question, show=args.show_addresses))
    release = masked_log_handler(say)
    try:
        return _main(args, ask, say)
    finally:
        release()


def wait_config(got, link, after=0, timeout_s=CONFIG_TIMEOUT_S):
    """The first complete VehicleConfig published into `got` after index `after` (robot_setup, robot_audit), or
    None (no robot, link not up, parameters not answered in time)."""
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline and not (len(got) > after and got[-1].outputs.reason.find('повторю') < 0):
        time.sleep(0.1)
    if len(got) <= after or link.state not in (LinkState.CONNECTED, LinkState.DEGRADED):
        return None
    return got[-1]


def masked_log_handler(say):
    """robot.* log records through `say` (masked) for the run; returns the function that removes it."""
    handler = privacy.MaskedHandler(write=say)
    logger = logging.getLogger('robot')
    logger.addHandler(handler)
    propagate, logger.propagate = logger.propagate, False

    def release():
        logger.removeHandler(handler)
        logger.propagate = propagate
    return release


def _main(args, ask, say):
    if args.profile_hint:
        say(args.profile_hint)                                          # S6.10.1
    if args.export:
        return _export(args, ask, say)
    link = MavLink(args.settings)
    watch = vc.VehicleConfigWatch(link, cache=vc.ConfigCache(args.mapping_dir or None),       # S6.9.1: as teleop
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
        say(vc.summary_text(config.firmware, config.outputs))
        say('Ключ робота: ' + config.key)
        store = RcMappingStore(args.mapping_dir or None)
        if args.show:
            return _show(store, config.key, say)
        if args.forget:
            return _forget(store, config.key, ask, say)
        stored = None
        if args.copy_source is not None:
            code = _copy(args, store, config, ask, say)
            if code != EXIT_OK or not args.check:
                return code
        if args.manual:
            code = _manual(args, store, config, say)
            if code != EXIT_OK or not args.check:
                return code
        if args.from_params:
            code = _from_params(args, store, config, ask, say)
            if code != EXIT_OK or not args.check:
                return code
        if args.check:
            stored = store.load(config.key)
            if stored is None:
                say('Для {} мапінгу немає: спершу --manual direct|tank ... (або перевірка без --check)'.format(
                    config.key))
                return EXIT_NOT_DONE
        # --arm is for RC override robots; a manual_control robot keeps the stand test's own rule
        arm = None if args.rc_arm == 'auto' or config.outputs.method == vc.MANUAL_CONTROL else args.rc_arm
        if arm == 'force' and not _force_ok(args, config, ask, say):
            return EXIT_NOT_DONE
        monitor = RcMonitor(link) if config.outputs.method != vc.MANUAL_CONTROL else None
        try:
            results = monitor.start() if monitor is not None else {}
            if any(r != 0 for r in results.values()):
                say('Робот не дав RC_CHANNELS / SERVO_OUTPUT_RAW ({}): без діагностики входів і виходів'.format(
                    ', '.join('{} {}'.format(k, v) for k, v in results.items())))
            test = StandTest(link, config, ask, say, pulse_s=args.pulse, share=args.amplitude / 100.0,
                             channels=args.channel_list, monitor=monitor, mapping=stored, offer_deadband=True,
                             arm=arm)
            mapping = test.run()
        except KeyboardInterrupt:
            say('Ctrl+C: зупинено (trim / нейтраль)')
            return EXIT_NOT_DONE
        finally:
            if monitor is not None:
                monitor.stop()
        if config.outputs.method == vc.MANUAL_CONTROL:
            return EXIT_OK if test.manual_ok else EXIT_NOT_DONE
        if mapping is None:
            return EXIT_NOT_DONE
        store.save(config.key, mapping)
        say('Збережено для {}: {} (teleop використовуватиме його)'.format(config.key, mapping.describe()))
        say('Файл: ' + store.path)
        return EXIT_OK
    finally:
        watch.close()
        if connect_watch is not None:          # S9.2 review: no redetect hint after the run
            connect_watch.close()
        link.close()


def _from_params(args, store, config, ask, say):
    """S9.3: the candidates from the parameters; «так» saves the first, a number another (source params, unverified)."""
    from robot.aux_outputs import AuxOutputStore
    from robot.mapping_from_params import from_params
    aux_rc = {o.number for o in AuxOutputStore(args.mapping_dir or None).load(config.key).values() if o.type == 'rc'}
    result = from_params(config.params, aux_rc)
    say('Схема з параметрів робота (колеса не рухаються):')
    for line in result.lines():
        say('  ' + line)
    if result.no_mapping_needed:
        return EXIT_OK
    if not result.candidates:
        say('Схему з параметрів не визначено: перевірка на підставці (без --from-params) або --manual')
        return EXIT_NOT_DONE
    old = store.load(config.key)
    if old is not None:
        say('Зараз збережено: {} ({}) — буде замінено'.format(old.describe(), old.origin()))
    n = len(result.candidates)
    if getattr(args, 'rows', None) is not None:
        args.rows([[c.text()] for c in result.candidates])
    answer = ask('Введіть «так», щоб зберегти варіант 1{}, або будь-що інше — нічого не зберігати: '.format(
        ', номер 2..{} — інший'.format(n) if n > 1 else '')).strip()
    if loss_audit.confirmed(answer):
        choice = result.candidates[0]
    elif answer.isdigit() and 1 <= int(answer) <= n:
        choice = result.candidates[int(answer) - 1]
    else:
        say('Не збережено')
        return EXIT_NOT_DONE
    mapping = dataclasses.replace(choice.mapping, confidence=choice.confidence, verified=False)
    store.save(config.key, mapping)
    say('Збережено для {}: {} ({}) — teleop їде з нею одразу, з попередженнями'.format(
        config.key, mapping.describe(), mapping.origin()))
    say('Дуже рекомендовано перевірку на підставці: pixi run robot_setup {} --check'.format(
        args.profile or '<робот>'))
    return EXIT_OK


def _show(store, key, say):
    mapping = store.load(key)
    if mapping is None:
        say('Для {} збереженого мапінгу немає ({})'.format(key, store.path))
        return EXIT_NOT_DONE
    say('Мапінг для {}: {} ({})'.format(key, mapping.describe(), mapping.origin()))
    for line in mapping.details():
        say('  ' + line)
    say('Файл: ' + store.path)
    return EXIT_OK


def _forget(store, key, ask, say):
    mapping = store.load(key)
    if mapping is None:
        say('Для {} збереженого мапінгу немає'.format(key))
        return EXIT_NOT_DONE
    say('Мапінг для {}: {} ({})'.format(key, mapping.describe(), mapping.origin()))
    if not loss_audit.confirmed(ask('Видалити його? Введіть «так»: ')):
        say('Не видалено')
        return EXIT_NOT_DONE
    store.delete(key)
    say('Видалено. teleop знову визначатиме канали сам (або повторіть --manual / перевірку на підставці)')
    return EXIT_OK


def _export(args, ask, say):
    """S6.10.5: the stored mapping of this robot to a file; nothing is connected."""
    try:
        source = find_source(' '.join(args.connection), args.mapping_dir or None, target_sysid=args.sysid)
    except ValueError as exc:
        say('Не експортовано: {}'.format(exc))
        return EXIT_NOT_DONE
    notes = ''
    if args.profile:
        notes = ProfileStore(args.mapping_dir or None).get(args.profile).notes
    if os.path.exists(args.export) and not loss_audit.confirmed(
            ask('Файл {} уже є. Перезаписати? Введіть «так»: '.format(args.export))):
        say('Не експортовано: файл лишився як був')
        return EXIT_NOT_DONE
    data = export_data(source, notes, with_identity=args.with_identity)
    try:
        write_file(args.export, data)
    except OSError as exc:
        say('Не експортовано: {} ({})'.format(args.export, exc.strerror or exc))
        return EXIT_NOT_DONE
    say('Експортовано мапінг {}: {} ({}) → {}'.format(source.label, source.mapping.describe(),
                                                      source.mapping.origin(), args.export))
    if args.with_identity:
        say('У файлі є uid плати ({}): з ним видно, з якого робота мапінг. Адрес і портів немає.'.format(
            ', '.join(data['identity']['keys']) or 'не прочитано'))
    else:
        say('Адрес, портів і uid плати у файлі немає. На іншому роботі: pixi run robot_setup <робот> --import {}'
            .format(args.export))
    return EXIT_OK


def _copy(args, store, config, ask, say):
    """S6.10.4: save the source's mapping for this robot as copied (unverified); warnings never block."""
    src = args.copy_source
    if config.key in src.keys:                  # any key of the source connection: its uid or its address key
        say('{} — це той самий робот ({}): копіювати нічого'.format(src.label, config.key))
        return EXIT_NOT_DONE
    say('Мапінг {}: {} ({})'.format(src.label, src.mapping.describe(), src.mapping.origin()))
    for line in src.mapping.details():
        say('  ' + line)
    name = args.profile or 'цей робот'
    if src.params is None:
        say('Параметри {} невідомі (ще не підключались цією програмою): порівнюю лише з мапінгом'.format(src.label))
    for warning in compare(src.mapping, src.label, src.params, config.outputs, name):
        say('Увага: ' + warning)
    existing = store.load(config.key)
    if existing is not None:
        say('Зараз для {}: {} ({})'.format(name, existing.describe(), existing.origin()))
        if existing.verified and not loss_audit.confirmed(
                ask('Замінити перевірений мапінг скопійованим (не перевіреним)? Введіть «так»: ')):
            say('Не змінено: лишається перевірений мапінг')
            return EXIT_NOT_DONE
    mapping = copied(src.mapping, src.label)
    store.save(config.key, mapping)
    say('Збережено для {}: {} ({})'.format(config.key, mapping.describe(), mapping.origin()))
    say('Файл: ' + store.path)
    if not args.check:
        say(check_suggestion(args))
    return EXIT_OK


def _manual(args, store, config, say):
    try:
        mapping, warnings = manual_mapping(args.manual, args.roles, args.reverse_list, args.pwm_map,
                                           params=config.params, allow_special=args.allow_special,
                                           deadband=args.deadband_spec)
    except ValueError as exc:
        say('Мапінг не збережено: {}'.format(exc))
        return EXIT_SETUP
    for line in warnings:
        say(line)
    store.save(config.key, mapping)
    say('Збережено для {}: {} ({})'.format(config.key, mapping.describe(), mapping.origin()))
    for line in mapping.details():
        say('  ' + line)
    say('Файл: ' + store.path)
    if not args.check:
        say(check_suggestion(args))
    return EXIT_OK


def check_suggestion(args):
    """S8.0: the last line after --manual / --copy-from / --import: it drives now, the check is recommended."""
    return ('teleop використовуватиме його одразу (у стані «не перевірено»). Дуже рекомендовано перевірити на '
            'підставці (колеса в повітрі): pixi run robot_setup {} --check'.format(' '.join(args.connection)))


if __name__ == '__main__':
    privacy.install_masked_errors()
    sys.exit(main())
