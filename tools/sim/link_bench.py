"""Video and control over one link model at the same time: one table and one JSON (S12 N3).

    pixi run link_bench                                        # the baseline matrix (see DEFAULT_*), 120 s a cell
    pixi run link_bench --cameras weak --links starlink-stress --modes pyav-tcp --repeat 3
    pixi run link_bench --links starlink-replay --modes pyav-udp,ffmpeg-udp --set rtsp_stall_timeout_ms=3000

Per cell (camera x link x backend-transport) it starts, on loopback only:
- tools/sim/bench_camera (once per camera: MediaMTX + FFmpeg, a burnt-in clock in every frame);
- tools/sim/rtsp_impair_proxy with the link profile in front of it;
- tools/video_link_check: the app's own CaptureWorker with that backend and transport and today's defaults
  (`--settings defaults`, detection off), every shown frame timed (`--timeline`);
- tools/sim/command_age: our MavLink client sends MANUAL_CONTROL at 25 Hz through tools/sim/lossy_relay with the
  same profile and the same transport to fake_robot; every command the robot applies is timed (`--events`).
The proxies of one cell get the same `--trace-start` and seed: video and control lose the link together.

Measured (summarise()): video delay of the shown frame p50 / p95, frozen time, longest freeze, damaged frames shown,
reopens, video recovery (link back -> the first new frame: shown after the link came back and taken after the
outage started) per outage length, reopens with no outage near them (needless); command age at the robot p50 /
p95, longest gap between commands at the robot, false LOST (LOST without 3 s of cut), control recovery (link
back -> the first command at the robot, and -> CONNECTED in the program); traffic both ways (proxy and relay
counters) and CPU of the video and control processes. Outage times come from the trace (trace profiles only).
"""
import argparse
import ast
import ctypes
import json
import os
import statistics
import socket
import subprocess
import sys
import time
from pathlib import Path

if __package__ in (None, ''):                      # python tools/sim/link_bench.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.sim.link_model import TraceSchedule, load_trace  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CAMERAS = ('weak', 'typical480')
DEFAULT_LINKS = ('starlink-replay', 'starlink-fit', 'starlink-stress', 'lte-bad', 'relay-tcp-like', 'none')
DEFAULT_MODES = ('pyav-tcp', 'pyav-udp')
def _trace_links():
    from tools.link_impairment import PROFILES
    return tuple(name for name, values in PROFILES.items() if values.get('trace'))


TRACE_LINKS = _trace_links()     # starlink-replay, -fit, -stress; S12 N4: -heavy, -recovery
BUCKETS = ((0.25, 1.5, '1'), (1.5, 4.5, '3'), (4.5, 9.0, '6'), (9.0, 1e9, '14'))   # outage length -> its column
NEAR_OUTAGE_S = 5.0        # a reopen within this long after an outage belongs to it
LOST_AFTER_S = 3.0
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
START_AHEAD_S = 4.0        # the trace starts this long after the cell's processes are started


def _start(module_args, log_path, env=None):
    log = open(log_path, 'w', encoding='utf-8')
    proc = subprocess.Popen([sys.executable, '-m'] + module_args, cwd=str(ROOT), stdout=log,
                            stderr=subprocess.STDOUT, creationflags=CREATE_NO_WINDOW,
                            env=dict(os.environ, PYTHONIOENCODING='utf-8', **(env or {})))
    return proc, log


def _stop(proc_log):
    from tools.sim.video_bench import _stop as stop
    stop(proc_log)


def cpu_seconds(proc):
    """User + kernel CPU of a finished child (Windows: GetProcessTimes on its handle), or None."""
    handle = getattr(proc, '_handle', None)
    if sys.platform != 'win32' or handle is None:
        return None
    ft = [ctypes.c_ulonglong() for _ in range(4)]
    ok = ctypes.windll.kernel32.GetProcessTimes(int(handle), *[ctypes.byref(x) for x in ft])
    return (ft[2].value + ft[3].value) / 1e7 if ok else None


