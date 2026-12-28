"""Console view of a robot link (robot.link): identity, state changes, a status line per second, hints.

    pixi run mav_probe udp_client 10.0.0.5 14550 --seconds 60
    pixi run mav_probe tcp_client 127.0.0.1 5762            # ArduPilot SITL, SERIAL1
    pixi run mav_probe udp_listen 0.0.0.0 14550             # a robot that pushes to us
    pixi run mav_probe tcp:127.0.0.1:5762                   # pymavlink strings work too (udpout:, udpin:)

Prints the vehicle identity once, every state change with its time, one status line per second
(state, heartbeat age, loss over the last 10 s, RTT, received messages/s, armed, mode), each new
hint, the event journal as it grows (robot/journal.py: autopilot STATUSTEXT, arm / mode changes,
stream request results), and a summary table at the end (also on Ctrl+C). Addresses are printed
without credentials.

--telemetry also asks the vehicle for the telemetry streams (robot/streams.py; read-only, no control)
and prints a second line per second:

    BAT 11.8 V 4.2 A 76% 3S(est) ok | ROLL 3.1 PITCH -1.0 YAW 128 | ACC 0.1 -0.2 9.8 | SPD 1.8 m/s

A stale value is marked `11.8?(5 s)` (last value, its age), a missing one `--`; the summary then lists
per field its source message, requested and measured rate and how many seconds it was stale.
--journal FILE writes the journal as JSON Lines ({date}, {time} and {robot} are filled in; without FILE:
logs/robot/{date}_{time}_{robot}.jsonl; a file per run, never appended to, S6.10.9).

Exit codes: 0 connected for the whole run (DEGRADED allowed), 2 never connected, 3 connected but
LOST at some point (also while TCP reconnects), 6 bad arguments / pymavlink missing.
"""
if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

import datetime  # noqa: E402
import logging  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from robot import privacy  # noqa: E402
from robot.journal import Journal  # noqa: E402
from robot.link import FATAL_HINTS, LinkState, MavLink  # noqa: E402
from robot.robot_profiles import ProfileStore, resolve  # noqa: E402
from robot.settings import DEFAULT_JOURNAL_FILE, TRANSPORTS, JournalSettings, TelemetrySettings  # noqa: E402
from robot.streams import Streams  # noqa: E402
from robot.telemetry import Telemetry  # noqa: E402
from tools.cli_help import CONNECTION_HELP, SHOW_ADDRESSES_HELP, SYSID_HELP, Parser  # noqa: E402

EXIT_OK, EXIT_NEVER_CONNECTED, EXIT_LOST, EXIT_SETUP = 0, 2, 3, 6
_CONNECTED_STATES = (LinkState.CONNECTED, LinkState.DEGRADED, LinkState.LOST)


redact = privacy.redact           # credentials only; addresses: privacy.mask (S6.10.2)


def fmt_s(value, unit='s', scale=1.0, digits=2):
    return 'n/a' if value is None else '{:.{}f} {}'.format(value * scale, digits, unit)


def fmt_pct(value):
    return 'n/a' if value is None else '{:.1%}'.format(value)


RATE_WINDOW_S = 3.0         # the summary's measured rate: the last 3 s (the stream check's window), so
                            # neither the rates before our request nor a stream that stopped are averaged in
AT_REST_SPEED = 0.05        # m/s: below it (and with no turn rate) the IMU sample counts for |a| at rest


def fmt_field(field, fmt='{:.1f}'):
    """A telemetry Field: the value, `value?(age)` when stale, `--` when never received."""
    if not field.known:
        return '--'
    value = field.value
    text = ' '.join(fmt.format(v) for v in value) if isinstance(value, (tuple, list)) else fmt.format(value)
    if field.stale:
        return '{}?({:.0f} s)'.format(text, field.age_s or 0.0)
    return text


def fmt_rate(hz):
    return 'n/a' if hz is None else '{:.1f}'.format(hz)


def telemetry_line(t):
    """The --telemetry status line of a TelemetrySnapshot."""
    if t.battery_cells.known:
        cells = '{}S{}'.format(t.battery_cells.value, '(est)' if t.battery_cells_from == 'estimated' else '')
    else:
        cells = '--'
    return 'BAT {} V {} A {}% {} {} | ROLL {} PITCH {} YAW {} | ACC {} | SPD {} m/s'.format(
        fmt_field(t.battery_voltage), fmt_field(t.battery_current), fmt_field(t.battery_remaining, '{:.0f}'),
        cells, t.battery_level or '?', fmt_field(t.roll), fmt_field(t.pitch), fmt_field(t.yaw, '{:.0f}'),
        fmt_field(t.acc), fmt_field(t.ground_speed))


