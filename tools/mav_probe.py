"""Console view of a robot link (robot.link): identity, state changes, a status line per second, hints.

    pixi run mav_probe udp_client 10.0.0.5 14550 --seconds 60
    pixi run mav_probe tcp_client 127.0.0.1 5762            # ArduPilot SITL, SERIAL1
    pixi run mav_probe udp_listen 0.0.0.0 14550             # a robot that pushes to us
    pixi run mav_probe tcp:127.0.0.1:5762                   # pymavlink strings work too (udpout:, udpin:)

Prints the vehicle identity once, every state change with its time, one status line per second
(state, heartbeat age, loss over the last 10 s, RTT, received messages/s, armed, mode), each new
hint, and a summary table at the end (also on Ctrl+C). Addresses are printed without credentials.

Exit codes: 0 connected for the whole run (DEGRADED allowed), 2 never connected, 3 connected but
LOST at some point (also while TCP reconnects), 6 bad arguments / pymavlink missing.
"""
if __name__ == '__main__':      # before pymavlink is imported: one clear line if it is missing
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

import argparse  # noqa: E402
import datetime  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from robot.link import LinkState, MavLink  # noqa: E402
from robot.settings import TRANSPORTS, parse_connection, settings_for  # noqa: E402

EXIT_OK, EXIT_NEVER_CONNECTED, EXIT_LOST, EXIT_SETUP = 0, 2, 3, 6
_CONNECTED_STATES = (LinkState.CONNECTED, LinkState.DEGRADED, LinkState.LOST)


def redact(text):
    """Text without credentials: user:password@ in addresses, Tailscale keys, token= values."""
    text = re.sub(r'(?<![\w.-])[^\s@/:]+(?::[^\s@/]*)?@', '***@', str(text))
    text = re.sub(r'tskey-[\w-]+', 'tskey-***', text)
    return re.sub(r'(?i)((?:token|key|password|secret)=)[^\s&]+', r'\1***', text)


def fmt_s(value, unit='s', scale=1.0, digits=2):
    return 'n/a' if value is None else '{:.{}f} {}'.format(value * scale, digits, unit)


def fmt_pct(value):
    return 'n/a' if value is None else '{:.1%}'.format(value)


class Probe:
    def __init__(self, settings, seconds, out=print, clock=time.perf_counter):
        self.settings = settings
        self.seconds = seconds
        self.out = out
        self.clock = clock
        self.link = MavLink(settings)
        self.t0 = None
        self._lock = threading.Lock()
        self.was_connected = False
        self.was_lost = False
        self.state_log = []                     # (t from start, old, new)
        self.link.subscribe('state', self._on_state)
        self.link.subscribe('target', self._on_target)
        self.link.subscribe('hint', self._on_hint)
        self.link.subscribe('statustext', self._on_statustext)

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

    def _on_statustext(self, severity, text, src):
        self.out('{} STATUSTEXT {}/{} [{}]: {}'.format(self.stamp(), src[0], src[1], severity, text))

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
        self.out('{} {} {} (our ids {}/{}){}'.format(
            self.stamp(), self.settings.transport, redact(self.settings.address), self.settings.gcs_sysid,
            self.settings.gcs_compid, ', target sysid {}'.format(self.settings.target_sysid)
            if self.settings.target_sysid else ''))
        self.link.start()
        try:
            next_line = self.t0 + 1.0
            end = self.t0 + self.seconds if self.seconds else None
            while end is None or self.clock() < end:
                time.sleep(max(0.0, min(next_line, end or next_line) - self.clock()))
                if self.clock() >= next_line:
                    self.out('{} {}'.format(self.stamp(), self.status_line(self.link.status())))
                    next_line += 1.0
        except KeyboardInterrupt:
            self.out('{} interrupted'.format(self.stamp()))
        finally:
            status = self.link.status()
            self.link.close()
        self.summary(status)
        return self.exit_code()

    def exit_code(self):
        if not self.was_connected:
            return EXIT_NEVER_CONNECTED
        return EXIT_LOST if self.was_lost else EXIT_OK

    def summary(self, s):
        self.out('== Link summary')
        target = '{}/{} {} {}'.format(s.target.sysid, s.target.compid, s.target.profile.name,
                                      s.target.type_name) if s.target else 'none'
        changes = ', '.join('{:.1f}s {}'.format(t, new.value) for t, _old, new in self.state_log) or 'none'
        rows = [
            ('transport', '{} {}'.format(s.transport, redact(s.address))),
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
    parser = argparse.ArgumentParser(prog='pixi run mav_probe', description=__doc__.split('\n\n')[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog='Exit codes: 0 connected the whole run, 2 never connected, '
                                            '3 LOST at some point, 6 bad arguments.')
    parser.add_argument('connection', nargs='+',
                        help='TRANSPORT HOST PORT ({}) or a pymavlink string tcp:HOST:PORT, '
                             'udpout:HOST:PORT, udpin:[HOST:]PORT'.format(' | '.join(TRANSPORTS)))
    parser.add_argument('--seconds', type=float, default=30.0, help='run time, s (default 30; 0 = until Ctrl+C)')
    parser.add_argument('--sysid', type=int, default=0,
                        help='target vehicle sysid when several answer (default 0 = the first)')
    parser.add_argument('--gcs-sysid', type=int, default=None, help='our system id (default 255)')
    parser.add_argument('--gcs-compid', type=int, default=None, help='our component id (default 25)')
    args = parser.parse_args(argv)
    overrides = {'target_sysid': args.sysid}
    if args.gcs_sysid is not None:
        overrides['gcs_sysid'] = args.gcs_sysid
    if args.gcs_compid is not None:
        overrides['gcs_compid'] = args.gcs_compid
    try:
        if len(args.connection) == 3:
            if args.connection[0] not in TRANSPORTS:
                raise ValueError('transport must be one of {}, got {!r}'.format(', '.join(TRANSPORTS),
                                                                                 args.connection[0]))
            args.settings = settings_for(*args.connection, **overrides)
        elif len(args.connection) == 1:
            args.settings = parse_connection(args.connection[0], **overrides)
        else:
            raise ValueError('expected TRANSPORT HOST PORT or one pymavlink string')
    except ValueError as exc:
        parser.error(redact(exc))
    return args


class _RedactingFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


def main(argv=None, out=print):
    handler = logging.StreamHandler()
    handler.setFormatter(_RedactingFormatter('%(levelname)s %(name)s: %(message)s'))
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
    return Probe(args.settings, args.seconds, out=out).run()


if __name__ == '__main__':
    sys.exit(main(out=lambda line: print(line, flush=True)))