# -- outages of a cell -----------------------------------------------------------------------------------------
def outage_windows(link, seed, trace_start, t_from, t_to, direction='down'):
    """[(start, end)] wall clock times the trace cuts this direction inside [t_from, t_to]; [] for other links."""
    if link not in TRACE_LINKS:
        return []
    from tools.link_impairment import PROFILES
    sched = TraceSchedule(load_trace(PROFILES[link]['trace'], seed), direction)
    out = []
    k = int((t_from - trace_start) // sched.length) - 1
    while trace_start + k * sched.length < t_to:
        base = trace_start + k * sched.length
        out += [(base + a, base + b) for a, b in sched.cuts if base + b > t_from and base + a < t_to]
        k += 1
    return out


def bucket(length):
    for low, high, name in BUCKETS:
        if low <= length < high:
            return name
    return None


def _q(values, q):
    if not values:
        return None
    ordered = sorted(values)
    pos = q * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def video_recovery(frames, outages):
    """{bucket: [s]}: link back -> the first frame shown after it whose burnt-in time is after the outage start
    (a frame from before the outage, delivered late, is not a recovery)."""
    out = {}
    for start, end in outages:
        name = bucket(end - start)
        if name is None:
            continue
        for wall, delay, smeared in frames:
            if wall >= end and delay is not None and wall - delay / 1000.0 >= start and not smeared:
                out.setdefault(name, []).append(round(wall - end, 3))
                break
    return out


def needless(times, outages):
    """Reconnects with no outage in the NEAR_OUTAGE_S before them (the old connection had nothing to come back
    from)."""
    return sum(1 for t in times if not any(a - 0.5 <= t <= b + NEAR_OUTAGE_S for a, b in outages))


def control_numbers(events, outages_up, outages_down):
    applied = events.get('applied') or []
    states = events.get('states') or []
    recovery, connected = {}, {}
    for start, end in outages_up:
        name = bucket(end - start)
        if name is None:
            continue
        nxt = next((t for t in applied if t >= end), None)
        if nxt is not None:
            recovery.setdefault(name, []).append(round(nxt - end, 3))
    for start, end in outages_down:
        name = bucket(end - start)
        if name is None:
            continue
        before = [s for t, s in states if t <= end]
        if before and before[-1] != 'CONNECTED':
            nxt = next((t for t, s in states if t > end and s == 'CONNECTED'), None)
            if nxt is not None:
                connected.setdefault(name, []).append(round(nxt - end, 3))
    false_lost = 0
    for t, s in states:
        if s == 'LOST' and outages_down is not None:
            covered = any(a <= t - LOST_AFTER_S + 0.25 and b >= t - 0.25 for a, b in outages_down)
            false_lost += 0 if covered else 1
    return recovery, connected, false_lost


def summarise(cell, video, timeline, control, proxy, outages_down, outages_up, trace_known):
    f = (video or {}).get('frames') or {}
    frames = (timeline or {}).get('frames') or []
    reopen_times = (timeline or {}).get('reopens') or []
    row = dict(cell)
    row.update({
        'delay_p50_ms': f.get('delay_p50_ms'), 'delay_p95_ms': f.get('delay_p95_ms'),
        'frozen_s': round(f.get('frozen_s', 0.0), 2), 'longest_freeze_s': round(f.get('longest_freeze_s', 0.0), 2),
        'damaged_shown': f.get('smeared', 0), 'frames_shown': f.get('frames', 0),
        'reopens': (video or {}).get('reopens'), 'video_error': (video or {}).get('error'),
        # S12 R1: full opens tried and those wasted (the old session came back first)
        'video_attempts': (video or {}).get('attempts'), 'video_needless_attempts': (video or {}).get('needless_attempts'),
        'video_probes': (video or {}).get('probes'),
    })
    if trace_known:
        rec = video_recovery(frames, outages_down)
        row['video_recovery'] = {k: {'n': len(v), 'p50': _q(v, 0.5), 'p95': _q(v, 0.95), 'max': max(v)}
                                 for k, v in sorted(rec.items())}
        row['video_recovery_missing'] = sum(1 for a, b in outages_down if bucket(b - a)) - sum(
            len(v) for v in rec.values())
        row['video_needless_reopens'] = needless(reopen_times, outages_down)
    if control:
        ev = control.get('events') or {}
        row.update({'command_age_p50_ms': _ms(control.get('age_p50_s')), 'command_age_p95_ms': _ms(control.get('age_p95_s')),
                    'command_gap_max_s': control.get('freeze_max_s'),
                    'control_up_bps': _bps(control.get('traffic_up_bytes_per_s')),
                    'control_down_bps': _bps(control.get('traffic_down_bytes_per_s')),
                    'control_connects': ev.get('connects')})
        if trace_known:
            rec, conn, false_lost = control_numbers(ev, outages_up, outages_down)
            row['control_recovery'] = {k: {'n': len(v), 'p50': _q(v, 0.5), 'max': max(v)} for k, v in sorted(rec.items())}
            row['connected_recovery'] = {k: {'n': len(v), 'p50': _q(v, 0.5), 'max': max(v)}
                                         for k, v in sorted(conn.items())}
            row['false_lost'] = false_lost
            if ev.get('connects') is not None:
                row['control_needless_reconnects'] = max(0, ev['connects'] - 1 - sum(
                    1 for a, b in outages_down if b - a >= LOST_AFTER_S))
    if proxy:
        seconds = proxy.get('_seconds') or cell.get('seconds') or 1.0
        down = proxy.get('udp down bytes', 0) + proxy.get('interleaved bytes', 0)
        row['video_down_kbps'] = round(down * 8 / 1000.0 / seconds, 1)
        row['video_up_kbps'] = round(proxy.get('udp up bytes', 0) * 8 / 1000.0 / seconds, 1)
    return row


def _ms(v):
    return None if v is None else round(v * 1000.0, 1)


def _bps(v):
    return None if v is None else round(v * 8 / 1000.0, 1)          # bytes/s -> kbit/s


def proxy_counters(log_path):
    """The last counters line of rtsp_impair_proxy's log ({name: count}, printed every second: '_seconds' is how
    many lines there were) or {}."""
    try:
        lines = [x for x in Path(log_path).read_text(encoding='utf-8', errors='replace').splitlines()
                 if x.startswith('proxy: {')]
    except OSError:
        return {}
    if not lines:
        return {}
    try:
        out = dict(ast.literal_eval(lines[-1][len('proxy: '):]))
    except (ValueError, SyntaxError):
        return {}
    out['_seconds'] = len(lines)
    return out


# -- the table -------------------------------------------------------------------------------------------------
HEADER = ['cell', 'delay p50/p95', 'frozen/longest s', 'damaged', 'reopens (needless) tries/wasted',
          'video rec 1/3/6/14 s',
          'cmd age p50/p95', 'cmd gap s', 'ctl rec 1/3/6/14 s', 'CONNECTED rec', 'false LOST', 'CPU v/c %',
          'kbit/s v/c']


def _rec(d):
    """p50 per outage length; with several outages of a length (S12 N4) also the worst: '0.6 (2.4)'."""
    if not d:
        return '-'

    def one(k):
        if k not in d:
            return '-'
        x = d[k]
        return '{:.1f}'.format(x['p50']) + (' ({:.1f})'.format(x['max']) if x.get('n', 1) > 1 else '')
    return '/'.join(one(k) for k in ('1', '3', '6', '14'))


def video_impair_args(args, impair):
    """The link options of the video proxy: the cell's, and S12 N4 `--video-loss-scale` (video packets may be lost
    less often than MAVLink messages; control keeps the model's loss)."""
    if args.video_loss_scale == 1.0:
        return list(impair)
    return list(impair) + ['--loss-scale', '{:g}'.format(args.video_loss_scale)]


def _fmt(v, pattern='{:.0f}'):
    return '-' if v is None else pattern.format(v)


def table_row(r):
    return [r['label'],
            '{}/{}'.format(_fmt(r.get('delay_p50_ms')), _fmt(r.get('delay_p95_ms'))),
            '{}/{}'.format(_fmt(r.get('frozen_s'), '{:.1f}'), _fmt(r.get('longest_freeze_s'), '{:.1f}')),
            str(r.get('damaged_shown', '-')),
            '{} ({})'.format(_fmt(r.get('reopens')), _fmt(r.get('video_needless_reopens')))
            + (' {}/{}'.format(r['video_attempts'], _fmt(r.get('video_needless_attempts')))
               if r.get('video_attempts') is not None else ''),
            _rec(r.get('video_recovery')),
            '{}/{}'.format(_fmt(r.get('command_age_p50_ms')), _fmt(r.get('command_age_p95_ms'))),
            _fmt(r.get('command_gap_max_s'), '{:.1f}'),
            _rec(r.get('control_recovery')), _rec(r.get('connected_recovery')), _fmt(r.get('false_lost')),
            '{}/{}'.format(_fmt(r.get('video_cpu_pct')), _fmt(r.get('control_cpu_pct'))),
            '{}/{}'.format(_fmt(r.get('video_down_kbps')), _fmt(r.get('control_down_bps')))]


def table(rows):
    cells = [HEADER] + [table_row(r) for r in rows]
    widths = [max(len(str(c[i])) for c in cells) for i in range(len(HEADER))]
    lines = [' | '.join(str(c).ljust(w) for c, w in zip(cells[0], widths)), '-+-'.join('-' * w for w in widths)]
    lines += [' | '.join(str(c).ljust(w) for c, w in zip(r, widths)) for r in cells[1:]]
    return '\n'.join(lines)


# -- running ---------------------------------------------------------------------------------------------------
def port_free(port, wait_s=5.0):
    """True when nothing listens on 127.0.0.1:port (a plain bind, no address reuse), waiting up to wait_s."""
    deadline = time.monotonic() + wait_s
    while True:
        probe = socket.socket()
        try:
            probe.bind(('127.0.0.1', int(port)))
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)
        finally:
            probe.close()


