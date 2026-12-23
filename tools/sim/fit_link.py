"""What the link did on a ride (S12 N1): numbers for the link model, from the teleop records and journals.

    pixi run fit_link RECORD.csv [--journal JOURNAL.jsonl] [--json OUT.json] [--trace OUT.csv]
    pixi run fit_link --journal JOURNAL.jsonl            # a ride with a journal only (outages from LOST)

Per ride:
- RTT (TIMESYNC, one sample per ~2 s): distribution, how fast it changes (|step| between samples, lag-1
  autocorrelation and the time constant it gives);
- silences (no message from the robot): lengths and the time between them;
- loss level over time and its phases, bursts; the loss is estimated from the received message rate
  (1 - rate / the ride's usual rate) and checked against the loss the journal states;
- whether anything repeats every ~15 s: autocorrelation of RTT, loss and silence at lags 2..60 s against
  the noise band, and the phase of silence starts in the wall clock modulo 15 s (Rayleigh test);
- which outages were in both directions: the autopilot's «Radio Failsafe» (it stops getting our commands)
  during an outage or just after it.
`--trace` writes the reduced trace (segments: start, length, RTT, loss, episode type; no address, no other
column) that tools/link_impairment.py replays as `starlink-replay`.

Limits (stated in the report too): these are MAVLink messages (small, ~30 a second), not video packets; RTT
is a round trip, not the one-way delay; a silence is seen on the way to the PC only; no packet-level video
record exists. Assumptions are marked [ПРИПУЩЕННЯ]. Read-only: the records are never changed.
"""
import argparse
import bisect
import csv
import datetime
import json
import math
import re
import statistics
import sys
from pathlib import Path

if __package__ in (None, ''):                      # python tools/sim/fit_link.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from robot import privacy  # noqa: E402

OUTAGE_MIN_S = 0.25        # [ПРИПУЩЕННЯ] a silence this long at ~30 messages/s is a cut, not loss (0.85**8 < 0.3 %)
FAILSAFE_MIN_S = 0.7       # [ПРИПУЩЕННЯ] the robot's RC failsafe needs ~0.5 s without our commands (journal: ≈ 0.5 с)
FAILSAFE_AFTER_S = 3.0     # its texts travel on the downlink: they may arrive this long after the link is back
LOST_AFTER_S = 3.0         # journal LOST: 3 s of total silence (S7 C1); before 2026-12-16 it was the HEARTBEAT age
HIGH_LOSS = 0.10           # a 1-s window above this loss is the «high» phase (the journal: 5 % <-> 15-18 %)
BURST_LOSS = 0.5           # a 1-s window above this loss, not an outage, is a burst
SPIKE_FACTOR = 2.0         # an RTT sample above this many times the ride's median is a spike
PERIOD_S = 15.0
LAGS_S = range(2, 61)
SEGMENT_S = 1.0
TRACE_FIELDS = ('t_s', 'dur_s', 'rtt_ms', 'loss', 'episode')
EPISODES = ('normal', 'high_loss', 'burst', 'spike', 'outage_both', 'outage_no_failsafe', 'outage_unknown')
LIMITS = ('MAVLink-повідомлення (малі, ~30 за секунду), не відеопакети',
          'RTT — коло туди й назад, не затримка в один бік; затримка в один бік = RTT / 2 [ПРИПУЩЕННЯ]',
          'тиша видна лише на шляху до ПК; на шляху до робота — лише через «Radio Failsafe» автопілота',
          'втрати оцінено з частоти прийнятих повідомлень, не з номерів пакетів [ПРИПУЩЕННЯ]',
          'запису відео на рівні пакетів немає')


