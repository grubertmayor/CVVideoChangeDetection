"""Ride report (S7 C4): what failed on a ride: control, video or the link, in plain Ukrainian.

    pixi run ride_report RECORD.csv [--journal JOURNAL.jsonl] [--video-log APP.log]

Reads a teleop `--record` CSV (and, if given, the ride's journal and the app log) and prints:
- the link timeline: share of time per state, LOST / DEGRADED episodes, silence and RTT; LOST episodes recounted
  with the S7 C1 rule (no message at all for LOST_AFTER_S) next to the recorded ones;
- control: time armed without sending (the robot's RC failsafe starts 0.5 s after our last command: ArduRover 4.6);
- disarms not by us and autopilot failsafe texts (journal);
- the stick -> motor output delay (servo_out columns, S7 C4; older records have none);
- video: freezes / catch-ups / reopens counted from the app log, when given;
- a verdict with links to docs/weak_link_setup.md.
Addresses are masked (robot.privacy). Read-only.
"""
import argparse
import csv
import json
import re
import statistics
import sys
from pathlib import Path

if __package__ in (None, ''):                      # python tools/ride_report.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from robot import privacy  # noqa: E402
from robot.motor_delay import MotorDelay  # noqa: E402
from robot.teleop import command_magnitude  # noqa: E402

LOST_AFTER_S = 3.0                 # S7 C1 default (robot.settings.LinkSettings.lost_after_s)
ARMED_SILENT_WARN_S = 0.5          # armed and not sending longer than this: the robot's RC failsafe may start
GUIDE = 'docs/weak_link_setup.md'
VIDEO_PATTERNS = {                 # app log lines -> counters (approximate: the log is rate-limited)
    'freezes': re.compile(r'втрата пакетів|пошкоджений кадр|затримка потоку|чекаю ключовий кадр|немає сигналу', re.IGNORECASE),
    'catchups': re.compile(r'наздоганяю|catch-?up', re.IGNORECASE),
    'reopens': re.compile(r'перепідключення|reopen', re.IGNORECASE),
}


def _float(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _q(values, q):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))] if ordered else None


def read_record(path):
    with open(path, encoding='utf-8', newline='') as f:
        return list(csv.DictReader(f))


def read_journal(path):
    entries = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    continue                  # a line cut by a crash: skip it, the rest still counts
    return entries


def episodes(rows, state):
    """[(start_t, duration_s)] of consecutive rows in `state`."""
    out, start, last = [], None, None
    for row in rows:
        t = _float(row.get('t'))
        if t is None:
            continue
        if row.get('link') == state:
            if start is None:
                start = t
            last = t
        elif start is not None:
            out.append((start, t - start))
            start = None
    if start is not None:
        out.append((start, last - start))
    return out


def silence_losts(rows, lost_after_s=LOST_AFTER_S):
    """LOST episodes under the S7 C1 rule: silence_ms above lost_after_s."""
    out, inside = [], False
    for row in rows:
        silence = _float(row.get('silence_ms'))
        if silence is None:
            continue
        now_lost = silence / 1000.0 > lost_after_s
        if now_lost and not inside:
            out.append(_float(row.get('t')))
        inside = now_lost
    return out


def armed_silent(rows, warn_s=ARMED_SILENT_WARN_S):
    """[(start_t, duration_s)]: armed, link up, and we sent nothing (sending 0) for longer than warn_s."""
    out, start, last = [], None, None
    for row in rows:
        t = _float(row.get('t'))
        if t is None:
            continue
        silent = row.get('armed') == '1' and row.get('sending') == '0' and row.get('link') in ('CONNECTED',
                                                                                              'DEGRADED')
        if silent:
            start = t if start is None else start
            last = t
        elif start is not None:
            if last - start >= warn_s:
                out.append((start, last - start))
            start = None
    if start is not None and last - start >= warn_s:
        out.append((start, last - start))
    return out


def _servo(text):
    values = {}
    for pair in (text or '').split():
        out, _sep, pwm = pair.partition(':')
        if out.isdigit() and pwm.lstrip('-').isdigit():
            values[int(out)] = int(pwm)
    return values


def motor_delay(rows):
    """The stick -> motor delay from the record (MANUAL_CONTROL x/y/z/r or rc_sent; servo_out + servo_age_ms)."""
    delay = MotorDelay()
    last_servo = None
    # the record has no profile: each axis's neutral is its most frequent sent value (0, or PX4's z 500)
    neutral = {}
    for k in ('x', 'y', 'z', 'r'):
        values = [_float(r.get(k)) for r in rows if r.get('sending') == '1' and _float(r.get(k)) is not None]
        neutral[k] = statistics.mode(values) if values else 0.0
    for row in rows:
        t = _float(row.get('t'))
        if t is None:
            continue
        if row.get('sending') == '1':
            fields = {k: _float(row.get(k)) for k in ('x', 'y', 'z', 'r')}
            sent = _servo(row.get('rc_sent'))
            magnitude = (command_magnitude(None, sent) if sent and all(v is None for v in fields.values())
                         else command_magnitude({k: v or 0.0 for k, v in fields.items()}, None, neutral))
            delay.on_sent(t, magnitude)
        servo, age = _servo(row.get('servo_out')), _float(row.get('servo_age_ms'))
        if servo and age is not None:
            arrived = round(t - age / 1000.0, 3)
            if arrived != last_servo:             # each SERVO_OUTPUT_RAW once (rows repeat it until the next)
                last_servo = arrived
                delay.on_servo(arrived, servo)
    return delay.summary()