def run_cell(args, camera, link, mode, run_dir, repeat=0):
    name, _, extra = link.partition(':')
    backend, transport = mode.rsplit('-', 1)
    label = '{} · {}{} · {}{}'.format(camera, link, '' if args.video_loss_scale == 1.0 else
                                      ' x{:g} video loss'.format(args.video_loss_scale), mode,
                                      ' #{}'.format(repeat + 1) if args.repeat > 1 else '')
    trace_start = time.time() + START_AHEAD_S
    seed = args.seed
    impair = ['--profile', name, '--seed', str(seed), '--trace-start', '{:.3f}'.format(trace_start)]
    for option in [o for o in extra.split(':') if o]:
        impair += option.split('=', 1)
    proxy = None
    port = args.rtsp_port
    if name != 'none':
        if not port_free(args.proxy_port):
            # S12: an orphan proxy (a bench that crashed) took every cell on this port through its own link
            raise SystemExit('link_bench: port {} is taken by another process; stop it first'.format(args.proxy_port))
        proxy = _start(['tools.sim.rtsp_impair_proxy', '--upstream', 'rtsp://127.0.0.1:{}'.format(args.rtsp_port),
                        '--listen', str(args.proxy_port), '--report-s', '1'] + video_impair_args(args, impair),
                       run_dir / 'proxy.log')
        port = args.proxy_port
    paths = {k: run_dir / '{}.json'.format(k) for k in ('video', 'timeline', 'control')}
    for p in paths.values():
        if p.exists():
            p.unlink()
    control = None
    if not args.no_control:
        control = _start(['tools.sim.command_age', '--robot', 'fake', '--transport', transport, '--seconds',
                          str(args.seconds), '--warmup-s', str(START_AHEAD_S - 1.0), '--events', '--out',
                          str(paths['control'])] + (impair if name != 'none' else [])
                         + (['--newest-wins'] if args.relay_newest_wins else [])
                         + (['--rate-hz', str(args.control_rate_hz)] if args.control_rate_hz else []),
                         run_dir / 'control.log')
    time.sleep(1.0)
    command = ['tools.video_link_check', 'rtsp://127.0.0.1:{}/{}'.format(port, camera), '--backend', backend,
               '--transport', transport, '--seconds', str(args.seconds + START_AHEAD_S - 1.0), '--analyze-s', '0',
               '--json', str(paths['video']), '--timeline', str(paths['timeline']), '--label', label,
               '--show-addresses', '--settings', 'defaults']
    for pair in args.set:
        command += ['--set', pair]
    print('… ' + label, flush=True)
    t0 = time.time()
    video = _start(command, run_dir / 'video.log')
    try:
        video[0].wait(timeout=args.seconds + 180)
    except subprocess.TimeoutExpired:
        _stop(video)
    t1 = time.time()
    video_cpu = cpu_seconds(video[0])
    video[1].close()
    control_cpu = None
    if control is not None:
        try:
            control[0].wait(timeout=60)
        except subprocess.TimeoutExpired:
            _stop(control)
        control_cpu = cpu_seconds(control[0])
        control[1].close()
    counters = {}
    if proxy is not None:
        _stop(proxy)
        counters = proxy_counters(run_dir / 'proxy.log')
        if not counters.get('sessions'):
            print('!! the proxy saw no session: this cell did not go through its link', flush=True)
    load = (lambda p: json.loads(p.read_text(encoding='utf-8')) if p.exists() else None)
    video_json, timeline, control_json = load(paths['video']), load(paths['timeline']), load(paths['control'])
    span = (t0 + 2.0, t1)
    down = outage_windows(name, seed, trace_start, *span, direction='down')
    up = outage_windows(name, seed, trace_start, *span, direction='up')
    cell = {'label': label, 'camera': camera, 'link': link, 'mode': mode, 'backend': backend, 'transport': transport,
            'seed': seed, 'video_loss_scale': args.video_loss_scale, 'seconds': round(t1 - t0, 1), 'settings': args.set,
            'outages': [(round(a - t0, 2), round(b - a, 2)) for a, b in down]}
    row = summarise(cell, video_json, timeline, control_json, counters, down, up, name in TRACE_LINKS)
    if proxy is not None and not counters.get('sessions'):
        row['video_error'] = row.get('video_error') or 'the proxy saw no session'
    row['video_cpu_pct'] = None if video_cpu is None else round(100.0 * video_cpu / max(1.0, t1 - t0), 1)
    row['control_cpu_pct'] = (None if control_cpu is None or not control_json
                              else round(100.0 * control_cpu / max(1.0, args.seconds + START_AHEAD_S + 3.0), 1))
    return row


