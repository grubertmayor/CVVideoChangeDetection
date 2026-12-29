"""Robot profiles (S6.10.1): a name instead of an address for teleop, mav_probe, robot_setup and robot_audit.

    pixi run robot_profile add robot1 100.64.0.10 14550      # S17: the type auto, the way is found when connecting
    pixi run robot_profile add robot1 auto|udp_client|udp_listen|tcp_client|tcp_listen 100.64.0.10 14550 [--notes "..."]
    pixi run robot_profile add robot1 udp 14550 [100.64.0.10 14550] [--sysid 1] [--force]      # also udpin: udpout: tcp:
    pixi run robot_profile add fc serial                      # S9.2: scans the COM ports (listening only)
    pixi run robot_profile detect robot1                      # S9.2: look now; «так» replaces an explicit type
    pixi run robot_profile list
    pixi run robot_profile show robot1
    pixi run robot_profile rename robot1 rover-a
    pixi run robot_profile remove robot1
    pixi run robot_profile export profiles.json [robot1 ...] [--with-addresses]     # S6.10.5
    pixi run robot_profile import profiles.json [--force]

Then `pixi run teleop robot1`. Profiles live in robot_profiles.json in the robot settings folder (never in the
repository). Addresses and ports are printed masked (100.64.*.* ****). A profile is only a name: the RC mapping and
the link-loss confirmation belong to the robot itself (its board uid), so two profiles of one robot share them.

export writes names, transport, sysid, notes and camera names; addresses, ports and camera URLs only with
--with-addresses (a warning: the file then tells where the robots are). import adds the profiles that have an
address; the others are listed with the command that adds them.

Exit codes: 0 done, 1 not done (unknown name, refused), 6 bad arguments.
"""
import dataclasses
import json
import os
import sys

from robot import link_loss_audit as loss_audit
from robot import autodetect
from robot import privacy
from robot.secret_arg import from_env
from robot.settings import METHOD_TITLES
from robot import robot_profiles as rp
from robot.rc_override import RcMappingStore
from robot.mapping_transfer import known_keys, write_file
from tools.cli_help import MAPPING_DIR_HELP, SYSID_HELP, Parser

EXIT_OK, EXIT_NOT_DONE, EXIT_SETUP = 0, 1, 6
_SHOW = [False]                    # --show-addresses of this run


def parse_args(argv=None):
    p = Parser(prog='pixi run robot_profile',
               description='Профілі роботів: назва замість адреси для teleop, mav_probe, robot_setup і robot_audit. '
                           'Адреси показано приховано.',
               epilog='Приклад: pixi run robot_profile add robot1 tcp_client <адреса> <порт>, потім pixi run teleop '
                      'robot1. Коди виходу: 0 — виконано, 1 — не виконано, 6 — неправильні параметри.')
    p.add_advanced('--mapping-dir', default='', help=MAPPING_DIR_HELP)
    p.add_advanced('--show-addresses', action='store_true', help='показати справжні адреси й порти (лише на екрані)')
    sub = p.add_subparsers(dest='command', required=True, title='команди', metavar='КОМАНДА',
                           parser_class=lambda **kw: Parser(advanced_flag=False, **kw))
    add = sub.add_parser('add', help='додати профіль: НАЗВА АДРЕСА ПОРТ (тип Auto: спосіб програма знайде сама), НАЗВА serial '
                                     '[COM5], або явно НАЗВА ТИП АДРЕСА ПОРТ / НАЗВА tcp:АДРЕСА:ПОРТ')
    add.add_argument('name', help='назва профілю, наприклад robot1 (літери, цифри, _ . -)')
    add.add_argument('connection', nargs='*', help='АДРЕСА ПОРТ (тип Auto), ТИП АДРЕСА ПОРТ (типи: auto, udp_client, udp_listen, tcp_client, '
                                                   'tcp_listen), tcp:АДРЕСА:ПОРТ, udp ПОРТ [АДРЕСА ПОРТ] (без аргументів — udp 14550), '
                                                   'serial [ПОРТ] (визначити)')
    add.add_argument('--sysid', type=int, default=0, help=SYSID_HELP)
    add.add_argument('--notes', default='', help='примітка')
    add.add_argument('--force', action='store_true', help='замінити профіль з такою назвою')
    detect = sub.add_parser('detect', help='визначити підключення профілю ще раз (після зміни мережі); замінює '
                                           'збережене лише після «так»')
    detect.add_argument('name')
    sub.add_parser('list', help='назви профілів і (приховані) адреси')
    show = sub.add_parser('show', help='профіль і що програма знає про його робота')
    show.add_argument('name')
    rename = sub.add_parser('rename', help='перейменувати')
    rename.add_argument('old')
    rename.add_argument('new')
    remove = sub.add_parser('remove', help='видалити (мапінг робота лишається)')
    remove.add_argument('name')
    export = sub.add_parser('export', help='записати профілі у файл (без адрес, якщо не --with-addresses)')
    export.add_argument('file')
    export.add_argument('names', nargs='*', help='лише ці профілі, всі (за замовчуванням)')
    export.add_argument('--with-addresses', action='store_true',
                        help='записати й адреси, порти, URL камер (файл покаже, де роботи)')
    imp = sub.add_parser('import', help='додати профілі з файлу export')
    imp.add_argument('file')
    imp.add_argument('--force', action='store_true', help='замінити профілі з такими назвами')
    return p.parse_args(argv)