def video_counts(path):
    counts = {name: 0 for name in VIDEO_PATTERNS}
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            for name, pattern in VIDEO_PATTERNS.items():
                if pattern.search(line):
                    counts[name] += 1
    return counts


OUR_COMMAND_S = 3.0                # a disarm this soon after our accepted DISARM is ours


def _seconds(entry):
    """Seconds of the day from the journal entry's ISO time, None if it does not parse."""
    match = re.search(r'T(\d\d):(\d\d):(\d\d(?:\.\d+)?)', entry.get('time', ''))
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3)) if match else None


def journal_facts(entries):
    def text(e):
        return e.get('text', '')
    # a disarm journaled «не нами» right after our own DISARM was ours (older journals: S7 C5 fixes the order)
    ours = [_seconds(e) for e in entries if 'DISARM прийнято' in text(e)]
    not_ours = [e for e in entries if text(e).startswith('Роззброєно') and 'не нами' in text(e)
                and not any(0 <= _seconds(e) - t <= OUR_COMMAND_S for t in ours if t is not None)]
    failsafes = [e for e in entries if e.get('source') == 'autopilot' and 'Failsafe' in text(e)
                 and 'Cleared' not in text(e)]
    lost_cfg = [e for e in entries if 'мотори: не знайдено' in text(e) or 'поведінка невідома' in text(e)]
    return not_ours, failsafes, lost_cfg


def outage_facts(entries):
    """S11 A2: counts from the journal's one-line LOST episode summaries."""
    lines = [e.get('text', '') for e in (entries or ()) if "Втрата зв'язку (підсумок)" in e.get('text', '')]
    tx = [int(m.group(1)) for line in lines for m in [re.search(r'надіслано\s+(\d+)\s+пакетів', line)] if m]
    return dict(episodes=len(lines), failsafe=sum('Radio Failsafe: так' in line for line in lines),
                source_changed=sum('адреса робота змінилася: так' in line for line in lines), tx=sum(tx))


def _fmt_s(value):
    return '—' if value is None else '{:.1f} с'.format(value)


def report(rows, entries=None, video=None):
    """The report lines."""
    lines = []
    ts = [_float(r.get('t')) for r in rows if _float(r.get('t')) is not None]
    duration = ts[-1] - ts[0] if len(ts) > 1 else 0.0
    lines.append('== Звіт поїздки: {:.0f} с, {} рядків запису'.format(duration, len(rows)))
    states = {}
    for r in rows:
        states[r.get('link')] = states.get(r.get('link'), 0) + 1
    share = ', '.join('{} {:.0f} %'.format(k, 100.0 * v / len(rows)) for k, v in
                      sorted(states.items(), key=lambda kv: -kv[1]) if k) if rows else '—'
    lines.append('Зв’язок: {}'.format(share))
    lost, degraded = episodes(rows, 'LOST'), episodes(rows, 'DEGRADED')
    new_lost = silence_losts(rows)
    lines.append('  LOST (записано): {} епізодів{}; за правилом S7 C1 (тиша > {:g} с): {}'.format(
        len(lost), '' if not lost else ', найдовший {}'.format(_fmt_s(max(d for _t, d in lost))), LOST_AFTER_S,
        len(new_lost)))
    lines.append('  DEGRADED: {} епізодів{}'.format(len(degraded), '' if not degraded else ', найдовший {}'.format(
        _fmt_s(max(d for _t, d in degraded)))))
    if entries is not None:
        outages = outage_facts(entries)
        if outages['episodes']:
            lines.append('  LOST (журнал): {} епізодів, Radio Failsafe {}, зміна адреси {}, надіслано {} пакетів'.format(
                outages['episodes'], outages['failsafe'], outages['source_changed'], outages['tx']))
    silence = [v / 1000.0 for v in (_float(r.get('silence_ms')) for r in rows) if v is not None]
    rtt = [v for v in (_float(r.get('rtt_ms')) for r in rows) if v is not None]
    if silence:
        lines.append('  тиша від робота: p50 {:.2f} с, p95 {:.2f} с, макс {:.2f} с'.format(
            statistics.median(silence), _q(silence, 0.95), max(silence)))
    if rtt:
        lines.append('  RTT: p50 {:.0f} мс, p95 {:.0f} мс'.format(statistics.median(rtt), _q(rtt, 0.95)))
    gaps = armed_silent(rows)
    if gaps:
        lines.append('Керування: озброєний робот без наших команд {} раз(и): {}'.format(len(gaps), ', '.join(
            't={:.1f} с ({:.1f} с)'.format(t, d) for t, d in gaps[:6])))
    else:
        lines.append('Керування: поки робот озброєний, команди йшли без пауз (> {:g} с)'.format(ARMED_SILENT_WARN_S))
    delay = motor_delay(rows)
    if not any(r.get('servo_out') for r in rows):
        lines.append('Мотори: у записі немає servo_out (запис до S7 C4 або SERVO_OUTPUT_RAW не надходив)')
    else:
        lines.append('Мотори: ' + delay.text())
    not_ours = failsafes = lost_cfg = []
    if entries is not None:
        not_ours, failsafes, lost_cfg = journal_facts(entries)
        lines.append('Журнал: роззброєнь не нами {}; failsafe автопілота {}{}'.format(
            len(not_ours), len(failsafes), '' if not failsafes else ' ({})'.format(', '.join(
                '{} {}'.format(e.get('time', '')[11:19], e.get('text', '')) for e in failsafes[:4]))))
        if lost_cfg:
            lines.append('  після перепідключення конфігурацію втрачено {} раз(и) («мотори: не знайдено»)'.format(
                len(lost_cfg)))
    if video is not None:
        lines.append('Відео (лог застосунку, приблизно): рядків про втрати/«немає сигналу» {freezes}, наздоганяння '
                     '{catchups}, перепідключень {reopens}'.format(**video))
    never = bool(rows) and not any(r.get('link') in ('CONNECTED', 'DEGRADED', 'LOST') for r in rows)
    lines += verdict(lost, new_lost, gaps, not_ours, failsafes, lost_cfg, delay, video, never)
    return [privacy.mask(line) for line in lines]


