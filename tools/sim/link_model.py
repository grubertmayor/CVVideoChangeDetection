"""The Starlink link model of S12 (N2): real rides replayed, a seeded model fitted to them, a 120-s stress trace.

    pixi run link_model --check            # the model against rides it was not fitted on
    pixi run link_model --write-stress     # (re)writes tools/sim/traces/stress_120s.csv

A trace is a list of segments (t_s, dur_s, rtt_ms, loss, episode) as tools/sim/fit_link.py writes them. Every
proxy plays one through tools/link_impairment.py (`--profile starlink-replay | starlink-fit | starlink-stress`, or
`--trace NAME|FILE`): in each segment the one-way delay is RTT / 2 [ПРИПУЩЕННЯ: the same both ways] plus the
profile's slow jitter, the loss is the segment's (both ways [ПРИПУЩЕННЯ: only the downlink is measured]), and an
outage segment cuts the link: both ways for `outage_both` and `outage_unknown`, the downlink only for
`outage_no_failsafe` (the robot never said «Radio Failsafe», so our commands may have reached it) [ПРИПУЩЕННЯ].
The trace loops. Video and MAVLink see the same outages at the same time when they share `--trace-start` (a wall
clock time; tools/sim/link_bench.py passes one) and the seed.

- `starlink-replay`: the ride of 2026-12-20 (tools/sim/traces/ride_2026-12-20b.csv): steady RTT, outages of
  1-14 s. Deterministic.
- `starlink-fit`: seeded. Blocks of 10-30 s [ПРИПУЩЕННЯ] drawn from the ride of 2026-12-15 (RTT, loss phases,
  bursts, short silences), with long outages of 2026-12-20 between them: exponential gaps with the measured mean,
  lengths drawn from the measured ones. The worse of the two days in one model; not a model of Starlink in
  general.
- `starlink-stress`: 120 s from real pieces: normal, high loss, delay spikes, outages of 1, 3, 6 and 14 s, so that
  every short bench cell contains reconnects.
- `starlink-heavy` (S12 N4, trace `heavy`): the user's words, not a record [ПРИПУЩЕННЯ]: the loss is «often 60 % and
  more». Bursts of 30 / 45 / 60 / 80 % loss, 1-5 s long, every 5-20 s, and one 20-s phase at 60 % (the worst case),
  both ways, over the calm 2026-12-20 RTT with 5 % loss between them. The rides themselves show such seconds as short pauses (N4).
- `starlink-recovery` (S12 N4, trace `recovery`): 5 outages each of 1, 3, 6 and 14 s in a seeded order, 20 s of the
  calm 2026-12-20 link between them: recovery compared on at least 5 outages of each length.
"""
import argparse
import bisect
import functools
import math
import random
import statistics
import sys
from pathlib import Path

if __package__ in (None, ''):                      # python tools/sim/link_model.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

TRACES = Path(__file__).resolve().parent / 'traces'
REPLAY = 'ride_2026-12-20b'
# rides whose long outages are already in LONG_OUTAGES_S / LONG_EVERY_S below (2026-12-15 had none, and its time is
# not in their 2907 s: those numbers come from the journals of 2026-12-20)
LONG_COUNTED = ('ride_2026-12-15b', 'ride_2026-12-15c')
STRESS = 'stress_120s'
CUT_BOTH = ('outage_both', 'outage_unknown')
CUT_DOWN_ONLY = ('outage_no_failsafe',)
OUTAGES = CUT_BOTH + CUT_DOWN_ONLY
LONG_S = 3.0                                       # an outage this long is a «long» one (none on 2026-12-15)
BLOCK_S = (10.0, 30.0)                             # [ПРИПУЩЕННЯ] longer than the loss phases (p50 5-9 s) and RTT tau
# long outages of 2026-12-20, from the journals (fit_link, LOST + 3 s): all three sessions, 2907 s in all
LONG_OUTAGES_S = (3.6, 11.14, 9.71, 15.24, 15.38, 11.1, 6.61, 3.88, 9.83, 14.14, 7.09, 5.77, 8.19, 6.51, 8.82, 14.71)
LONG_SECONDS = 2907.0
LONG_EVERY_S = LONG_SECONDS / len(LONG_OUTAGES_S)  # mean time between long outages (~182 s)
FIT_LENGTH_S = 3600.0
TOLERANCE = 0.20
CUT_MIN_S = 0.05
MESSAGE_SPACING_S = 1.0 / 30.0