def _float(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def quantile(values, q):
    ordered = sorted(values)
    if not ordered:
        return None
    pos = q * (len(ordered) - 1)
    low = int(math.floor(pos))
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def summary(values):
    values = [v for v in values if v is not None]
    if not values:
        return {'n': 0}
    return {'n': len(values), 'p50': round(quantile(values, 0.5), 3), 'p95': round(quantile(values, 0.95), 3),
            'max': round(max(values), 3), 'mean': round(statistics.fmean(values), 3)}


# -- reading ---------------------------------------------------------------------------------------------------
def read_record(path):
    """Rows of a teleop record: t, link, rtt_ms, silence_ms, rx, tx, armed, sending (None where empty)."""
    out = []
    with open(path, encoding='utf-8', newline='') as f:
        for row in csv.DictReader(f):
            t = _float(row.get('t'))
            if t is None:
                continue
            out.append({'t': t, 'link': row.get('link') or '', 'rtt_ms': _float(row.get('rtt_ms')),
                        'silence_ms': _float(row.get('silence_ms')), 'rx': _float(row.get('rx_100ms')),
                        'tx': _float(row.get('tx_100ms')), 'armed': row.get('armed') == '1',
                        'sending': row.get('sending') == '1'})
    return out


def read_journal(path):
    """[(wall datetime, source, text)] of a journal (JSONL)."""
    out = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                when = datetime.datetime.fromisoformat(entry['time'])
            except (ValueError, KeyError, TypeError):
                continue
            out.append((when, entry.get('source') or '', str(entry.get('text') or '')))
    return out


def journal_base(entries):
    """The wall time of the record's t = 0: the teleop start, i.e. the journal's first entry."""
    return entries[0][0] if entries else None


def journal_offsets(entries, base):
    return [((when - base).total_seconds(), source, text) for when, source, text in entries]


# -- extraction ------------------------------------------------------------------------------------------------
def silences(rows, min_s=OUTAGE_MIN_S):
    """[(start_s, length_s)]: every silence at least min_s long, from the peaks of silence_ms."""
    out = []
    prev = None
    for row in rows:
        s = row['silence_ms']
        if s is None:
            continue
        if prev is not None and s < prev[1] and prev[1] >= min_s * 1000:
            out.append((round(prev[0] - prev[1] / 1000.0, 3), round(prev[1] / 1000.0, 3)))
        prev = (row['t'], s)
    if prev is not None and prev[1] >= min_s * 1000:       # the record ended inside a silence
        out.append((round(prev[0] - prev[1] / 1000.0, 3), round(prev[1] / 1000.0, 3)))
    return out


def journal_outages(offsets):
    """[(start_s, length_s)] from LOST episodes of a journal (start = LOST - LOST_AFTER_S): a journal-only ride."""
    out, lost_at = [], None
    for t, source, text in offsets:
        if source != 'link' or '→' not in text:
            continue
        if text.rstrip().endswith('→ LOST'):
            lost_at = t
        elif lost_at is not None and 'LOST →' in text:
            out.append((round(lost_at - LOST_AFTER_S, 3), round(t - lost_at + LOST_AFTER_S, 3)))
            lost_at = None
    return out


def rtt_samples(rows):
    """[(t, rtt_ms)]: one per new TIMESYNC answer (the record repeats the last one between them)."""
    out, last = [], None
    for row in rows:
        v = row['rtt_ms']
        if v is not None and v != last:
            out.append((row['t'], v))
        last = v
    return out


def _cut_seconds(outages, a, b):
    return sum(max(0.0, min(b, s + d) - max(a, s)) for s, d in outages)


def window_rates(rows, outages, step=SEGMENT_S):
    """{t0: messages per second received in that window outside outages, or None when it is mostly cut}."""
    sums, counts = {}, {}
    for row in rows:
        if row['rx'] is None:
            continue
        k = int(row['t'] // step)
        sums[k] = sums.get(k, 0.0) + row['rx']
        counts[k] = counts.get(k, 0) + 1
    rates = {}
    for k in sums:
        a = k * step
        live = step - _cut_seconds(outages, a, a + step)
        # rx_100ms is a 100-ms count sampled every ~50 ms: the mean count x 10 is messages per second
        rates[k * step] = (None if live < 0.5 * step or counts[k] < 3
                           else sums[k] / counts[k] * 10.0 * step / live)
    return rates


def usual_rate(rates, said, window_s=10.0):
    """What the robot sends when nothing is lost. With the loss the journal stated (the program counts it from the
    sequence numbers over 10 s): the median of rate / (1 - stated loss) over those moments; else the ride's p90
    rate [ПРИПУЩЕННЯ]. Returns (rate, how)."""
    refs = []
    times = sorted(rates)
    for t, loss in said:
        i = bisect.bisect_left(times, t - window_s)
        part = [rates[x] for x in times[i:] if x < t and rates[x]]
        if len(part) >= window_s / 2 and loss < 1.0:
            refs.append(statistics.fmean(part) / (1.0 - loss))
    if refs:
        return statistics.median(refs), 'journal'
    values = [r for r in rates.values() if r]
    return (quantile(values, 0.9), 'p90') if values else (None, None)


SMOOTH_WINDOWS = 5         # the loss level: mean over 5 s (one second of ~30 messages is too noisy, +-10 %)


def loss_windows(rates, usual, smooth=SMOOTH_WINDOWS):
    """[(t0, loss)] per window: 1 - received rate / the usual rate, averaged over `smooth` windows around it
    before it is clipped to 0..1 (clipping each noisy second first would bias it up); None for a cut window."""
    items = sorted(rates.items())
    raw = [None if r is None or not usual else 1.0 - r / usual for _t, r in items]
    out = []
    for i, (t, _r) in enumerate(items):
        if raw[i] is None:
            out.append((t, None))
            continue
        part = [x for x in raw[max(0, i - smooth // 2): i + smooth // 2 + 1] if x is not None]
        out.append((t, max(0.0, min(1.0, statistics.fmean(part)))))
    return out


def burst_windows(rates, usual):
    """[(t0, loss)] per single window (not averaged): for bursts."""
    return [(t, None if r is None or not usual else max(0.0, min(1.0, 1.0 - r / usual)))
            for t, r in sorted(rates.items())]


def phases(windows, threshold=HIGH_LOSS, smooth=1):
    """[(kind, start, length, mean loss)]: runs of the loss (already a 5-s mean) above / below the threshold."""
    values = [(t, v) for t, v in windows if v is not None]
    if not values:
        return []
    smoothed = []
    for i, (t, _v) in enumerate(values):
        part = [v for _t, v in values[max(0, i - smooth // 2): i + smooth // 2 + 1]]
        smoothed.append((t, statistics.median(part), values[i][1]))
    out, run = [], None
    for t, s, raw in smoothed:
        kind = 'high' if s >= threshold else 'low'
        if run is None or run[0] != kind:
            if run is not None:
                out.append((run[0], run[1], t - run[1], statistics.fmean(run[2])))
            run = [kind, t, [raw]]
        else:
            run[2].append(raw)
    out.append((run[0], run[1], smoothed[-1][0] + SEGMENT_S - run[1], statistics.fmean(run[2])))
    return out


def bursts(windows, outages):
    """Runs of windows with loss >= BURST_LOSS that are not outages: [(start, length)]."""
    out, run = [], None
    for t, v in windows:
        hit = v is not None and v >= BURST_LOSS
        if hit and run is None:
            run = [t, SEGMENT_S]
        elif hit:
            run[1] += SEGMENT_S
        elif run is not None:
            out.append(tuple(run))
            run = None
    if run is not None:
        out.append(tuple(run))
    return out


def autocorr(series, lag):
    """Pearson correlation of a series with itself `lag` steps later; None if too short or flat."""
    if lag >= len(series) - 2:
        return None
    a, b = series[:-lag], series[lag:]
    ma, mb = statistics.fmean(a), statistics.fmean(b)
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


def periodicity(series, step_s):
    """{'lag_s', 'r', 'r15', 'band'}: the strongest autocorrelation over LAGS_S, the one at 15 s, and the 95 %
    noise band (1.96 / sqrt(n)); `repeats` is True when the 15-s value stands above the band and is a local
    peak (not just a slow trend)."""
    n = len(series)
    if n < 30:
        return {'n': n, 'repeats': None}
    band = 1.96 / math.sqrt(n)
    rs = {}
    for lag_s in LAGS_S:
        lag = int(round(lag_s / step_s))
        if lag >= 1:
            r = autocorr(series, lag)
            if r is not None:
                rs[lag_s] = r
    if not rs:
        return {'n': n, 'repeats': None}
    best = max(rs, key=rs.get)
    r15 = rs.get(int(PERIOD_S))
    neighbours = [rs.get(int(PERIOD_S) + d) for d in (-3, 3)]
    peak = r15 is not None and all(x is None or r15 > x for x in neighbours)
    return {'n': n, 'lag_s': best, 'r': round(rs[best], 3), 'r15': None if r15 is None else round(r15, 3),
            'band': round(band, 3), 'repeats': bool(r15 is not None and r15 > band and peak)}


def rayleigh(phases_s, period=PERIOD_S):
    """Concentration of event times modulo `period`: (R, p) of the Rayleigh test (p small = they cluster)."""
    n = len(phases_s)
    if n < 3:
        return None, None
    c = sum(math.cos(2 * math.pi * x / period) for x in phases_s)
    s = sum(math.sin(2 * math.pi * x / period) for x in phases_s)
    r = math.hypot(c, s) / n
    z = n * r * r
    p = math.exp(-z) * (1 + (2 * z - z * z) / (4 * n) - (24 * z - 132 * z ** 2 + 76 * z ** 3 - 9 * z ** 4) / (288 * n * n))
    return round(r, 3), round(max(0.0, min(1.0, p)), 4)


def directions(outages, offsets, rows):
    """Per outage: 'outage_both' when the autopilot said «Radio Failsafe» (or «... Cleared») during it or within
    FAILSAFE_AFTER_S after it; 'outage_no_failsafe' when it was long enough, we were sending to an armed robot
    and no such text came (the uplink may have stayed, or the text itself was lost); else 'outage_unknown'."""
    failsafe = sorted(t for t, source, text in offsets if source == 'autopilot' and 'radio failsafe' in text.lower())
    times = [r['t'] for r in rows]
    out = []
    for start, length in outages:
        end = start + length
        i = bisect.bisect_left(failsafe, start)
        seen = i < len(failsafe) and failsafe[i] <= end + FAILSAFE_AFTER_S
        if seen and length >= FAILSAFE_MIN_S:
            kind = 'outage_both'
        elif not offsets:
            kind = 'outage_unknown'
        else:
            j = bisect.bisect_left(times, start)
            row = rows[j - 1] if 0 < j <= len(rows) else None
            driving = row is not None and row['armed'] and row['sending']
            kind = 'outage_no_failsafe' if driving and length >= FAILSAFE_MIN_S else 'outage_unknown'
        out.append((start, length, kind))
    return out


def stated_loss(offsets):
    """[(t, loss)] the journal stated («втрати N %»): the program's own loss from the sequence numbers."""
    out = []
    for t, source, text in offsets:
        m = re.search(r'втрати (\d+) %', text)
        if source == 'link' and m:
            out.append((t, int(m.group(1)) / 100.0))
    return out


def alignment(rows, offsets):
    """Median |journal LOST - record LOST start| in s: whether t = 0 of the record is the journal's first entry."""
    record = [r['t'] for a, r in zip(rows, rows[1:]) if r['link'] == 'LOST' and a['link'] != 'LOST']
    journal = [t for t, source, text in offsets if source == 'link' and text.rstrip().endswith('→ LOST')]
    diffs = [min(abs(t - x) for x in record) for t in journal if record and rows[0]['t'] <= t <= rows[-1]['t']]
    return round(statistics.median(diffs), 3) if diffs else None


# -- the ride --------------------------------------------------------------------------------------------------
def analyse(rows=None, entries=None, name='ride'):
    rows = rows or []
    entries = entries or []
    base = journal_base(entries)
    offsets = journal_offsets(entries, base) if base else []
    if rows:
        outages = silences(rows)
        span = (rows[0]['t'], rows[-1]['t'])
    else:
        outages = journal_outages(offsets)
        span = (offsets[0][0], offsets[-1][0]) if offsets else (0.0, 0.0)
    kinds = directions(outages, offsets, rows)
    said = stated_loss(offsets)
    rates = window_rates(rows, outages) if rows else {}
    usual, usual_how = usual_rate(rates, said)
    windows = loss_windows(rates, usual)
    rtts = rtt_samples(rows)
    values = [v for _t, v in rtts]
    steps = [abs(b[1] - a[1]) for a, b in zip(rtts, rtts[1:])]
    dts = [b[0] - a[0] for a, b in zip(rtts, rtts[1:])]
    r1 = autocorr(values, 1) if len(values) > 3 else None
    dt = statistics.median(dts) if dts else None
    tau = round(-dt / math.log(r1), 2) if r1 and 0 < r1 < 1 and dt else None
    lengths = [d for _s, d in outages]
    gaps = [b[0] - (a[0] + a[1]) for a, b in zip(outages, outages[1:])]
    out = {'name': name, 'duration_s': round(span[1] - span[0], 1), 'source': 'record' if rows else 'journal',
           'journal': bool(entries), 'alignment_s': alignment(rows, offsets) if rows and offsets else None,
           'rtt_ms': summary(values), 'rtt_step_ms': summary(steps), 'rtt_sample_s': dt,
           'rtt_lag1_r': None if r1 is None else round(r1, 3), 'rtt_tau_s': tau,
           'rtt_spikes': sum(1 for v in values if values and v > SPIKE_FACTOR * statistics.median(values)),
           'silence_s': summary(lengths), 'silence_gap_s': summary(gaps),
           'silences_by_length': {k: sum(1 for x in lengths if x >= lo) for k, lo in
                                  (('>=0.25', 0.25), ('>=0.5', 0.5), ('>=1', 1.0), ('>=2', 2.0), ('>=3', 3.0),
                                   ('>=6', 6.0), ('>=10', 10.0))},
           'outages': [{'start_s': round(s, 2), 'length_s': round(d, 2), 'kind': k} for s, d, k in kinds if d >= 1.0],
           'directions': {k: sum(1 for _s, d, kk in kinds if kk == k and d >= FAILSAFE_MIN_S) for k in EPISODES[4:]},
           'usual_rx_per_s': None if usual is None else round(usual, 1), 'usual_rx_from': usual_how}
    lossv = [v for _t, v in windows if v is not None]
    out['loss'] = summary(lossv)
    ph = phases(windows)
    out['phases'] = {k: {'n': sum(1 for p in ph if p[0] == k),
                         'length_s': summary([p[2] for p in ph if p[0] == k]),
                         'loss': summary([p[3] for p in ph if p[0] == k])} for k in ('low', 'high')}
    b = bursts(burst_windows(rates, usual), outages)
    out['bursts'] = {'n': len(b), 'length_s': summary([x[1] for x in b])}
    if said and windows:
        pairs = []
        times = [t for t, _v in windows]
        for t, v in said:
            i = bisect.bisect_left(times, t - 10.0)       # the program's loss window is 10 s
            part = [x for tt, x in windows[i:] if tt < t and x is not None]
            if part:
                pairs.append((v, statistics.fmean(part)))
        out['loss_check'] = {'n': len(pairs), 'stated_p50': round(quantile([p[0] for p in pairs], 0.5), 3) if pairs else None,
                             'estimated_p50': round(quantile([p[1] for p in pairs], 0.5), 3) if pairs else None}
    period = {}
    if rtts and dt:
        period['rtt'] = periodicity(values, dt)
    if lossv:
        period['loss'] = periodicity([v if v is not None else 1.0 for _t, v in windows], SEGMENT_S)
    if rows:
        cut = [1.0 if _cut_seconds(outages, k * 0.5, k * 0.5 + 0.5) > 0 else 0.0
               for k in range(int(span[0] / 0.5), int(span[1] / 0.5))]
        period['silence'] = periodicity(cut, 0.5)
    if base is not None and outages:
        wall = [(base + datetime.timedelta(seconds=s)) for s, _d in outages]
        r, p = rayleigh([w.second + w.microsecond / 1e6 for w in wall])
        period['silence_start_mod15'] = {'n': len(wall), 'R': r, 'p': p}
    if base is not None and rtts:
        spikes = [base + datetime.timedelta(seconds=t) for t, v in rtts if v > SPIKE_FACTOR * statistics.median(values)]
        r, p = rayleigh([w.second + w.microsecond / 1e6 for w in spikes])
        period['rtt_spike_mod15'] = {'n': len(spikes), 'R': r, 'p': p}
    out['period_15s'] = period
    out['_trace'] = reduced_trace(rows, rtts, windows, kinds, span) if rows else []
    return out


def reduced_trace(rows, rtts, windows, kinds, span):
    """Segments [(t_s, dur_s, rtt_ms, loss, episode)] from the ride start: 1-s segments of the RTT and the loss,
    cut where an outage starts and ends; an outage is its own segment (loss 1). Time counts from the record's
    first row."""
    t0 = span[0]
    rtt_t = [t for t, _v in rtts]
    median_rtt = statistics.median([v for _t, v in rtts]) if rtts else None
    loss_at = dict(windows)
    cuts = sorted((s, s + d, k) for s, d, k in kinds)
    edges = set()
    k = math.floor(t0)
    while k < span[1]:
        edges.add(float(k))
        k += SEGMENT_S
    for s, e, _k in cuts:
        edges.update((max(t0, s), min(span[1], e)))
    edges.update((t0, span[1]))
    edges = sorted(x for x in edges if t0 <= x <= span[1]
                   and not any(s < x < e for s, e, _k in cuts))          # an outage stays one segment
    out = []
    for a, b in zip(edges, edges[1:]):
        if b - a < 1e-3:
            continue
        mid = (a + b) / 2
        inside = next((kk for s, e, kk in cuts if s <= mid < e), None)
        i = bisect.bisect_right(rtt_t, mid) - 1
        rtt = rtts[i][1] if i >= 0 else (rtts[0][1] if rtts else None)
        if inside:
            out.append((a - t0, b - a, rtt, 1.0, inside))
            continue
        loss = loss_at.get(math.floor(mid / SEGMENT_S) * SEGMENT_S)
        loss = 0.0 if loss is None else loss
        episode = ('burst' if loss >= BURST_LOSS else 'spike' if rtt and median_rtt and rtt > SPIKE_FACTOR * median_rtt
                   else 'high_loss' if loss >= HIGH_LOSS else 'normal')
        out.append((a - t0, b - a, rtt, loss, episode))
    return out


def write_trace(path, segments):
    with open(path, 'w', encoding='utf-8', newline='') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(TRACE_FIELDS)
        for t, d, rtt, loss, episode in segments:
            w.writerow(('{:.3f}'.format(t), '{:.3f}'.format(d), '' if rtt is None else '{:.0f}'.format(rtt),
                        '{:.3f}'.format(loss), episode))


def read_trace(path):
    out = []
    with open(path, encoding='utf-8', newline='') as f:
        for row in csv.DictReader(f):
            out.append((float(row['t_s']), float(row['dur_s']), _float(row['rtt_ms']), float(row['loss']),
                        row['episode']))
    return out


# -- the report ------------------------------------------------------------------------------------------------
def _s(d, key='p50', fmt='{:.0f}'):
    v = d.get(key) if d else None
    return '-' if v is None else fmt.format(v)


def report(result):
    r = result
    lines = ['Поїздка {} ({}; {:.0f} с{})'.format(r['name'], 'запис' if r['source'] == 'record' else 'лише журнал',
                                                r['duration_s'], '; журнал є' if r['journal'] else '')]
    if r['rtt_ms'].get('n'):
        lines.append('  RTT, мс: p50 {} p95 {} max {}; крок між вимірами (~{} с) p50 {} p95 {}; tau {} с; сплесків '
                     '(> {}× медіани) {}'.format(_s(r['rtt_ms']), _s(r['rtt_ms'], 'p95'), _s(r['rtt_ms'], 'max'),
                                                 _s({'v': r['rtt_sample_s']}, 'v', '{:.1f}'), _s(r['rtt_step_ms']),
                                                 _s(r['rtt_step_ms'], 'p95'), r['rtt_tau_s'], SPIKE_FACTOR,
                                                 r['rtt_spikes']))
    lines.append('  тиша, с: {} шт, p50 {} p95 {} max {}; між ними p50 {} с; за довжиною {}'.format(
        r['silence_s'].get('n', 0), _s(r['silence_s'], 'p50', '{:.2f}'), _s(r['silence_s'], 'p95', '{:.2f}'),
        _s(r['silence_s'], 'max', '{:.1f}'), _s(r['silence_gap_s'], 'p50', '{:.1f}'),
        ', '.join('{} с: {}'.format(k, v) for k, v in r['silences_by_length'].items())))
    if r['loss'].get('n'):
        ph = r['phases']
        lines.append('  втрати (оцінка): p50 {:.1%} p95 {:.1%}; фази: низькі {} шт по p50 {} с ({}), високі {} шт по '
                     'p50 {} с ({}); сплески ≥ {:.0%}: {} шт'.format(
                         r['loss']['p50'], r['loss']['p95'], ph['low']['n'], _s(ph['low']['length_s']),
                         _s(ph['low']['loss'], 'p50', '{:.1%}'), ph['high']['n'], _s(ph['high']['length_s']),
                         _s(ph['high']['loss'], 'p50', '{:.1%}'), BURST_LOSS, r['bursts']['n']))
    if r.get('loss_check'):
        c = r['loss_check']
        lines.append('  втрати, перевірка з журналом: {} записів, журнал p50 {} / оцінка p50 {}'.format(
            c['n'], _s(c, 'stated_p50', '{:.1%}'), _s(c, 'estimated_p50', '{:.1%}')))
    d = r['directions']
    lines.append('  обриви ≥ {} с: в обидва боки (Radio Failsafe) {}, без Failsafe {}, невідомо {}'.format(
        FAILSAFE_MIN_S, d['outage_both'], d['outage_no_failsafe'], d['outage_unknown']))
    for key, p in r['period_15s'].items():
        if 'repeats' in p:
            lines.append('  ~15 с у {}: найсильніший лаг {} с (r {}), r(15 с) {}, шум ±{} → {}'.format(
                key, p.get('lag_s', '-'), p.get('r', '-'), p.get('r15', '-'), p.get('band', '-'),
                {True: 'повторюється', False: 'не видно', None: 'замало даних'}[p['repeats']]))
        else:
            lines.append('  {} за годинником mod 15 с: {} подій, R {}, p {} → {}'.format(
                key, p['n'], p['R'], p['p'], 'групуються' if p['p'] is not None and p['p'] < 0.01 else 'не групуються'))
    if r['alignment_s'] is not None:
        lines.append('  узгодження запису з журналом (LOST): медіана {} с'.format(r['alignment_s']))
    return [privacy.mask(x) for x in lines]


# -- S12 N4: the video's own loss ---------------------------------------------------------------------------------
RTP_PAYLOAD_BYTES = 1400        # as video_advice.rtp_loss_ratio


def video_refit(video, mavlink_loss):
    """From a `video_link_check --json` result taken on the robot: its RTP loss against the MAVLink loss of the same
    ride (the journal's), as the --loss-scale of the video link (link_impairment / link_bench --video-loss-scale)."""
    logs = video.get('logs_analysis') or video.get('logs') or {}
    packets, frames = video.get('packets') or {}, video.get('frames') or {}
    missed = logs.get('rtp_missed', 0) or 0
    received = (packets.get('bytes') or 0) / float(RTP_PAYLOAD_BYTES)
    rtp_loss = missed / (received + missed) if received + missed > 0 else None
    scale = None
    if rtp_loss is not None and mavlink_loss:
        scale = round(rtp_loss / mavlink_loss, 2)
    return {'rtp_loss': None if rtp_loss is None else round(rtp_loss, 4), 'rtp_late': logs.get('rtp_late', 0),
            'freezes': frames.get('freezes'), 'longest_freeze_s': frames.get('longest_freeze_s'),
            'frozen_s': frames.get('frozen_s'), 'mavlink_loss': mavlink_loss, 'loss_scale': scale}


def video_lines(v):
    lines = ['Відео (video_link_check): втрати RTP {}, запізнілих {}, завмирань {} (найдовше {} с)'.format(
        '-' if v['rtp_loss'] is None else '{:.1%}'.format(v['rtp_loss']), v['rtp_late'],
        '-' if v['freezes'] is None else v['freezes'], '-' if v['longest_freeze_s'] is None else
        '{:.1f}'.format(v['longest_freeze_s']))]
    if v['loss_scale'] is not None:
        lines.append('  MAVLink у цій поїздці {:.1%} → для відео: --loss-scale {:g} (link_bench --video-loss-scale)'
                     .format(v['mavlink_loss'], v['loss_scale']))
    else:
        lines.append('  масштабу немає: потрібні втрати MAVLink тієї ж поїздки (журнал «втрати N %»)')
    return lines


def build_parser():
    p = argparse.ArgumentParser(description='Link numbers from teleop records and journals (S12 N1).')
    p.add_argument('record', nargs='?', help='teleop --record CSV (rtt_ms, silence_ms, rx_100ms, tx_100ms, link)')
    p.add_argument('--journal', help='the ride\'s journal (JSONL)')
    p.add_argument('--name', help='ride name in the report (default: the file name)')
    p.add_argument('--json', help='write the numbers as JSON here')
    p.add_argument('--trace', help='write the reduced trace (t_s, dur_s, rtt_ms, loss, episode) here')
    p.add_argument('--video-json', help='S12 N4: video_link_check --json of the same ride: the video\'s loss '
                                        'against MAVLink\'s, as the video link\'s --loss-scale')
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.record and not args.journal:
        build_parser().error('give a record, a journal or both')
    rows = read_record(args.record) if args.record else []
    entries = read_journal(args.journal) if args.journal else []
    name = args.name or Path(args.record or args.journal).stem
    result = analyse(rows, entries, name)
    for line in report(result):
        print(line)
    print('Обмеження: ' + '; '.join(LIMITS) + '.')
    if args.video_json:
        with open(args.video_json, encoding='utf-8') as f:
            video = json.load(f)
        said = [v for _t, v in stated_loss(journal_offsets(entries, journal_base(entries)))] if entries else []
        mavlink = statistics.median(said) if said else (result.get('loss') or {}).get('p50')
        result['video'] = video_refit(video, mavlink)
        for line in video_lines(result['video']):
            print(privacy.mask(line))
    trace = result.pop('_trace')
    if args.json:
        with open(args.json, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
    if args.trace:
        if not trace:
            print('трасу не записано: потрібен запис поїздки (CSV)')
            return 1
        write_trace(args.trace, trace)
    return 0


if __name__ == '__main__':
    sys.exit(main())
