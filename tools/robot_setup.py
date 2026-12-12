"""Stand test wizard (S6.7.5): which RC channel drives which wheels, with the wheels lifted; saves the mapping.

    pixi run robot_setup tcp_client 127.0.0.1 5762
    pixi run robot_setup udp_client 100.64.0.218 14550 --channels 1,3,5,6
    pixi run robot_setup udp_client 100.64.0.218 14550 --manual direct --throttle 3 --steering 1 [--reverse 1]
    pixi run robot_setup udp_client 100.64.0.218 14550 --manual tank --left 1,3 --right 5,6 [--reverse 3,6]
    pixi run robot_setup udp_client 100.64.0.218 14550 --show | --forget

--manual (S6.8.1) saves the channel roles the operator gives (source user, not verified), PWM per channel from
--pwm RC:MIN:TRIM:MAX, else the robot's RCn_MIN/TRIM/MAX, else 1000/1500/2000. A channel with an RCn_OPTION (an
ARM switch, ...) or the MODE_CH channel is refused unless --allow-special.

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

import argparse  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

from robot import vehicle_config as vc  # noqa: E402
from robot.link import LinkState, MavLink  # noqa: E402
from robot.rc_override import ROLES, RcMappingStore, manual_mapping  # noqa: E402
from robot.settings import TRANSPORTS, parse_connection, settings_for  # noqa: E402
from robot.stand_wizard import StandTest  # noqa: E402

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


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog='pixi run robot_setup', description=__doc__.split('\n\n')[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('connection', nargs='+', help='TRANSPORT HOST PORT ({}) or tcp:HOST:PORT / udpout:HOST:PORT'.format(
        ' | '.join(TRANSPORTS)))
    p.add_argument('--sysid', type=int, default=0, help='target vehicle sysid (default 0 = the first)')
    p.add_argument('--channels', default='', help='RC channels to try, e.g. 1,3,5,6 (default: the pass-through '
                                                  'channels; unknown robot: 1..8 except mode / option channels)')
    p.add_argument('--mapping-dir', default='', help='robot settings folder (default: the per-user one)')
    p.add_argument('--pulse', type=float, default=1.0, help='seconds of each pulse, 0.3..3 (default 1)')
    p.add_argument('--manual', choices=sorted(ROLES), help='set the channel roles by hand (S6.8.1): direct with '
                                                           '--throttle / --steering, tank with --left / --right')
    for role in ROLE_FLAGS:
        p.add_argument('--' + role, default='', help='RC channel(s) for {}, e.g. 1 or 1,3'.format(role))
    p.add_argument('--reverse', default='', help='channels to reverse, e.g. 3 or 3,6')
    p.add_argument('--pwm', action='append', default=[], help='RC:MIN:TRIM:MAX for one channel (repeatable; '
                                                              'default the robot\'s RCn_MIN/TRIM/MAX)')
    p.add_argument('--allow-special', action='store_true', help='allow an RCn_OPTION or MODE_CH channel')
    p.add_argument('--show', action='store_true', help='print the stored mapping of this robot')
    p.add_argument('--forget', action='store_true', help='delete the stored mapping of this robot (asks first)')
    args = p.parse_args(argv)
    try:
        if len(args.connection) == 3:
            if args.connection[0] not in TRANSPORTS:
                raise ValueError('transport must be one of ' + ', '.join(TRANSPORTS))
            args.settings = settings_for(*args.connection, target_sysid=args.sysid)
        elif len(args.connection) == 1:
            args.settings = parse_connection(args.connection[0], target_sysid=args.sysid)
        else:
            raise ValueError('expected TRANSPORT HOST PORT or one pymavlink string')
        args.channel_list = [int(x) for x in args.channels.split(',') if x.strip()] or None
        if args.channel_list and not all(1 <= c <= 18 for c in args.channel_list):
            raise ValueError('channels must be 1..18')
        if not 0.3 <= args.pulse <= 3:
            raise ValueError('--pulse must be 0.3..3')
        args.roles = {r: channel_list(getattr(args, r)) for r in ROLE_FLAGS if getattr(args, r)}
        args.reverse_list = channel_list(args.reverse)
        args.pwm_map = dict(pwm_spec(x) for x in args.pwm)
        if args.show and args.forget:
            raise ValueError('--show and --forget do not go together')
        if args.manual:
            if args.show or args.forget:
                raise ValueError('--manual does not go with --show / --forget')
            manual_mapping(args.manual, args.roles, args.reverse_list, args.pwm_map, allow_special=True)
        elif args.roles or args.reverse_list or args.pwm_map or args.allow_special:
            raise ValueError('channel roles, --reverse, --pwm and --allow-special need --manual direct|tank')
    except ValueError as exc:
        p.error(str(exc))
    return args


def main(argv=None, ask=input, say=print):
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    link = MavLink(args.settings)
    watch = vc.VehicleConfigWatch(link)
    got = []
    watch.subscribe(got.append)
    link.start()
    watch.start()
    try:
        deadline = time.perf_counter() + CONFIG_TIMEOUT_S
        while time.perf_counter() < deadline and not (got and got[-1].outputs.reason.find('повторю') < 0):
            time.sleep(0.1)
        if not got or link.state not in (LinkState.CONNECTED, LinkState.DEGRADED):
            say('Робота не знайдено або конфігурацію не прочитано за {:.0f} с'.format(CONFIG_TIMEOUT_S))
            return EXIT_NO_ROBOT
        config = got[-1]
        say(vc.summary_text(config.firmware, config.outputs))
        say('Ключ робота: ' + config.key)
        store = RcMappingStore(args.mapping_dir or None)
        if args.show:
            return _show(store, config.key, say)
        if args.forget:
            return _forget(store, config.key, ask, say)
        if args.manual:
            return _manual(args, store, config, say)
        test = StandTest(link, config, ask, say, pulse_s=args.pulse, channels=args.channel_list)
        try:
            mapping = test.run()
        except KeyboardInterrupt:
            say('Ctrl+C: зупинено (trim / нейтраль)')
            return EXIT_NOT_DONE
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
        link.close()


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
    if ask('Видалити його? Введіть «так»: ').strip().lower() != 'так':
        say('Не видалено')
        return EXIT_NOT_DONE
    store.delete(key)
    say('Видалено. teleop знову визначатиме канали сам (або повторіть --manual / перевірку на підставці)')
    return EXIT_OK


def _manual(args, store, config, say):
    try:
        mapping, warnings = manual_mapping(args.manual, args.roles, args.reverse_list, args.pwm_map,
                                           params=config.params, allow_special=args.allow_special)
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
    say('teleop використовуватиме його. Перевірте на підставці (колеса в повітрі): pixi run robot_setup {} --check'
        .format(' '.join(args.connection)))
    return EXIT_OK


if __name__ == '__main__':
    sys.exit(main())