# -- traces ------------------------------------------------------------------------------------------------------
def fit_sources(folder):
    """S12 F: the rides starlink-fit takes its blocks from: every ride_*.csv in `folder` but the replay, so a ride
    written there by `fit_link RECORD --journal JOURNAL --trace tools/sim/traces/ride_<date><x>.csv` joins it."""
    return tuple(sorted(p.stem for p in Path(folder).glob('ride_*.csv') if p.stem != REPLAY))


def long_outages(folder, sources):
    """(lengths, mean seconds between them): the measured long outages of 2026-12-20, plus the long cuts and the
    time of every source ride not counted in them yet."""
    lengths, seconds = list(LONG_OUTAGES_S), LONG_SECONDS
    for name in sources:
        if name in LONG_COUNTED:
            continue
        trace = read_trace(Path(folder) / (name + '.csv'))
        lengths += [round(d, 3) for _t, d, _r, _l, episode in trace if episode in CUT_BOTH and d >= LONG_S]
        seconds += (trace[-1][0] + trace[-1][1]) if trace else 0.0
    return tuple(lengths), seconds / len(lengths)


def read_trace(path):
    from tools.sim.fit_link import read_trace as read
    return read(path)


FIT_SOURCES = fit_sources(TRACES)        # loss, RTT, short silences (the check: one 2026-12-15 ride against the other)
FIT_SOURCE = FIT_SOURCES[0]
FIT_LONG_OUTAGES_S, FIT_LONG_EVERY_S = long_outages(TRACES, FIT_SOURCES)


@functools.lru_cache(maxsize=16)
def _load(name, seed):
    if name == 'fit':
        return tuple(fit_trace(seed))
    if name.startswith('fit-short:'):                 # the check: one 2026-12-15 ride alone, no long outages
        return tuple(fit_trace(seed, sources=(name.split(':', 1)[1],), long_every_s=None))
    if name == 'stress' or name == STRESS:
        return tuple(stress_trace())
    if name == 'heavy':
        return tuple(heavy_trace(seed))
    if name == 'recovery':
        return tuple(recovery_trace(seed))
    path = Path(name)
    if not path.suffix:
        path = TRACES / (name + '.csv')
    return tuple(read_trace(path))


def load_trace(name, seed=1):
    """Segments of a trace: a name in tools/sim/traces, a CSV path, 'fit' (generated with `seed`) or 'stress'."""
    return list(_load(str(name), int(seed)))


def _clip(segments, a, b, shift):
    """The part of `segments` inside [a, b), moved by `shift`."""
    out = []
    for t, d, rtt, loss, episode in segments:
        s, e = max(a, t), min(b, t + d)
        if e - s > 1e-6:
            out.append((s + shift, e - s, rtt, loss, episode))
    return out


def fit_trace(seed, length_s=FIT_LENGTH_S, sources=FIT_SOURCES, long_every_s=FIT_LONG_EVERY_S,
              long_outages_s=FIT_LONG_OUTAGES_S):
    """A seeded trace `length_s` long (it loops): blocks of the source rides at random places, and long outages.
    The long outages: as many as the measured rate gives for this length, at uniform random times (a Poisson
    process given its count, so every seed has the measured rate), lengths the measured ones in a seeded order."""
    rng = random.Random(('starlink-fit', seed).__repr__())
    srcs = [list(_load(name, 0)) for name in sources]
    weights = [x[-1][0] + x[-1][1] for x in srcs]
    longs = []
    if long_every_s:
        count = max(1, int(round(length_s / long_every_s)))
        lengths = []
        while len(lengths) < count:
            batch = list(long_outages_s)
            rng.shuffle(batch)
            lengths += batch
        free = length_s - sum(lengths[:count])
        times = sorted(rng.uniform(0.0, free) for _ in range(count))
        shift = 0.0
        for t, d in zip(times, lengths):
            longs.append((t + shift, d))
            shift += d
    out, t = [], 0.0
    for start, d in longs + [(length_s, 0.0)]:
        while t < start - 1e-6:
            src = rng.choices(srcs, weights)[0]
            total = src[-1][0] + src[-1][1]
            block = min(rng.uniform(*BLOCK_S), start - t)
            a = rng.uniform(0.0, max(0.0, total - block))
            out.extend(_clip(src, a, a + block, t - a))
            t += block
        if d > 0:
            out.append((t, d, out[-1][2] if out else srcs[0][0][2], 1.0, 'outage_both'))
            t += d
    return out