BAD_DATA_CAUSES = (       # S6.7.6: pymavlink's reason -> what usually causes it (docs/robot_sim.md, BAD_DATA)
    ('crc', 'bytes damaged on the way (weak radio, serial noise, wrong baud rate) or a message of another MAVLink '
            'dialect / version (its CRC extra differs)'),
    ('prefix', 'not MAVLink on this port: another protocol, two programs writing to the same port, a console'),
    ('signature', 'MAVLink2 signing is on at the robot (we do not sign)'),
    ('length', 'truncated packets: a lossy bridge or a UDP MTU limit'),
    ('unpack', 'truncated packets: a lossy bridge or a UDP MTU limit'),
    ('incompat', 'a MAVLink2 feature we do not support (incompat flags)'),
)


def bad_data_line(s):
    """One line: how many BAD_DATA, from where, the last reason and its likely cause."""
    if not s.bad_data:
        return 'BAD_DATA summary: none'
    reason = s.bad_data_reason or 'unknown'
    low = reason.lower()
    cause = next((text for key, text in BAD_DATA_CAUSES if key in low), 'see docs/robot_sim.md, BAD_DATA')
    header = getattr(s, 'bad_data_header', None)            # S6.8.6
    return 'BAD_DATA summary: {} from {}, last: {}{}; likely: {}'.format(
        s.bad_data, s.bad_data_source or 'unknown', reason, ' [{}]'.format(header) if header else '', cause)


