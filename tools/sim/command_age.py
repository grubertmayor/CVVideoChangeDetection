"""Command age at the robot (S6.2 / S6.3): which MANUAL_CONTROL the robot applies, and how old it is.

    python -m tools.sim.command_age --robot fake --transport udp --profile lte_weak --seconds 120
    python -m tools.sim.command_age --robot sitl --transport tcp --profile bad --seconds 120 --out run.json

Path: our client (robot.link.MavLink, udp_client or tcp_client, as teleop) sends MANUAL_CONTROL at 25 Hz to
tools/sim/lossy_relay (`--listen udp:` or `tcp:`, the latter with the TCP model of the link) and on to the
robot. Every packet k carries a unique steering value y = code(k) (100..898, never 0; throttle 0, so the robot
does not move and need not be armed). The robot side:
- fake: fake_robot in this process; every MANUAL_CONTROL it handles is logged (exact);
- sitl: ArduPilot SITL (control link `--control`, default tcp:127.0.0.1:5762); an observer on `--observer`
  (5763) reads RC_CHANNELS at 25 Hz: chan1 = 1500 + y / 2 while our override is fresh, the receiver's 1500
  after RC_OVERRIDE_TIME. A value that lived less than 40 ms can be missed.

Measured (analyse()): the age of the command in effect (now - the send time of the packet the robot applies,
sampled every 10 ms), the delivery age per packet, stale packets (applied after a newer one) and how long
they were applied, the longest freeze (no new command applied), and the bursts after a gap > 0.5 s.
"""
import argparse
import json
import statistics
import sys
import threading
import time

if __name__ == '__main__':      # before numpy / pymavlink are imported (pixi MKL, one clear line if missing)
    import mkl_compat  # noqa: F401
    from tools.robot_deps import require_pymavlink
    require_pymavlink()

from robot.link import MavLink
from robot.mavlink_v2 import mavlink, mavlink_connection
from robot.settings import LinkSettings
from tools.link_impairment import PROFILES, add_impairment_arguments, parse_impairment_args
from tools.sim.lossy_relay import LossyRelay

RATE_HZ = 25.0
CODES = 400                      # distinct steering values: 16 s at 25 Hz before one repeats
CODE_MIN = 100
SAMPLE_S = 0.01
BURST_GAP_S = 0.5                # a gap longer than this, then the packets within BURST_WINDOW_S
BURST_WINDOW_S = 0.2
NEUTRAL = None                   # the robot's own value (SITL: RC 1500 after RC_OVERRIDE_TIME)


def code(k):
    """Steering value of packet k: 100..898 in steps of 2 (distinct after RC's y / 2), never 0."""
    return CODE_MIN + 2 * (k % CODES)


def rc_value(y):
    """ArduPilot RC_CHANNELS chan1 for MANUAL_CONTROL y (measured on Rover 4.7.3 SITL: 1500 + y / 2)."""
    return 1500 + y // 2


def code_index(rc):
    """k % CODES from an RC value, None when it is not one of ours (1500: the override timed out)."""
    idx = rc - rc_value(CODE_MIN)
    return idx if 0 <= idx < CODES else None


def y_index(y):
    idx, odd = divmod(y - CODE_MIN, 2)
    return idx if not odd and 0 <= idx < CODES else None


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]


def resolve(sent, applied_idx):
    """[(t, index or None)] -> [(t, k or None)]: the latest k sent before t with that index."""
    send_t = dict(sent)
    by_index = {}
    out = []
    order = sorted(sent, key=lambda e: e[1])
    j = 0
    for t, idx in applied_idx:
        while j < len(order) and order[j][1] <= t:
            k = order[j][0]
            by_index[k % CODES] = k
            j += 1
        k = by_index.get(idx) if idx is not None else None
        out.append((t, k if k is not None and send_t[k] <= t else None))
    return out