def main(argv=None, say=print, ask=input, rows=None):
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    raw_say = say
    args.rows = rows

    def say(text):                   # S6.10.2: addresses masked unless --show-addresses
        raw_say(privacy.mask(text, show=args.show_addresses))
    _SHOW[0] = args.show_addresses
    store = rp.ProfileStore(args.mapping_dir or None)
    try:
        return COMMANDS[args.command](args, store, say, ask)
    except (OSError, ValueError) as exc:
        say('Не виконано: {}'.format(exc))
        return EXIT_NOT_DONE
    finally:
        if store.warning:
            say('Увага: ' + store.warning)


def _detect_words(words, sysid, say, ask, rows=None, **options):
    """S9.2: run the detection (the table to `say`); several robots: ask which sysid. Returns the Detection."""
    kind = autodetect.detection_words(words)
    if kind is not None and kind[0] == 'network':
        privacy.register(kind[1], kind[2])
    say('Визначаю підключення «{}» (до ~{:.0f} с)...'.format(' '.join(w for w in words if w != 'auto'),
                                                             autodetect.AutodetectSettings().timeout_s))
    detection = autodetect.detect(words, sysid=sysid, **options)
    if rows is not None:
        for probe in detection.probes:
            if probe.method != 'serial':
                privacy.register(probe.host, probe.port)
                if probe.method == 'udp':
                    privacy.register('', probe.local_port)
        rows([row[:4] + (row[5],) for row in detection.rows()])
    if detection.chosen is not None and detection.needs_sysid:
        for line in detection.table():
            say(line)
        answer = ask('Відповідає кілька роботів ({}). Введіть sysid потрібного: '.format(
            ', '.join(str(v.sysid) for v in detection.vehicles))).strip()
        if not answer.isdigit() or int(answer) not in {v.sysid for v in detection.vehicles}:
            raise ValueError('sysid не вибрано (можна вказати --sysid N)')
        detection = autodetect.choose(detection, int(answer))
    for line in detection.table():
        say(line)
    return detection


def _add(args, store, say, ask):
    details = {}
    if args.connection == ['env:FRAMEGUARD_TOOL_SECRET_1']:
        args.connection = from_env(args.connection[0]).split()
        details = json.loads(os.environ.get('FRAMEGUARD_PROFILE_DETAILS', '{}'))
    kind = autodetect.detection_words(args.connection) if args.connection else None
    if kind is not None and kind[0] == 'network' and kind[1]:              # S17: HOST PORT = the type auto
        args.connection, kind = ['auto', kind[1], str(kind[2])], None
    if kind is not None:                                                    # S9.2: serial; a port alone names who is heard
        rp.check_name(args.name)
        if not args.force and args.name in store.all():
            raise ValueError('профіль «{}» уже є; щоб замінити: --force (або robot_profile detect {})'.format(
                args.name, args.name))
        detection = _detect_words(args.connection, args.sysid, say, ask)
        profile = rp.profile_from_detection(args.name, detection, [w for w in args.connection if w != 'auto'],
                                            sysid=args.sysid, notes=args.notes)
    else:
        profile = rp.profile_from_words(args.name, args.connection, sysid=args.sysid, notes=args.notes)
    if details:
        from robot.cameras import cameras_from_json
        profile = dataclasses.replace(profile, notes=details['notes'], cameras=cameras_from_json(details['cameras']),
                                      method=str(details.get('method') or '') if profile.type == 'auto' else '')
    store.add(profile, overwrite=args.force)
    say('Профіль «{}» збережено: {}{}{}'.format(profile.name, profile.connection(show=_SHOW[0]),
                                               ', sysid {}'.format(profile.sysid) if profile.sysid else '',
                                               ' ({})'.format(profile.detected_text(show=_SHOW[0])) if profile.detected else ''))
    say('Тепер: pixi run teleop {0}  (або mav_probe / robot_setup / robot_audit {0})'.format(profile.name))
    return EXIT_OK