def verdict(lost, new_lost, gaps, not_ours, failsafes, lost_cfg, delay, video, never=False):
    out = ['Висновок:']
    if never:
        out.append('  - робот жодного разу не відповів HEARTBEAT: адреса/порт, тунель або живлення ({} розділ 3; '
                   'pixi run mav_probe <робот>)'.format(GUIDE))
        return out
    if gaps and (not_ours or failsafes):
        out.append('  - робот роззброївся сам: наші команди припинялись, поки він був озброєний, і спрацював його '
                   'RC failsafe (FS_ACTION). Програму виправлено (S7 C3: той самий робот після перепідключення '
                   'лишає свої налаштування); що робот робить при обриві — pixi run robot_audit <робот> '
                   '({} розділ 6)'.format(GUIDE))
    elif not_ours or failsafes:
        out.append('  - автопілот спрацював сам (failsafe / роззброєння не нами): перевірте pixi run robot_audit '
                   '<робот> ({} розділ 6)'.format(GUIDE))
    if len(lost) > len(new_lost):
        out.append('  - {} із {} записаних LOST були хибними: повідомлення від робота йшли, губились лише '
                   'HEARTBEAT (виправлено в S7 C1)'.format(len(lost) - len(new_lost), len(lost)))
    if new_lost:
        out.append('  - справжніх обривів (тиша > {:g} с): {} — зв’язок: {} розділи 3-4'.format(
            LOST_AFTER_S, len(new_lost), GUIDE))
    if delay.count:
        out.append('  - команди доходять до моторів ({})'.format(delay.text().split(': ', 1)[1]))
    elif delay.missed:
        out.append('  - вихід моторів не змінювався після руху стіка: перевірте на підставці (pixi run robot_setup)')
    if video is not None and (video['freezes'] or video['reopens']):
        out.append('  - відео мало втрати/перепідключення: камера і MTU — {} розділи 1-2, «слабкий зв’язок» '
                   '(docs/weak_link_video.md)'.format(GUIDE))
    if len(out) == 1:
        out.append('  - керування працювало, суттєвих проблем зв’язку не видно')
    return out


def build_parser():
    parser = argparse.ArgumentParser(prog='pixi run ride_report',
                                     description='Звіт поїздки за записом teleop --record: що підвело — керування, '
                                                 'відео чи зв’язок, і що змінити (лише читає файли).')
    parser.add_argument('record', help='CSV запису teleop (--record)')
    parser.add_argument('--journal', default=None, help='журнал поїздки (.jsonl), той самий сеанс')
    parser.add_argument('--video-log', default=None, help='лог застосунку відео (необов’язково)')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        rows = read_record(args.record)
        entries = read_journal(args.journal) if args.journal else None
        video = video_counts(args.video_log) if args.video_log else None
    except OSError as exc:
        print('ride_report: {}'.format(privacy.mask(exc)), file=sys.stderr)
        return 2
    for line in report(rows, entries, video):
        print(line)
    return 0


if __name__ == '__main__':
    import mkl_compat  # noqa: F401  (pixi MKL; the tool itself needs no numpy)
    sys.exit(main())