def _window(name, length, score, short_s=0.0):
    """(start, end) of the `length`-s window of a ride's trace with the highest score and no outage longer than
    `short_s`."""
    segs = list(_load(name, 0))
    end = segs[-1][0] + segs[-1][1]
    best, a = None, 0.0
    while a + length <= end:
        part = _clip(segs, a, a + length, 0.0)
        if not any(x[4] in OUTAGES and x[1] > short_s for x in part):
            value = score(part)
            if best is None or value > best[0]:
                best = (value, a)
        a += 1.0
    if best is None:
        raise ValueError('no {} s window without outages in {}'.format(length, name))
    return best[1], best[1] + length


def _mean_loss(part):
    return sum(x[1] * x[3] for x in part) / sum(x[1] for x in part)


def _max_rtt(part):
    return max((x[2] or 0.0) for x in part)


def stress_trace():
    """120 s from real pieces: see the module docstring. The pieces are found, not hand-picked: the calmest,
    the lossiest and the spikiest windows without outages."""
    calm, lossy = REPLAY, FIT_SOURCE
    plan = [
        (calm, 10.0, lambda p: -_mean_loss(p)),         # normal: 2026-12-20, the lowest loss
        ('outage', 1.0),
        (lossy, 14.0, _mean_loss),                      # 2026-12-15: the highest loss
        ('outage', 3.0),
        (lossy, 15.0, _max_rtt, 0.7),                   # 2026-12-15: the highest RTT spike (with its short silences)
        ('outage', 6.0),
        (calm, 15.0, lambda p: -_mean_loss(p) - _max_rtt(p) / 1000.0),
        ('outage', 14.0),
        (lossy, 20.0, lambda p: -abs(_mean_loss(p) - 0.10)),   # 2026-12-15 typical
        (calm, 22.0, lambda p: -abs(_mean_loss(p) - 0.10)),    # 2026-12-20 typical
    ]
    out, t = [], 0.0
    for step in plan:
        if step[0] == 'outage':
            rtt = out[-1][2] if out else 120.0
            out.append((t, step[1], rtt, 1.0, 'outage_both'))
            t += step[1]
        else:
            name, length, score = step[:3]
            a, b = _window(name, length, score, *step[3:])
            out.extend(_clip(list(_load(name, 0)), a, b, t - a))
            t += length
    return out


HEAVY_LOSSES = (0.30, 0.45, 0.60, 0.80)
HEAVY_BURST_S = (1.0, 5.0)
HEAVY_EVERY_S = (5.0, 20.0)
HEAVY_PHASE = (60.0, 20.0, 0.60)                   # start, length, loss of the worst-case phase
HEAVY_LENGTH_S = 120.0
HEAVY_BASE_LOSS = 0.05                             # [ПРИПУЩЕННЯ] between the bursts: the journal's p50 (6 %)
RECOVERY_LENGTHS_S = (1.0, 3.0, 6.0, 14.0)
RECOVERY_EACH = 5
RECOVERY_GAP_S = 20.0


def _calm(length):
    """`length` s of the calmest 2026-12-20 link (lowest loss, no outage), from t = 0."""
    a, b = _window(REPLAY, length, lambda p: -_mean_loss(p))
    return _clip(list(_load(REPLAY, 0)), a, b, -a)


def _over(base, t, piece):
    """`base` (segments from 0) with the segments of `piece` (from 0) laid over it from `t`."""
    end = t + sum(x[1] for x in piece)
    return _clip(base, 0.0, t, 0.0) + _clip(piece, 0.0, end - t, t) + _clip(base, end, math.inf, 0.0)