def _detect(args, store, say, ask):
    """S9.2: detect the profile's connection again; the saved one is replaced only after «так»."""
    old = store.get(args.name)
    words = old.typed.split() if old.typed else (
        ['serial', old.host] if old.transport == 'serial' else [old.host, str(old.port)])
    options = {}
    if old.type not in ('tcp_client', 'serial'):
        options.update(local_port=old.local_port, bind_host=old.bind_host)
        if not old.typed and not old.host:
            words = [str(old.local_port)]
    detection = _detect_words(words, old.sysid, say, ask, rows=getattr(args, 'rows', None), **options)
    if old.type == 'auto':                    # S17: it looks for the way itself; the found one is only tried first next time
        if not detection.found:
            raise rp.DetectionFailed(detection)
        method = detection.settings().method
        if store.known.get(old.ident) is not None:
            store.known.update(old.ident, method=method)
        store.add(dataclasses.replace(old, method=method), overwrite=True)
        say('Профіль «{}»: Auto · знайдено: {}'.format(old.name, METHOD_TITLES[method]))
        return EXIT_OK
    new = rp.profile_from_detection(old.name, detection, words, sysid=old.sysid, notes=old.notes)
    new = dataclasses.replace(new.with_camera_setup(old.camera_setup), control=old.control, macros=old.macros,
                              stream_options=old.stream_options)
    if new.settings() == old.settings():
        store.add(new, overwrite=True)
        say('Підключення профілю «{}» те саме: {} (час визначення оновлено)'.format(old.name, new.connection(show=_SHOW[0])))
        return EXIT_OK
    say('Було: {}{}'.format(old.connection(show=_SHOW[0]), ' ({})'.format(old.detected_text(show=_SHOW[0])) if old.detected else ''))
    say('Стане: {}'.format(new.connection(show=_SHOW[0])))
    if not loss_audit.confirmed(ask('Замінити збережене підключення? Введіть «так»: ')):
        say('Не замінено: профіль лишився як був')
        return EXIT_NOT_DONE
    store.add(new, overwrite=True)
    say('Профіль «{}» оновлено: {}'.format(old.name, new.connection(show=_SHOW[0])))
    return EXIT_OK


def _list(_args, store, say, _ask):
    profiles = store.all()
    if not profiles:
        say('Профілів немає. Додати: pixi run robot_profile add robot1 tcp_client <адреса> <порт>')
        return EXIT_OK
    width = max(len(n) for n in profiles)
    for name in sorted(profiles):
        p = profiles[name]
        say('{}  {}{}{}'.format(name.ljust(width), p.connection(show=_SHOW[0]), '  sysid {}'.format(p.sysid) if p.sysid else '',
                                '  — ' + p.notes if p.notes else ''))
    say('Файл: ' + store.path)
    return EXIT_OK


def robots_of(profile, directory=None):
    """The robot keys known for this profile's address (robot.mapping_transfer.known_keys)."""
    return known_keys(profile.settings(), directory)


def _show(args, store, say, _ask):
    p = store.get(args.name)
    say('Профіль «{}»: {}'.format(p.name, p.connection(show=_SHOW[0])))
    if p.sysid:
        say('  sysid: {} (лише щоб вибрати, якщо за цією адресою кілька роботів)'.format(p.sysid))
    if p.detected:
        say('  ' + p.detected_text(show=_SHOW[0]))                       # S9.2
    if p.notes:
        say('  примітка: ' + p.notes)
    say('  камери: {}'.format(', '.join('{} ({})'.format(c.name, c.role) for c in p.cameras) or 'немає'))
    keys = robots_of(p, args.mapping_dir or None)
    if not keys:
        say('  робот: ще не підключались (uid плати невідомий)')
    mappings = RcMappingStore(args.mapping_dir or None)
    for key in keys:
        mapping = mappings.load(key)
        say('  робот {}: мапінг RC {}'.format(key, '{} ({})'.format(mapping.describe(), mapping.origin())
                                              if mapping is not None else 'не збережено'))
    return EXIT_OK


def _rename(args, store, say, _ask):
    store.rename(args.old, args.new)
    say('Профіль «{}» тепер «{}» (мапінг робота не змінюється)'.format(args.old, args.new))
    return EXIT_OK


