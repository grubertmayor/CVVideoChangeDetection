"""Link-loss audit of a robot (S6.10.3): what it does when our commands stop, and the fix, in a plain console.

    pixi run robot_audit robot1              # a profile name (pixi run robot_profile add ...) or a connection
    pixi run robot_audit robot1 --check      # show only: nothing is written
    pixi run robot_audit tcp_client 100.64.1.204 15760

Connects, reads the robot's parameters (as teleop and robot_setup), prints the audit: what happens on link loss
now, the risk, whether an RC receiver is seen (RC_CHANNELS), and the proposed parameter changes, the same ones the
P key shows in teleop (robot.link_loss_audit: the same text, the same writes). Asks «так» (also typed with the
Latin layout: nfr); anything else writes nothing. Then writes them (PARAM_SET), reads each back, reads the
configuration again and prints the audit after the change. The robot's «ризик підтверджено» record is cleared once
the audit is safe.

Exit codes: 0 safe (now or after the change), 1 the risk remains (not confirmed, --check, no known fix, a write not
confirmed), 2 no robot / no configuration, 6 bad arguments.
"""
if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

import sys  # noqa: E402
import time  # noqa: E402

from robot import aux_outputs  # noqa: E402
from robot import link_loss_audit as loss_audit  # noqa: E402
from robot import privacy  # noqa: E402
from robot import vehicle_config as vc  # noqa: E402
from robot.link import MavLink  # noqa: E402
from robot.rc_monitor import RcMonitor, receiver_text  # noqa: E402
from robot.rc_override import RcMappingStore  # noqa: E402
from robot.robot_profiles import ProfileStore, resolve  # noqa: E402
from robot.autodetect import watch_profile  # noqa: E402
from robot.settings import TRANSPORTS  # noqa: E402
from tools.cli_help import (CONNECTION_HELP, MAPPING_DIR_HELP, Parser, REDETECT_HELP, SHOW_ADDRESSES_HELP,  # noqa: E402
                            SYSID_HELP, redetect_seconds)
from tools.robot_setup import CONFIG_TIMEOUT_S, masked_log_handler, wait_config  # noqa: E402

EXIT_OK, EXIT_RISK, EXIT_NO_ROBOT, EXIT_SETUP = 0, 1, 2, 6
RECEIVER_WAIT_S = 2.0


def parse_args(argv=None):
    p = Parser(prog='pixi run robot_audit',
               description='Що робить робот при обриві зв’язку, і зміни параметрів, щоб він зупинявся (те саме, що P '
                           'у teleop). Записує лише після «так».',
               epilog='Коди виходу: 0 — безпечно (одразу або після зміни), 1 — ризик лишився, 2 — робота не '
                      'знайдено, 6 — неправильні параметри. Розширені параметри: --help-advanced.')
    p.add_argument('connection', nargs='+', help=CONNECTION_HELP.format(' | '.join(TRANSPORTS)))
    p.add_argument('--check', action='store_true', help='лише показати аудит і зміни, нічого не записувати')
    p.add_advanced('--sysid', type=int, default=0, help=SYSID_HELP)
    p.add_advanced('--mapping-dir', default='', help=MAPPING_DIR_HELP)
    p.add_advanced('--show-addresses', action='store_true', help=SHOW_ADDRESSES_HELP)
    p.add_advanced('--redetect-hint-s', type=redetect_seconds, default=10.0, metavar='С', help=REDETECT_HELP)
    args = p.parse_args(argv)
    try:
        resolved = resolve(args.connection, ProfileStore(args.mapping_dir or None), target_sysid=args.sysid)
        args.settings, args.profile, args.profile_hint = resolved.settings, resolved.name, resolved.hint
        args.detected = resolved.detected                              # S9.2
    except ValueError as exc:
        p.error(privacy.mask(exc))
    return args