def parse_args(argv=None):
    p = argparse.ArgumentParser(description='S12 video + control bench over one link model.')
    p.add_argument('--cameras', default=','.join(DEFAULT_CAMERAS))
    p.add_argument('--links', default=','.join(DEFAULT_LINKS))
    p.add_argument('--modes', default=','.join(DEFAULT_MODES),
                   help='backend-transport: pyav-tcp, pyav-udp, ffmpeg-tcp, ffmpeg-udp, gstreamer-tcp, gstreamer-udp')
    p.add_argument('--seconds', type=float, default=120.0,
                   help='per cell (the stress and heavy traces are 120 s, starlink-recovery 520 s)')
    p.add_argument('--seed', type=int, default=1)
    p.add_argument('--video-loss-scale', type=float, default=1.0,
                   help='S12 N4: the video proxy\'s trace loss times this (e.g. 0.33); control keeps the model\'s')
    p.add_argument('--repeat', type=int, default=1, help='run every cell this many times (noise)')
    p.add_argument('--out', default=str(ROOT / '.bench' / 'link_bench.json'))
    p.add_argument('--rtsp-port', type=int, default=8554)
    p.add_argument('--proxy-port', type=int, default=8654)
    p.add_argument('--no-control', action='store_true', help='video only')
    p.add_argument('--run-dir', default=str(ROOT / '.bench' / 'link_run'),
                   help='logs and cell files (a second bench at the same time needs its own, and other ports)')
    p.add_argument('--control-rate-hz', type=float, default=None,
                   help='S12 T2: MANUAL_CONTROL per second of the control client (default: command_age\'s 25)')
    p.add_argument('--relay-newest-wins', action='store_true',
                   help='S12 R2: the control relay takes a new TCP connection in place of the old one')
    p.add_argument('--scene', choices=('pan', 'drive'), default='pan',
                   help='S12 U1: the bench scene (drive: a fast turn, a plain wall and a light change in turn)')
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                   help='an app setting for every cell (video_link_check --set)')
    args = p.parse_args(argv)
    for name in ('cameras', 'links', 'modes'):
        setattr(args, name, [v.strip() for v in getattr(args, name).split(',') if v.strip()])
    return args


def main(argv=None):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')     # a console code page must not stop a bench
    args = parse_args(argv)
    if args.scene == 'drive':
        os.environ['FRAMEGUARD_BENCH_SCENE'] = 'drive'   # the camera and the checker draw the same scene (S12 U1)
    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    offset = args.rtsp_port - 8554                   # a second bench: its camera's other ports move with it
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for camera in args.cameras:
        cam = _start(['tools.sim.bench_camera', '--profiles', camera, '--rtsp-port', str(args.rtsp_port),
                      '--srt-port', str(8890 + offset), '--rtp-port', str(8000 + 10 * offset)],
                     run_dir / 'camera-{}.log'.format(camera))
        time.sleep(4.0)
        try:
            for link in args.links:
                for mode in args.modes:
                    for repeat in range(args.repeat):
                        rows.append(run_cell(args, camera, link, mode, run_dir, repeat))
                        print(table(rows[-1:]).splitlines()[-1], flush=True)
                        out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
        finally:
            _stop(cam)
    print()
    print(table(rows))
    return 0


if __name__ == '__main__':
    sys.exit(main())