def heavy_trace(seed=1, length_s=HEAVY_LENGTH_S):
    """starlink-heavy (see the module docstring): seeded bursts over the calm link, one 20-s phase at 60 %."""
    rng = random.Random(('starlink-heavy', seed).__repr__())
    out = [(t, d, rtt, HEAVY_BASE_LOSS, 'normal') for t, d, rtt, _loss, _e in _calm(length_s)]
    phase_t, phase_len, phase_loss = HEAVY_PHASE
    bursts, t, n = [], 0.0, 0
    while True:
        t += rng.uniform(*HEAVY_EVERY_S)
        length = rng.uniform(*HEAVY_BURST_S)
        if t + length > length_s:
            break
        if not (t + length <= phase_t or t >= phase_t + phase_len):
            t = phase_t + phase_len
            continue
        bursts.append((t, length, HEAVY_LOSSES[n % len(HEAVY_LOSSES)]))
        n += 1
        t += length
    bursts.append((phase_t, phase_len, phase_loss))
    for start, length, loss in sorted(bursts):
        rtt = next((x[2] for x in out if x[0] <= start < x[0] + x[1]), 120.0)
        out = _over(out, start, [(0.0, length, rtt, loss, 'high_loss' if length >= 10 else 'burst')])
    return out


def recovery_trace(seed=1, lengths=RECOVERY_LENGTHS_S, each=RECOVERY_EACH, gap_s=RECOVERY_GAP_S):
    """starlink-recovery (see the module docstring)."""
    rng = random.Random(('starlink-recovery', seed).__repr__())
    order = [x for x in lengths for _ in range(each)]
    rng.shuffle(order)
    calm = _calm(gap_s)
    out, t = [], 0.0
    for length in order:
        out += _clip(calm, 0.0, gap_s, t)
        t += gap_s
        out.append((t, length, out[-1][2], 1.0, 'outage_both'))
        t += length
    return out


def outage_windows(segments, direction):
    """[(start, end)] the trace cuts in this direction ('up' or 'down')."""
    kinds = OUTAGES if direction == 'down' else CUT_BOTH
    return [(t, t + d) for t, d, _rtt, _loss, episode in segments if episode in kinds]


class TraceSchedule:
    """Delay, loss and cuts of one direction over time (seconds since the trace start; the trace loops)."""

    def __init__(self, segments, direction='down'):
        if not segments:
            raise ValueError('empty trace')
        self.starts = [s[0] for s in segments]
        self.length = segments[-1][0] + segments[-1][1]
        rtts = [s[2] for s in segments if s[2] is not None]
        fallback = statistics.median(rtts) if rtts else 0.0
        self.delay_s, last = [], fallback
        for s in segments:
            last = s[2] if s[2] is not None else last
            self.delay_s.append(last / 2000.0)
        self.loss = [s[3] for s in segments]
        # a cut drops what is sent in it (tools/link_impairment.py); a measured silence also holds the spacing of
        # the messages (~1/30 s): the cut is that much shorter, at least CUT_MIN_S [ПРИПУЩЕННЯ]
        self.cuts = [(a, max(a + CUT_MIN_S, b - MESSAGE_SPACING_S)) for a, b in outage_windows(segments, direction)]
        self._cut_starts = [a for a, _b in self.cuts]
        self.median_delay_s = fallback / 2000.0

    def _index(self, since):
        x = since % self.length if since >= 0 else 0.0
        return max(0, bisect.bisect_right(self.starts, x) - 1)

    def delay_at(self, since):
        return self.delay_s[self._index(since)]

    def loss_at(self, since):
        return self.loss[self._index(since)]

    def cut_at(self, since):
        if since < 0:
            return False
        x = since % self.length
        i = bisect.bisect_right(self._cut_starts, x) - 1
        return i >= 0 and x < self.cuts[i][1]

    def cut_between(self, a, b):
        """True when a cut overlaps [a, b] (seconds since the start)."""
        if b < a or not self.cuts:
            return False
        if b - a >= self.length:
            return True
        a = max(a, 0.0)
        base = math.floor(a / self.length) * self.length
        x, y = a - base, b - base
        for lo, hi in ((x, min(y, self.length)), (0.0, y - self.length)):
            if hi < lo:
                continue
            i = bisect.bisect_right(self._cut_starts, hi) - 1
            if i >= 0 and self.cuts[i][1] > lo:
                return True
        return False