def main(argv=None, ask=input, say=print):
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    raw_say, raw_ask = say, ask

    def say(text):                    # S6.10.2: masked unless --show-addresses
        raw_say(privacy.mask(text, show=args.show_addresses))

    def ask(question):
        return raw_ask(privacy.mask(question, show=args.show_addresses))
    release = masked_log_handler(say)
    try:
        return _main(args, ask, say)
    finally:
        release()


def _receiver(monitor):
    deadline = time.perf_counter() + RECEIVER_WAIT_S
    while time.perf_counter() < deadline and monitor.snapshot().rc_t is None:
        time.sleep(0.05)
    return receiver_text(monitor.snapshot()) or 'невідомо (RC_CHANNELS не надходить)'


def _main(args, ask, say):
    if args.profile_hint:
        say(args.profile_hint)
    say('Підключення: {}'.format(privacy.describe(args.settings, args.profile, show=args.show_addresses)))
    link = MavLink(args.settings)
    watch = vc.VehicleConfigWatch(link, cache=vc.ConfigCache(args.mapping_dir or None),
                                  identity=vc.IdentityStore(args.mapping_dir or None))
    got = []
    watch.subscribe(got.append)
    monitor = None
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
        monitor = RcMonitor(link)
        monitor.start(wait=False)
        functions = {} if config.identity_doubt else aux_outputs.AuxOutputStore(args.mapping_dir or None).load(
            config.key)                        # S8.5 review: not sure which robot: not its functions
        aux_rc = aux_outputs.audit_channels(functions, RcMappingStore(args.mapping_dir or None).load(config.key))
        audit = loss_audit.audit_config(config, aux_rc)
        for line in loss_audit.report_lines(audit, _receiver(monitor)):
            say(line)
        snap = monitor.snapshot()                  # S8.5: what the user functions do on a cut
        receiver = None if snap.rc_t is None else bool(snap.rc_count)
        for line in aux_outputs.link_loss_lines(functions, config.params, receiver):
            say(line)
        acks = loss_audit.AckStore(args.mapping_dir or None)
        if audit.level == 'safe':
            acks.clear(config.key)
            say('Змінювати нічого не треба.')
            return EXIT_OK
        if not audit.fix:
            say('Програма не знає безпечних змін для цього робота: перевірте на підставці, що він зупиняється сам.')
            return EXIT_RISK
        text = loss_audit.fix_text(audit)
        for line in text[:-1]:
            say(line)
        if args.check:
            say('--check: нічого не записано. Щоб записати: pixi run robot_audit {}'.format(' '.join(args.connection)))
            return EXIT_RISK
        say(text[-1])
        try:
            answer = ask(loss_audit.PROMPT_LABEL)
        except (EOFError, KeyboardInterrupt):            # no console (stdin closed) or Ctrl+C: cancelled
            answer = ''
        results = loss_audit.apply_fix(link, audit.fix, lambda: answer)
        if results is None:
            say('Скасовано: нічого не записано.')
            return EXIT_RISK
        for line in loss_audit.result_lines(results):
            say(line)
        mark = len(got)
        watch.refresh()                       # everything read again, not the cache
        after = wait_config(got, link, after=mark)
        if after is None:
            say('Конфігурацію після зміни не прочитано: перевірте ще раз (pixi run robot_audit ... --check).')
            return EXIT_RISK
        new = loss_audit.audit_config(after, aux_rc)
        say('Після зміни:')
        for line in loss_audit.report_lines(new):
            say(line)
        if new.level == 'safe':
            acks.clear(after.key)
            return EXIT_OK
        return EXIT_RISK
    finally:
        if monitor is not None:
            try:
                monitor.stop(wait=False)
            except Exception as exc:           # only the streams' rate: never hide the result
                say('RC_CHANNELS / SERVO_OUTPUT_RAW не вимкнено: {}'.format(exc))
        watch.close()
        if connect_watch is not None:          # S9.2 review: no redetect hint after the run
            connect_watch.close()
        link.close()


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(errors='replace')
    except (AttributeError, ValueError):
        pass
    privacy.install_masked_errors()
    sys.exit(main())