def telemetry_staleness(samples):
    """S6.5: [(arrival time, ATTITUDE.time_boot_ms)] -> how late telemetry arrives: the delay above the
    best one seen (arrival - boot clock - its minimum; the clocks' offset cancels) and the longest gap."""
    if not samples:
        return {'telemetry_delay_p50_s': None, 'telemetry_delay_p95_s': None, 'telemetry_delay_max_s': None,
                'telemetry_gap_max_s': None, 'telemetry_samples': 0}
    offsets = [t - ms / 1000.0 for t, ms in samples]
    best = min(offsets)
    delays = [o - best for o in offsets]
    times = sorted(t for t, _ms in samples)
    gaps = [b - a for a, b in zip(times, times[1:])]
    r = {'telemetry_delay_p50_s': percentile(delays, 0.5), 'telemetry_delay_p95_s': percentile(delays, 0.95),
         'telemetry_delay_max_s': max(delays), 'telemetry_gap_max_s': max(gaps, default=None),
         'telemetry_samples': len(samples)}
    return {k: round(v, 4) if isinstance(v, float) else v for k, v in r.items()}


def analyse(sent, applied, period_s=1.0 / RATE_HZ):
    """sent [(k, send time)], applied [(time, k or None)] in time order -> the measurement dict."""
    send_t = dict(sent)
    applied = sorted(applied, key=lambda e: e[0])
    deliveries = [t - send_t[k] for t, k in applied if k is not None]
    stale, stale_s, stale_lag, newest = 0, [], [], -1
    for i, (t, k) in enumerate(applied):
        if k is None:
            continue
        if k < newest:
            stale += 1
            stale_lag.append(send_t[newest] - send_t[k])        # how much older than the newest applied
            if i + 1 < len(applied):
                stale_s.append(applied[i + 1][0] - t)
        newest = max(newest, k)
    gaps = [(b[0] - a[0], b[0]) for a, b in zip(applied, applied[1:])]
    freeze = max((g for g, _t in gaps), default=None)
    bursts = []
    for gap, end in gaps:
        if gap > BURST_GAP_S:
            window = [(t, k) for t, k in applied if end <= t <= end + BURST_WINDOW_S and k is not None]
            if window:
                bursts.append({'gap_s': round(gap, 3), 'at_s': round(end - applied[0][0], 3),
                               'packets': len(window),
                               'first_age_s': round(window[0][0] - send_t[window[0][1]], 3),
                               'span_s': round(send_t[window[-1][1]] - send_t[window[0][1]], 3)})
    ages, neutral_s = [], 0.0
    if applied:
        i, t = 0, applied[0][0]
        while t <= applied[-1][0]:
            while i + 1 < len(applied) and applied[i + 1][0] <= t:
                i += 1
            k = applied[i][1]
            if k is None:
                neutral_s += SAMPLE_S
            else:
                ages.append(t - send_t[k])
            t += SAMPLE_S
    r = {
        'sent': len(sent), 'applied': sum(1 for _t, k in applied if k is not None),
        'delivery_p50_s': percentile(deliveries, 0.5), 'delivery_p95_s': percentile(deliveries, 0.95),
        'delivery_max_s': max(deliveries, default=None),
        'age_p50_s': percentile(ages, 0.5), 'age_p95_s': percentile(ages, 0.95), 'age_max_s': max(ages, default=None),
        'stale_applied': stale, 'stale_share': stale / max(1, len(deliveries)),
        'stale_applied_s_max': max(stale_s, default=0.0), 'stale_lag_s_max': max(stale_lag, default=0.0),
        'stale_lag_s_p50': percentile(stale_lag, 0.5) or 0.0, 'stale_applied_s_mean': statistics.mean(stale_s) if stale_s else 0.0,
        'freeze_max_s': freeze, 'freezes_over_0.5_s': sum(1 for g, _t in gaps if g > BURST_GAP_S),
        'neutral_s': round(neutral_s, 2), 'bursts': bursts,
    }
    return {k: round(v, 4) if isinstance(v, float) else v for k, v in r.items()}


class FakeSide:
    """fake_robot in this process; every MANUAL_CONTROL it handles is logged."""

    def __init__(self, fresh_only=False):
        from tools import fake_robot
        self.robot = fake_robot.FakeRobot(fake_robot.parse_args(
            ['--quiet', '--listen', 'udp:127.0.0.1:0'] + (['--fresh-only'] if fresh_only else [])))
        self.applied = []
        handle = self.robot._handle

        def logged(msg, now):
            rejected = self.robot.stale_rejected
            handle(msg, now)
            if msg.get_type() == 'MANUAL_CONTROL' and self.robot.stale_rejected == rejected:
                self.applied.append((now, y_index(msg.y)))
        self.robot._handle = logged
        self.robot.start()
        self.target = 'udp:127.0.0.1:{}'.format(self.robot.port)

    def close(self):
        self.robot.stop()