# -- the check ---------------------------------------------------------------------------------------------------
def simulate_record(profile, seconds, seed=1, rate_hz=30.0, timesync_s=2.0, step_s=0.05):
    """MAVLink through the model in simulated time: the robot sends `rate_hz` messages a second, we ask TIMESYNC
    every `timesync_s`; rows as a teleop record (fit_link.read_record's form)."""
    from tools.link_impairment import impairment_namespace, impairment_pair
    now = [0.0]
    args = impairment_namespace(profile, seed=seed, clock=lambda: now[0], start_time=0.0, trace_start=None)
    up, down = impairment_pair(args)
    rows, received, last_rx, rtt = [], [], None, None
    next_msg, next_sync, next_row, n = 0.0, 0.0, 0.0, 0
    while True:
        due = [x for x in (up.next_due(), down.next_due()) if x is not None]
        t = min([next_msg, next_sync, next_row] + due)
        if t >= seconds:
            break
        now[0] = t
        if next_msg <= t:
            down.submit(('msg', n), now=t, size=40)
            n += 1
            next_msg += 1.0 / rate_hz
        if next_sync <= t:
            up.submit(('sync', t), now=t, size=60)
            next_sync += timesync_s
        for item in up.pop_due(t):
            down.submit(('answer', item[1]), now=t, size=60)
        for item in down.pop_due(t):
            last_rx = t
            received.append(t)
            if item[0] == 'answer':
                rtt = (t - item[1]) * 1000.0
        if next_row <= t:
            while received and received[0] < t - 0.1:
                received.pop(0)
            silence = None if last_rx is None else (t - last_rx) * 1000.0
            link = 'LOST' if silence is not None and silence >= 3000 else 'CONNECTED'
            rows.append({'t': round(t, 3), 'link': link, 'rtt_ms': None if rtt is None else round(rtt),
                         'silence_ms': silence, 'rx': float(len(received)), 'tx': 2.0, 'armed': True,
                         'sending': True})
            next_row += step_s
    return rows


def _numbers(result, long_only=False):
    s = result['silence_s']
    long_n = result['silences_by_length']['>=3']
    out = {'rtt_p50': result['rtt_ms'].get('p50'), 'rtt_p95': result['rtt_ms'].get('p95'),
           'loss_p50': result['loss'].get('p50'), 'silences_per_min': s.get('n', 0) / result['duration_s'] * 60.0,
           'silence_p50': s.get('p50'), 'silence_p95': s.get('p95'),
           'long_per_hour': long_n / result['duration_s'] * 3600.0}
    if long_only:
        out = {'long_per_hour': out['long_per_hour']}
    return out


def compare(model, real, tolerance=TOLERANCE):
    """[(name, model, real, ratio, ok)] for every number both have."""
    out = []
    for key, r in real.items():
        m = model.get(key)
        if m is None or r is None:
            continue
        ratio = m / r if r else (1.0 if not m else math.inf)
        out.append((key, m, r, ratio, abs(ratio - 1.0) <= tolerance))
    return out


def check(seconds=900.0, seed=1):
    """The model against the rides: replay against its own ride, the fit against a ride it was not fitted on
    (2026-12-15 «c») and the long outages against the 2026-12-20 sessions."""
    from tools.sim import fit_link
    import tools.link_impairment as li
    out = {}
    replay_trace = load_trace(REPLAY)
    replay_real = fit_link.analyse(_rows_from_trace(replay_trace), [], 'replay-trace')
    replay_sim = fit_link.analyse(simulate_record('starlink-replay', replay_trace[-1][0] + replay_trace[-1][1], seed),
                                  [], 'replay-sim')
    out['starlink-replay vs 2026-12-20b'] = compare(_numbers(replay_sim), _numbers(replay_real))
    pairs = match_silences(fit_link.silences(_rows_from_trace(replay_trace)),
                           fit_link.silences(simulate_record('starlink-replay', 440.0, seed)))
    out['starlink-replay: ті самі тиші одна до одної'] = [
        ('matched_share', pairs['matched'] / max(1, pairs['real']), 1.0, pairs['matched'] / max(1, pairs['real']),
         pairs['matched'] >= (1 - TOLERANCE) * pairs['real']),
        ('length_diff_p50_s', pairs['diff_p50'], 0.0, 0.0, pairs['diff_p50'] <= 0.1)]
    sim = fit_link.analyse(simulate_record('starlink-stress', 120.0, seed), [], 'stress')
    out['starlink-stress: обриви ≥ 0.7 с (1, 3, 6, 14)'] = [
        ('outage_{}'.format(i), o['length_s'], want, o['length_s'] / want, abs(o['length_s'] / want - 1) <= TOLERANCE)
        for i, (o, want) in enumerate(zip([x for x in sim['outages']], (1.0, 3.0, 6.0, 14.0)))]
    saved = li.PROFILES['starlink-fit']
    try:      # one 2026-12-15 ride alone (no long outages) against the other one, both ways
        for fitted, held_out in (('ride_2026-12-15b', 'ride_2026-12-15c'), ('ride_2026-12-15c', 'ride_2026-12-15b')):
            held = fit_link.analyse(_rows_from_trace(load_trace(held_out)), [], held_out)
            li.PROFILES['starlink-fit'] = dict(saved, trace='fit-short:' + fitted)
            sim = fit_link.analyse(simulate_record('starlink-fit', seconds, seed), [], 'fit-sim')
            out['модель з {} vs {}'.format(fitted[5:], held_out[5:])] = compare(_numbers(sim), _numbers(held))
        out['поїздки між собою: {} vs {}'.format('2026-12-15b', '2026-12-15c')] = compare(
            _numbers(fit_link.analyse(_rows_from_trace(load_trace('ride_2026-12-15b')), [], 'b')),
            _numbers(fit_link.analyse(_rows_from_trace(load_trace('ride_2026-12-15c')), [], 'c')))
    finally:
        li.PROFILES['starlink-fit'] = saved
    full = fit_link.analyse(simulate_record('starlink-fit', FIT_LENGTH_S, seed), [], 'fit-long')
    out['starlink-fit, довгі обриви vs 2026-12-20 (усі 3 сесії)'] = compare(
        dict(_numbers(full, True), long_p50=statistics.median(
            [o['length_s'] for o in full['outages'] if o['length_s'] >= LONG_S] or [0])),
        {'long_per_hour': 3600.0 / FIT_LONG_EVERY_S, 'long_p50': statistics.median(FIT_LONG_OUTAGES_S)})
    full_numbers = _numbers(full)
    out['starlink-fit повністю (довідково) vs 2026-12-15c'] = compare(
        full_numbers, _numbers(fit_link.analyse(_rows_from_trace(load_trace('ride_2026-12-15c')), [], 'c')))
    return out