def _remove(args, store, say, ask):
    p = store.get(args.name)
    say('Профіль «{}»: {}'.format(p.name, p.connection(show=_SHOW[0])))
    if not loss_audit.confirmed(ask('Видалити профіль? Мапінг робота лишається. Введіть «так»: ')):
        say('Не видалено')
        return EXIT_NOT_DONE
    store.remove(args.name)
    say('Профіль «{}» видалено'.format(args.name))
    return EXIT_OK


PROFILES_FORMAT, PROFILES_VERSION = 'frameguard-robot-profiles', rp.FORMAT_VERSION


def _export(args, store, say, ask):
    profiles = store.all()
    names = args.names or sorted(profiles)
    for name in names:
        store.get(name)                               # ValueError listing the known names
    if not names:
        say('Профілів немає: експортувати нічого')
        return EXIT_NOT_DONE
    entries = {}
    for name in names:
        data = profiles[name].to_json()
        data.pop('id', None)                          # S17: what this program learned about the robot stays on this PC
        if not args.with_addresses:
            data.pop('host')
            data.pop('port')
            for key in ('local_port', 'bind_host', 'typed', 'this_pc_port'):
                data.pop(key, None)
            data['cameras'] = [dict(c, url='', hd_url='', sd_url='') for c in data['cameras']]
        entries[name] = data
    if os.path.exists(args.file) and not loss_audit.confirmed(
            ask('Файл {} уже є. Перезаписати? Введіть «так»: '.format(args.file))):
        say('Не експортовано: файл лишився як був')
        return EXIT_NOT_DONE
    try:
        write_file(args.file, {'format': PROFILES_FORMAT, 'version': PROFILES_VERSION,
                               'with_addresses': bool(args.with_addresses), 'profiles': entries})
    except OSError as exc:
        say('Не експортовано: {} ({})'.format(args.file, exc.strerror or exc))
        return EXIT_NOT_DONE
    say('Експортовано профілі: {} → {}'.format(', '.join(names), args.file))
    if args.with_addresses:
        say('УВАГА: у файлі справжні адреси й порти роботів (і URL камер). Не публікуйте його й не надсилайте '
            'стороннім.')
    else:
        say('Адрес, портів і URL камер у файлі немає: після import додайте їх (robot_profile add НАЗВА ... --force).')
    return EXIT_OK


def _import(args, store, say, _ask):
    try:
        with open(args.file, encoding='utf-8') as f:
            data = json.load(f)
    except OSError as exc:
        raise ValueError('файл {} не прочитано: {}'.format(args.file, exc.strerror or exc)) from None
    except ValueError as exc:
        raise ValueError('файл {} — не JSON: {}'.format(args.file, exc)) from None
    if not isinstance(data, dict) or data.get('format') != PROFILES_FORMAT:
        raise ValueError('файл {} — не профілі роботів (немає "format": "{}")'.format(args.file, PROFILES_FORMAT))
    if data.get('version') not in (1, PROFILES_VERSION):
        raise ValueError('файл {}: версія формату {!r}, ця програма читає лише {}'.format(
            args.file, data.get('version'), PROFILES_VERSION))
    entries = data.get('profiles') if isinstance(data.get('profiles'), dict) else {}
    added, code = [], EXIT_OK
    for name, entry in sorted(entries.items()):
        if not isinstance(entry, dict) or 'host' not in entry or 'port' not in entry:
            say('«{}»: у файлі немає адреси — додайте: pixi run robot_profile add {} {} <адреса> <порт>{}'.format(
                name, name, entry.get('type') or entry.get('transport', 'auto') if isinstance(entry, dict) else 'auto',
                ' --sysid {}'.format(entry['sysid']) if isinstance(entry, dict) and entry.get('sysid') else ''))
            code = EXIT_NOT_DONE
            continue
        try:
            privacy.register(str(entry['host']), entry['port'], name)       # masked in any error below (S6.10.2)
            rp.check_name(name)
            store.add(rp.RobotProfile.from_json(name, entry), overwrite=args.force)
            added.append(name)
        except (KeyError, TypeError, ValueError) as exc:
            say('«{}» не додано: {}'.format(name, exc))
            code = EXIT_NOT_DONE
    say('Додано профілі: {}'.format(', '.join(added) or 'жодного'))
    return code


COMMANDS = {'add': _add, 'detect': _detect, 'list': _list, 'show': _show, 'rename': _rename, 'remove': _remove, 'export': _export,
            'import': _import}


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(errors='replace')
    except (AttributeError, ValueError):
        pass
    privacy.install_masked_errors()
    sys.exit(main())