class SitlSide:
    """ArduPilot SITL: RC_CHANNELS chan1 at 25 Hz on an observer link; a value change is a command applied."""

    def __init__(self, control, observer):
        self.target = control
        self.m = mavlink_connection(observer, source_system=255, source_component=190)
        if self.m.wait_heartbeat(timeout=30) is None:
            raise RuntimeError('no HEARTBEAT from the simulator on {}'.format(observer))
        self.applied = []
        self._last = object()
        self._stop = threading.Event()
        self.errors = 0
        self.m.mav.command_long_send(1, 1, mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                                     mavlink.MAVLINK_MSG_ID_RC_CHANNELS, 1e6 / 25, 0, 0, 0, 0, 0)
        self._thread = threading.Thread(target=self._read, name='age-observer', daemon=True)
        self._thread.start()

    def _read(self):
        while not self._stop.is_set():
            try:
                msg = self.m.recv_match(type='RC_CHANNELS', blocking=True, timeout=0.5)
            except (OSError, ValueError) as exc:
                self.errors += 1
                if self.errors in (1, 10, 100):
                    print('command_age: observer receive failed: {}'.format(exc), file=sys.stderr)
                continue
            if msg is None or msg.chan1_raw == self._last:
                continue
            self._last = msg.chan1_raw
            self.applied.append((time.perf_counter(), code_index(msg.chan1_raw)))

    def close(self):
        self._stop.set()
        self._thread.join(2)
        self.m.close()


def relay_namespace(a, target):
    ns = argparse.Namespace(**vars(a))
    ns.listen = '{}:127.0.0.1:0'.format(a.transport)
    ns.target, ns.quiet = target, True
    return ns