class Probe:
    def __init__(self, settings, seconds, out=print, clock=time.perf_counter, telemetry=False,
                 journal_file=None, profile=None, profile_hint=None, show_addresses=False):
        self.settings = settings
        self.show_addresses = show_addresses
        raw_out = out
        out = lambda line: raw_out(privacy.mask(line, show=show_addresses))     # noqa: E731  S6.10.2
        self.profile, self.profile_hint = profile, profile_hint          # S6.10.1
        self.seconds = seconds
        self.out = out
        self.clock = clock
        self.link = MavLink(settings)
        self.telemetry = self.streams = None
        if telemetry:
            self.telemetry = Telemetry(self.link, TelemetrySettings())
            self.streams = Streams(self.link, self.telemetry)
        self.journal = Journal(self.link, streams=self.streams, robot_name=profile,
                               settings=JournalSettings(journal_file=journal_file or ''))
        self.journal.subscribe('entry', self._on_entry)
        self.field_stats = {}                   # field -> [seconds seen, seconds stale, last source]
        self.rest_norms = []                    # |a| while standing still
        self.rx_bytes = []                      # rx B/s, one value per second
        self.t0 = None
        self._lock = threading.Lock()
        self.was_connected = False
        self.was_lost = False
        self.state_log = []                     # (t from start, old, new)
        self.link.subscribe('state', self._on_state)
        self.link.subscribe('target', self._on_target)
        self.link.subscribe('hint', self._on_hint)

    def stamp(self):
        now = datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3]
        return '{} +{:6.2f}s'.format(now, self.clock() - self.t0)

    def _on_state(self, old, new, status):
        with self._lock:
            self.state_log.append((self.clock() - self.t0, old, new))
            if new in _CONNECTED_STATES:
                self.was_connected = True
            if new == LinkState.LOST:
                self.was_lost = True
        age = ' (heartbeat age {})'.format(fmt_s(status.heartbeat_age_s)) if new in _CONNECTED_STATES else ''
        self.out('{} state {} -> {}{}'.format(self.stamp(), old.value, new.value, age))

    def _on_target(self, ident):
        status = self.link.status()
        self.out('{} vehicle found'.format(self.stamp()))
        self.table(('item', 'value'), [
            ('autopilot', '{} (profile {})'.format(ident.autopilot_name, ident.profile.name)),
            ('vehicle type', ident.type_name),
            ('sysid/compid', '{}/{}'.format(ident.sysid, ident.compid)),
            ('MAVLink', str(ident.mavlink_version)),
            ('mode', '{} ({})'.format(status.mode_name, status.custom_mode) if status.mode_name else 'n/a'),
            ('armed', {True: 'yes', False: 'no', None: 'n/a'}[status.armed]),
        ])

    def _on_hint(self, code, text):
        if code is not None:
            self.out('{} HINT: {}'.format(self.stamp(), redact(text)))

    def _on_entry(self, entry):
        if entry.source != 'link':           # state changes and hints have their own lines here
            self.out(entry.line())

    def _sample(self, status):
        """Once a second: the status line(s) and the per-field statistics for the summary."""
        self.out('{} {}'.format(self.stamp(), self.status_line(status)))
        self.rx_bytes.append(status.rx_bytes_per_s)
        if self.telemetry is None:
            return
        t = self.telemetry.snapshot()
        self.out('{} {}'.format(self.stamp(), telemetry_line(t)))
        for name, field in t.fields().items():
            stats = self.field_stats.setdefault(name, [0, 0, None])
            if field.known:
                stats[0] += 1
                stats[1] += 1 if field.stale else 0
                stats[2] = field.source_msg
        if (t.acc_norm.known and not t.acc_norm.stale and t.ground_speed.known and not t.ground_speed.stale
                and abs(t.ground_speed.value) < AT_REST_SPEED):
            self.rest_norms.append(t.acc_norm.value)

    @staticmethod
    def state_text(s):
        if s.reconnecting:
            return '{} (reconnecting, attempt {})'.format(s.state.value, max(1, s.reconnect_attempts))
        return s.state.value

    @staticmethod
    def vehicle_value(s, text):
        """armed / mode: the last known value, marked with '?' and its age when stale."""
        if text is None:
            return '-'
        if s.vehicle_state_stale and s.vehicle_state_age_s is not None:
            return '{}? ({:.0f} s ago)'.format(text, s.vehicle_state_age_s)
        return text

    def status_line(self, s):
        return ('{:<17} HB age {:>8}  loss10s {:>6}  RTT {:>9}  rx {:>4.0f} msg/s  armed {:<3}  mode {}'.format(
            self.state_text(s), fmt_s(s.heartbeat_age_s), fmt_pct(s.loss_window),
            fmt_s(s.rtt_last_s, 'ms', 1000, 0), s.rx_msgs_per_s,
            self.vehicle_value(s, {True: 'yes', False: 'no', None: None}[s.armed]),
            self.vehicle_value(s, s.mode_name)))

    def run(self):
        self.t0 = self.clock()
        where = privacy.describe(self.settings, self.profile, show=self.show_addresses)
        self.out('{} {} (our ids {}/{}){}'.format(
            self.stamp(), where, self.settings.gcs_sysid, self.settings.gcs_compid,
            ', target sysid {}'.format(self.settings.target_sysid) if self.settings.target_sysid else ''))
        if self.profile_hint:
            self.out('{} {}'.format(self.stamp(), self.profile_hint))
        if self.journal.file_path is None and self.journal.settings.journal_file:
            self.out('{} journal file {}'.format(self.stamp(), self.journal.settings.journal_file))
        if self.streams is not None:
            self.streams.start()
        self.link.start()
        try:
            next_line = self.t0 + 1.0
            end = self.t0 + self.seconds if self.seconds else None
            while end is None or self.clock() < end:
                if self.link.status().hint_code in FATAL_HINTS and self.link.state == LinkState.DISCONNECTED:
                    break
                time.sleep(max(0.0, min(next_line, end or next_line) - self.clock()))
                if self.clock() >= next_line:
                    self._sample(self.link.status())
                    next_line += 1.0
        except KeyboardInterrupt:
            self.out('{} interrupted'.format(self.stamp()))
        finally:
            telemetry_rows = journal_path = None
            try:
                status = self.link.status()
                telemetry_rows = self.telemetry_summary() if self.telemetry is not None else None
                journal_path = self.journal.file_path
            finally:                                  # the link threads and the journal file always end
                for part in (self.streams, self.telemetry):
                    if part is not None:
                        part.close()
                self.link.close()
                self.journal.close()
        self.summary(status)
        if telemetry_rows is not None:
            self.out('== Telemetry summary')
            self.table(('item', 'value'), telemetry_rows[0])
            self.table(('field', 'source', 'requested Hz', 'measured Hz (last {:.0f} s)'.format(RATE_WINDOW_S),
                        'stale s'), telemetry_rows[1])
        if journal_path:
            self.out('Journal file: {}'.format(journal_path))
        return self.exit_code()

    def telemetry_summary(self):
        """(item rows, per-field rows), taken while the link is still open."""
        t = self.telemetry.snapshot()
        report = self.streams.report()
        requested = report.requested if report else {}
        if t.battery_source:
            battery = '{}, {} cells ({})'.format(t.battery_source, t.battery_cells.value
                                                if t.battery_cells.known else '?', t.battery_cells_from)
        else:
            battery = 'none'
        if report is None:
            method = 'not requested (never connected)'
        else:
            method = report.method + (' (fallback: {})'.format(report.fallback_reason)
                                      if report.fallback_reason else '')
        rest = ('{:.2f} m/s2 (mean of {} s)'.format(sum(self.rest_norms) / len(self.rest_norms),
                                                    len(self.rest_norms))
                if self.rest_norms else 'n/a (never at rest with a fresh IMU sample)')
        rx = sum(self.rx_bytes) / len(self.rx_bytes) if self.rx_bytes else 0.0
        items = [
            ('battery source', battery),
            ('IMU source', t.imu_source or 'none'),
            ('|a| at rest', rest),
            ('stream method', method),
            ('stream problems', '; '.join(report.problems) if report and report.problems else 'none'),
            ('trim streams', 'on ({} turned off)'.format(len(report.trimmed)) if report and report.trimmed
             else 'on' if self.telemetry.settings.trim_streams else 'off'),
            ('rx bytes/s', '{:.0f} (mean of {} s)'.format(rx, len(self.rx_bytes))),
            ('autopilot reboots', str(t.reboots)),
        ]
        fields = []
        for name in t.fields():
            seen, stale, source = self.field_stats.get(name, (0, 0, None))
            if source is None:
                fields.append((name, 'none', '--', '--', '--'))
                continue
            req = requested.get(source)
            fields.append((name, source, '{:g}'.format(req) if req is not None else 'not requested',
                           fmt_rate(self.telemetry.rate(source, window=RATE_WINDOW_S)),
                           '{} of {}'.format(stale, seen)))
        return items, fields

    def exit_code(self):
        if not self.was_connected:
            return EXIT_NEVER_CONNECTED
        return EXIT_LOST if self.was_lost else EXIT_OK

    def summary(self, s):
        self._summary(s)
        self.out(bad_data_line(s))

    def _summary(self, s):
        self.out('== Link summary')
        target = '{}/{} {} {}'.format(s.target.sysid, s.target.compid, s.target.profile.name,
                                      s.target.type_name) if s.target else 'none'
        changes = ', '.join('{:.1f}s {}'.format(t, new.value) for t, _old, new in self.state_log) or 'none'
        rows = [
            ('transport', privacy.describe(self.settings, self.profile, show=self.show_addresses)),
            ('vehicle', target),
            ('state at end', '{} for {:.1f} s'.format(s.state.value, s.state_age_s)),
            ('state changes', changes),
            ('heartbeat age at end', fmt_s(s.heartbeat_age_s)),
            ('heartbeat interval max', '{} (last 10 s {})'.format(fmt_s(s.hb_interval_max_s),
                                                                  fmt_s(s.hb_interval_max_window_s))),
            ('vehicle loss (seq gaps)', '{} of {} (last 10 s {})'.format(fmt_pct(s.loss_total), s.received + s.lost,
                                                                        fmt_pct(s.loss_window))),
            ('RTT ({})'.format(s.rtt_source or 'n/a'), 'last {}, median {}, max {} (last 10 s)'.format(
                fmt_s(s.rtt_last_s, 'ms', 1000, 0), fmt_s(s.rtt_median_s, 'ms', 1000, 0),
                fmt_s(s.rtt_max_s, 'ms', 1000, 0))),
            ('rx / tx', '{:.0f} msg/s, {:.0f} B/s / {:.0f} B/s'.format(s.rx_msgs_per_s, s.rx_bytes_per_s,
                                                                      s.tx_bytes_per_s)),
            ('BAD_DATA', '{}{}'.format(s.bad_data, ' (msg ids {})'.format(
                ', '.join('{}: {}'.format(k, v) for k, v in sorted(s.bad_data_ids.items())))
                if s.bad_data_ids else '')),
            ('connections made', str(s.connects)),
            ('send errors', str(s.send_errors)),
            ('hint at end', redact(s.hint) if s.hint else 'none'),
        ]
        self.table(('item', 'value'), rows)
        if s.other_sources:
            self.out('Other sources (not the vehicle; their sequence gaps are packets the autopilot did not '
                     'forward, not loss):')
            self.table(('sysid/compid', 'packets', 'seq gaps', 'GCS', 'type'), [
                ('{}/{}'.format(o.sysid, o.compid), o.received, o.seq_gaps, 'yes' if o.is_gcs else 'no', o.kind)
                for o in s.other_sources])
        else:
            self.out('Other sources: none')
        self.out('Result: {}'.format({EXIT_OK: 'connected for the whole run', EXIT_NEVER_CONNECTED: 'never connected',
                                      EXIT_LOST: 'connected, but the link was lost at some point'}[self.exit_code()]))

    def table(self, header, rows):
        rows = [tuple(str(c) for c in r) for r in rows]
        widths = [max([len(str(h))] + [len(r[i]) for r in rows]) for i, h in enumerate(header)]
        self.out('  '.join(str(h).ljust(w) for h, w in zip(header, widths)).rstrip())
        self.out('  '.join('-' * w for w in widths))
        for r in rows:
            self.out('  '.join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def parse_args(argv=None):
    parser = Parser(prog='pixi run mav_probe',
                    description='Перевірка зв’язку з роботом без керування: стан, RTT, втрати, (за бажанням) '
                                'телеметрія.',
                    epilog='Коди виходу: 0 — зв’язок був увесь час, 2 — не підключився, 3 — був LOST, '
                           '6 — неправильні параметри. Розширені параметри: --help-advanced.')
    parser.add_argument('connection', nargs='+', help=CONNECTION_HELP.format(' | '.join(TRANSPORTS)))
    parser.add_argument('--seconds', type=float, default=30.0, help='час роботи, с (30 (за замовчуванням); 0 — до Ctrl+C)')
    parser.add_argument('--telemetry', action='store_true',
                        help='попросити потоки телеметрії і друкувати рядок телеметрії щосекунди (лише читання)')
    parser.add_argument('--journal', nargs='?', const=DEFAULT_JOURNAL_FILE, default=None, metavar='FILE',
                        help='журнал подій JSON Lines, новий файл на кожен запуск; {date}, {time} і {robot} '
                             'підставляються, '
                             + DEFAULT_JOURNAL_FILE + ' (за замовчуванням)')
    parser.add_advanced('--sysid', type=int, default=0, help=SYSID_HELP)
    parser.add_advanced('--gcs-sysid', type=int, default=None, help='наш system id (25 Гц (за замовчуванням)5)')
    parser.add_advanced('--gcs-compid', type=int, default=None, help='наш component id, 25 Гц (за замовчуванням)')
    parser.add_advanced('--show-addresses', action='store_true', help=SHOW_ADDRESSES_HELP)
    args = parser.parse_args(argv)
    if args.journal is not None:
        try:
            JournalSettings(journal_file=args.journal).validate()
        except ValueError as exc:
            parser.error(str(exc))
    overrides = {'target_sysid': args.sysid}
    if args.gcs_sysid is not None:
        overrides['gcs_sysid'] = args.gcs_sysid
    if args.gcs_compid is not None:
        overrides['gcs_compid'] = args.gcs_compid
    try:
        resolved = resolve(args.connection, ProfileStore(), **overrides)          # S6.10.1: a profile name too
        args.settings, args.profile, args.profile_hint = resolved.settings, resolved.name, resolved.hint
    except ValueError as exc:
        parser.error(privacy.mask(exc))
    return args


def main(argv=None, out=print):
    handler = privacy.MaskedHandler()           # S6.10.2: masked records, masked errors of its own
    logging.getLogger('robot').addHandler(handler)
    logging.getLogger('robot').propagate = False
    try:
        return _main(argv, out)
    finally:
        logging.getLogger('robot').removeHandler(handler)
        logging.getLogger('robot').propagate = True


def _main(argv, out):
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return EXIT_SETUP if exc.code else EXIT_OK
    return Probe(args.settings, args.seconds, out=out, telemetry=args.telemetry, journal_file=args.journal,
                 profile=args.profile, profile_hint=args.profile_hint, show_addresses=args.show_addresses).run()


if __name__ == '__main__':
    privacy.install_masked_errors()
    sys.exit(main(out=lambda line: print(line, flush=True)))
