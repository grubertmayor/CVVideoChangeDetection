"""Stand test wizard (S6.7.5): which RC channel drives which wheels, with the wheels lifted; saves the mapping.

    pixi run robot_setup tcp_client 127.0.0.1 5762
    pixi run robot_setup udp_client 100.64.0.218 14550 --channels 1,3,5,6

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
from robot.rc_override import RcMappingStore  # noqa: E402
from robot.settings import TRANSPORTS, parse_connection, settings_for  # noqa: E402
from robot.stand_wizard import StandTest  # noqa: E402

EXIT_OK, EXIT_NOT_DONE, EXIT_NO_ROBOT, EXIT_SETUP = 0, 1, 2, 6
CONFIG_TIMEOUT_S = 30.0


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
        RcMappingStore(args.mapping_dir or None).save(config.key, mapping)
        say('Збережено для {}: {} (teleop використовуватиме його)'.format(config.key, mapping.describe()))
        return EXIT_OK
    finally:
        watch.close()
        link.close()


if __name__ == '__main__':
    sys.exit(main())