def run(a, log=print):
    side = FakeSide(a.fresh_only) if a.robot == 'fake' else SitlSide(a.control, a.observer)
    relay = link = streams = telemetry = None
    sent = []
    try:
        relay = LossyRelay(relay_namespace(a, side.target))
        thread = threading.Thread(target=relay.run, kwargs={'status': lambda line: None}, daemon=True)
        thread.start()
        link = MavLink(LinkSettings(transport='{}_client'.format(a.transport), host='127.0.0.1', port=relay.port,
                                    timesync_interval_s=a.timesync_s if a.timesync_s > 0 else 1e9))
        states = []           # S12 N3 (--events): (perf time, new state) of the program's link state
        link.subscribe('state', lambda old, new, *rest: states.append((time.perf_counter(), new.value)))
        attitude = []
        if a.telemetry:                  # S6.5: our streams (trim on) as teleop asks for them
            from robot.settings import TelemetrySettings
            from robot.streams import Streams
            from robot.telemetry import Telemetry
            telemetry = Telemetry(link, TelemetrySettings(rate_attitude_hz=a.attitude_hz))
            streams = Streams(link, telemetry)
            link.subscribe('message', lambda msg, t: attitude.append((t, msg.time_boot_ms))
                           if msg.get_type() == 'ATTITUDE' else None)
            streams.start()
        link.start()
        time.sleep(a.warmup_s)
        attitude_from = len(attitude)
        stats0 = dict(relay.stats)
        start = time.perf_counter()
        period, k, next_t, failed = 1.0 / a.rate_hz, 0, start, 0
        while time.perf_counter() - start < a.seconds:
            now = time.perf_counter()
            if now < next_t:
                time.sleep(min(next_t - now, 0.01))
                continue
            t_send = time.perf_counter()
            if link.send(mavlink.MAVLink_manual_control_message(1, 0, code(k), 0, 0, 0)):
                sent.append((k, t_send))
            else:
                failed += 1
            k += 1
            next_t += period
            if next_t < time.perf_counter():
                next_t = time.perf_counter() + period
        elapsed = time.perf_counter() - start
        traffic = {key: round((relay.stats[key] - stats0[key]) / elapsed, 1)
                   for key in ('up_in', 'up_bytes', 'down_in', 'down_bytes')}
        attitude = attitude[attitude_from:]
        time.sleep(a.drain_s)
        status = link.status()
    finally:
        if streams is not None:
            streams.close()
            telemetry.close()
        if link is not None:
            link.close()
        if relay is not None:
            relay.stop()
            relay.close()
        side.close()
    applied = [(t, kk) for t, kk in resolve(sent, side.applied) if t >= start]
    row = analyse(sent, applied, 1.0 / a.rate_hz)
    if getattr(a, 'events', False):   # S12 N3: wall clock times for the bench (one clock with the video and the proxy)
        wall = time.time() - time.perf_counter()
        row['events'] = {'start': round(start + wall, 4), 'end': round(start + elapsed + wall, 4),
                         'applied': [round(t + wall, 4) for t, kk in applied if kk is not None],
                         'states': [(round(t + wall, 4), s) for t, s in states],
                         'connects': status.connects}
    row.update(telemetry_staleness(attitude) if a.telemetry else {})
    row.update({'traffic_' + key + '_per_s': v for key, v in traffic.items()})
    row.update(rate_hz=a.rate_hz, timesync_s=a.timesync_s, telemetry=a.telemetry, attitude_hz=a.attitude_hz)
    row.update(robot=a.robot, transport=a.transport, profile=a.profile, seconds=a.seconds, send_failed=failed,
               link_loss=round(status.loss_total or 0.0, 4), rtt_median_s=status.rtt_median_s,
               fresh_only=a.fresh_only, stale_rejected=getattr(getattr(side, 'robot', None), 'stale_rejected', None),
               up_dropped=relay.up.dropped, up_retransmitted=relay.up.retransmitted,
               up_outage_dropped=relay.up.outage_dropped, up_reordered=relay.up.reordered)
    return row


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog='python -m tools.sim.command_age', description=__doc__.split('\n\n')[0])
    p.add_argument('--robot', choices=('fake', 'sitl'), default='fake')
    p.add_argument('--transport', choices=('udp', 'tcp'), default='udp',
                   help='our client to the relay: udp_client, or tcp_client with the TCP model of the link')
    p.add_argument('--control', default='tcp:127.0.0.1:5762', help='SITL: the relay to the robot (SERIAL1)')
    p.add_argument('--observer', default='tcp:127.0.0.1:5763', help='SITL: RC_CHANNELS observer (SERIAL2)')
    p.add_argument('--seconds', type=float, default=60.0)
    p.add_argument('--rate-hz', type=float, default=RATE_HZ, help='S6.5: MANUAL_CONTROL per second (default 25)')
    p.add_argument('--timesync-s', type=float, default=2.0,
                   help='S6.5: our TIMESYNC (RTT probe) interval, s; 0 = off (default 2, LinkSettings)')
    p.add_argument('--telemetry', action='store_true',
                   help='S6.5: request our telemetry streams (robot.streams, trim on) and measure ATTITUDE staleness')
    p.add_argument('--attitude-hz', type=float, default=10.0, help='S6.5: ATTITUDE rate with --telemetry (default 10)')
    p.add_argument('--warmup-s', type=float, default=2.0)
    p.add_argument('--drain-s', type=float, default=3.0)
    p.add_argument('--newest-wins', action='store_true',
                   help='S12 R2: the relay takes a new TCP connection in place of the old one')
    p.add_argument('--fresh-only', action='store_true',
                   help='fake: the robot rejects MANUAL_CONTROL older than the last applied (S6.2 (c))')
    p.add_argument('--out', default=None, help='also write the row as JSON here')
    p.add_argument('--events', action='store_true',
                   help='S12 N3: also write the wall clock time of every command the robot applied and of every '
                        'link state change (for tools/sim/link_bench)')
    add_impairment_arguments(p)
    return parse_impairment_args(p, argv)


def main(argv=None):
    a = parse_args(argv)
    if a.profile is None and not any(getattr(a, n) for n in ('delay_ms', 'loss', 'rate_kbps', 'outage_every')):
        print('command_age: no impairment (try --profile {})'.format('/'.join(sorted(PROFILES))), file=sys.stderr)
    row = run(a)
    text = json.dumps(row, indent=1, ensure_ascii=False)
    print(text)
    if a.out:
        with open(a.out, 'w', encoding='utf-8') as f:
            f.write(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
