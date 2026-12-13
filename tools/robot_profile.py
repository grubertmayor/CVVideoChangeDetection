"""Robot profiles (S6.10.1): a name instead of an address for teleop, mav_probe and robot_setup.

    pixi run robot_profile add robot1 tcp_client 100.64.1.204 15760 [--sysid 1] [--notes "..."] [--force]
    pixi run robot_profile list
    pixi run robot_profile show robot1
    pixi run robot_profile rename robot1 rover-a
    pixi run robot_profile remove robot1

Then `pixi run teleop robot1`. Profiles live in robot_profiles.json in the robot settings folder (never in the
repository). Addresses and ports are printed masked (100.64.*.* ****). A profile is only a name: the RC mapping and
the link-loss confirmation belong to the robot itself (its board uid), so two profiles of one robot share them.

Exit codes: 0 done, 1 not done (unknown name, refused), 6 bad arguments.
"""
import argparse
import sys

from robot import privacy
from robot import robot_profiles as rp
from robot.rc_override import RcMappingStore
from robot.vehicle_config import IdentityStore

EXIT_OK, EXIT_NOT_DONE, EXIT_SETUP = 0, 1, 6
CONFIRM = ('так', 'nfr')
_SHOW = [False]                    # --show-addresses of this run          # «так» typed with the Ukrainian layout, or the same keys in the Latin one


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog='pixi run robot_profile', description=__doc__.split('\n\n')[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--mapping-dir', default='', help=argparse.SUPPRESS)       # robot settings folder (tests)
    p.add_argument('--show-addresses', action='store_true', help='показати справжні адреси й порти (лише на екрані)')
    sub = p.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add', help='додати профіль: НАЗВА ТРАНСПОРТ АДРЕСА ПОРТ (або НАЗВА tcp:АДРЕСА:ПОРТ)')
    add.add_argument('name')
    add.add_argument('connection', nargs='+')
    add.add_argument('--sysid', type=int, default=0, help='sysid робота (типово 0 — перший, що відповість)')
    add.add_argument('--notes', default='', help='примітка')
    add.add_argument('--force', action='store_true', help='замінити профіль з такою назвою')
    sub.add_parser('list', help='назви профілів і (приховані) адреси')
    show = sub.add_parser('show', help='профіль і що програма знає про його робота')
    show.add_argument('name')
    rename = sub.add_parser('rename', help='перейменувати')
    rename.add_argument('old')
    rename.add_argument('new')
    remove = sub.add_parser('remove', help='видалити (мапінг робота лишається)')
    remove.add_argument('name')
    return p.parse_args(argv)


def main(argv=None, say=print, ask=input):
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    raw_say = say

    def say(text):                   # S6.10.2: addresses masked unless --show-addresses
        raw_say(privacy.mask(text, show=args.show_addresses))
    _SHOW[0] = args.show_addresses
    store = rp.ProfileStore(args.mapping_dir or None)
    try:
        return COMMANDS[args.command](args, store, say, ask)
    except ValueError as exc:
        say('Не виконано: {}'.format(exc))
        return EXIT_NOT_DONE
    finally:
        if store.warning:
            say('Увага: ' + store.warning)


def _add(args, store, say, _ask):
    profile = rp.profile_from_words(args.name, args.connection, sysid=args.sysid, notes=args.notes)
    store.add(profile, overwrite=args.force)
    say('Профіль «{}» збережено: {}{}'.format(profile.name, profile.connection(),
                                             ', sysid {}'.format(profile.sysid) if profile.sysid else ''))
    say('Тепер: pixi run teleop {0}  (або mav_probe / robot_setup {0})'.format(profile.name))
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
    """The robot keys known for this profile's address: sysidN-uid from the identity memory (S6.9.1), and
    sysidN-address for a robot whose board uid was never read (its mapping is saved under that key)."""
    identity = IdentityStore(directory)
    slots = identity._read()
    address = profile.settings().address
    keys = [k for k in sorted(RcMappingStore(directory)._all())
            if k.endswith('-' + address) and (not profile.sysid or k == 'sysid{}-{}'.format(profile.sysid, address))]
    for slot, entry in sorted(slots.items()):
        sysid_part, _, slot_address = slot.partition('@')
        uid = entry.get('uid') if isinstance(entry, dict) else None
        if slot_address == address and uid and (not profile.sysid or sysid_part == 'sysid{}'.format(profile.sysid)):
            keys.append('{}-{}'.format(sysid_part, uid))
    return keys


def _show(args, store, say, _ask):
    p = store.get(args.name)
    say('Профіль «{}»: {}'.format(p.name, p.connection(show=_SHOW[0])))
    say('  sysid: {}'.format(p.sysid or 'перший, що відповість'))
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
    if ask('Видалити профіль? Мапінг робота лишається. Введіть «так»: ').strip().lower() not in CONFIRM:
        say('Не видалено')
        return EXIT_NOT_DONE
    store.remove(args.name)
    say('Профіль «{}» видалено'.format(args.name))
    return EXIT_OK


COMMANDS = {'add': _add, 'list': _list, 'show': _show, 'rename': _rename, 'remove': _remove}


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(errors='replace')
    except (AttributeError, ValueError):
        pass
    privacy.install_masked_errors()
    sys.exit(main())