def match_silences(real, model, start_s=0.15):
    """{'real', 'matched', 'diff_p50'}: silences of the model that start within start_s of a real one."""
    diffs = []
    for s, d in real:
        near = [dd for ss, dd in model if abs(ss - s) <= start_s]
        if near:
            diffs.append(abs(near[0] - d))
    return {'real': len(real), 'matched': len(diffs),
            'diff_p50': round(statistics.median(diffs), 3) if diffs else None}


def _rows_from_trace(segments, rate_hz=30.0, step_s=0.05):
    """A record (rows) that is the trace itself: what fit_link sees on the real ride, rebuilt from the reduced
    trace (loss as a lower received rate, outages as silence)."""
    rows, t, last_rx = [], 0.0, 0.0
    starts = [s[0] for s in segments]
    end = segments[-1][0] + segments[-1][1]
    while t < end:
        i = max(0, bisect.bisect_right(starts, t) - 1)
        _s, _d, rtt, loss, episode = segments[i]
        cut = episode in OUTAGES
        if not cut:
            last_rx = t
        rows.append({'t': round(t, 3), 'link': 'CONNECTED', 'rtt_ms': rtt, 'silence_ms': (t - last_rx) * 1000.0,
                     'rx': 0.0 if cut else rate_hz / 10.0 * (1.0 - loss), 'tx': 2.0, 'armed': True, 'sending': True})
        t += step_s
    return rows


def write_trace(path, segments):
    from tools.sim.fit_link import write_trace as write
    write(path, segments)


def build_parser():
    p = argparse.ArgumentParser(description='The S12 Starlink link model: check it, write the stress trace.')
    p.add_argument('--check', action='store_true', help='compare the model with the rides (within 20 %%)')
    p.add_argument('--seconds', type=float, default=900.0, help='simulated seconds for the fit check (default 900)')
    p.add_argument('--seed', type=int, default=1)
    p.add_argument('--write-stress', action='store_true', help='write tools/sim/traces/stress_120s.csv')
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.write_stress:
        write_trace(TRACES / (STRESS + '.csv'), stress_trace())
        print('записано', TRACES / (STRESS + '.csv'))
    if args.check:
        for title, rows in check(args.seconds, args.seed).items():
            print(title)
            for key, m, r, ratio, ok in rows:
                print('  {:<18} модель {:>8.3f}  поїздка {:>8.3f}  {:>6.2f}×  {}'.format(
                    key, m, r, ratio, 'так' if ok else 'НІ (> 20 %)'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
