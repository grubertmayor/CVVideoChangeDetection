"""The S7 video bench in one command: cameras x link profiles x backends -> a table (S7 N0).

    pixi run video_bench                                     # the default matrix, 45 s a cell
    pixi run video_bench --cameras weak,typical480 --links none,field-starlink --modes ffmpeg-udp,ffmpeg-tcp
    pixi run video_bench --seconds 60 --out bench_before.json

For each camera profile it starts tools/sim/bench_camera (MediaMTX + FFmpeg, burnt-in clock); for each link
profile tools/sim/rtsp_impair_proxy in front of it ('none' = the camera directly); for each mode
('ffmpeg-udp', 'ffmpeg-tcp', 'gstreamer-udp', 'gstreamer-tcp', 'pyav-udp', ...) one
`video_link_check --json` run in its own process (a clean app state per cell). Mode 'srt' (S7 V7): the camera's
SRT output crosses tools/sim/udp_impair_proxy with the link profile (the board relay's SRT across the bad link),
tools/relay/srt_gateway turns it into RTSP on 127.0.0.1, and the app reads that with PyAV over TCP. A link name may carry
proxy options after a colon: 'field-starlink:--mtu-bytes=1280:--mtu-mode=drop'.

Prints one table row per cell: delay p50 / p95 / max (burnt-in clock), frozen time and the longest freeze,
smeared frames shown, frames shown, reopens; the JSON keeps every number.
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CAMERAS = ('weak', 'typical480')
DEFAULT_LINKS = ('none', 'field-starlink', 'lte-bad', 'relay-tcp-like')
DEFAULT_MODES = ('ffmpeg-udp', 'ffmpeg-tcp', 'gstreamer-udp', 'gstreamer-tcp')
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _start(args, log_path):
    log = open(log_path, 'w', encoding='utf-8')
    return subprocess.Popen([sys.executable, '-m'] + args, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                            creationflags=CREATE_NO_WINDOW), log


SRT_PORT = 8890                       # bench_camera's default SRT listener
SRT_PROXY_PORT = 8790
GATEWAY_PORT = 8564
SRT_SETTLE_S = 8.0                    # MediaMTX pulls SRT with retries: the stream is online after a few seconds


def _start_srt_path(camera, link, extra, args, run_dir):
    """S7 V7: [udp_impair_proxy] + srt_gateway for one cell; returns (helpers, the local RTSP URL)."""
    helpers = []
    srt_port = SRT_PORT
    if link != 'none':
        proxy_args = ['tools.sim.udp_impair_proxy', '--upstream', '127.0.0.1:{}'.format(SRT_PORT), '--listen',
                      str(SRT_PROXY_PORT), '--local', '--profile', link, '--seed', str(args.seed)]
        for option in [o for o in extra.split(':') if o]:
            proxy_args += option.split('=', 1)
        helpers.append(_start(proxy_args, run_dir / 'udp-proxy-{}.log'.format(link)))
        srt_port = SRT_PROXY_PORT
    source = 'srt://127.0.0.1:{}?streamid=read:{}'.format(srt_port, camera)
    helpers.append(_start(['tools.relay.srt_gateway', source, '--rtsp-port', str(GATEWAY_PORT), '--latency-ms',
                           str(args.srt_latency_ms)], run_dir / 'srt-gateway.log'))
    time.sleep(SRT_SETTLE_S)
    return helpers, 'rtsp://127.0.0.1:{}/robot'.format(GATEWAY_PORT)


def _stop(proc_log):
    """Stop a helper with its children: on Windows terminate() skips the helper's own cleanup, so its
    MediaMTX / FFmpeg would stay and hold the port for the next camera."""
    proc, log = proc_log
    if sys.platform == 'win32':
        done = subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)], capture_output=True,
                              creationflags=CREATE_NO_WINDOW)
        if done.returncode != 0 and proc.poll() is None:
            print('taskkill failed for pid {}: {}'.format(proc.pid, done.stderr.decode(errors='replace').strip()),
                  file=sys.stderr)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    log.close()


def row(result):
    f = result.get('frames') or {}

    def num(key, pattern='{:.0f}'):
        value = f.get(key)
        return '-' if value is None else pattern.format(value)
    return [result.get('label', ''), num('delay_p50_ms'), num('delay_p95_ms'), num('delay_max_ms'),
            '{:.1f}'.format(f.get('frozen_s', 0.0)), '{:.1f}'.format(f.get('longest_freeze_s', 0.0)),
            str(f.get('smeared', 0)), str(f.get('frames', 0)), str(result.get('reopens', '-'))]


HEADER = ['cell', 'p50 ms', 'p95 ms', 'max ms', 'frozen s', 'longest s', 'smeared', 'shown', 'reopens']


def table(rows):
    widths = [max(len(str(r[i])) for r in [HEADER] + rows) for i in range(len(HEADER))]
    lines = [' | '.join(str(c).ljust(w) for c, w in zip(HEADER, widths))]
    lines.append('-+-'.join('-' * w for w in widths))
    lines += [' | '.join(str(c).ljust(w) for c, w in zip(r, widths)) for r in rows]
    return '\n'.join(lines)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='S7 video bench matrix.')
    parser.add_argument('--cameras', default=','.join(DEFAULT_CAMERAS))
    parser.add_argument('--links', default=','.join(DEFAULT_LINKS))
    parser.add_argument('--modes', default=','.join(DEFAULT_MODES))
    parser.add_argument('--seconds', type=float, default=45.0)
    parser.add_argument('--seed', type=int, default=1)
    parser.add_argument('--out', default=str(ROOT / '.bench' / 'video_bench.json'))
    parser.add_argument('--rtsp-port', type=int, default=8554)
    parser.add_argument('--proxy-port', type=int, default=8654)
    parser.add_argument('--srt-latency-ms', type=int, default=400, help="mode 'srt': the gateway's SRT latency")
    parser.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                        help='an app setting for every cell, passed to video_link_check --set')
    args = parser.parse_args(argv)
    for name in ('cameras', 'links', 'modes'):
        setattr(args, name, [v.strip() for v in getattr(args, name).split(',') if v.strip()])
    return args


def main(argv=None):
    args = parse_args(argv)
    run_dir = ROOT / '.bench' / 'run'
    run_dir.mkdir(parents=True, exist_ok=True)
    results, rows = [], []
    for camera in args.cameras:
        cam = _start(['tools.sim.bench_camera', '--profiles', camera, '--rtsp-port', str(args.rtsp_port)],
                     run_dir / 'camera-{}.log'.format(camera))
        time.sleep(4.0)
        try:
            for link in args.links:
                name, _, extra = link.partition(':')
                proxy = None
                port = args.rtsp_port
                if name != 'none':
                    proxy_args = ['tools.sim.rtsp_impair_proxy', '--upstream', 'rtsp://127.0.0.1:{}'.format(
                        args.rtsp_port), '--listen', str(args.proxy_port), '--profile', name, '--seed', str(args.seed)]
                    for option in [o for o in extra.split(':') if o]:
                        proxy_args += option.split('=', 1)
                    proxy = _start(proxy_args, run_dir / 'proxy-{}.log'.format(name))
                    port = args.proxy_port
                    time.sleep(1.0)
                try:
                    for mode in args.modes:
                        helpers = []
                        url = 'rtsp://127.0.0.1:{}/{}'.format(port, camera)
                        if mode == 'srt':
                            helpers, url = _start_srt_path(camera, name, extra, args, run_dir)
                            backend, transport = 'pyav', 'tcp'
                        else:
                            backend, transport = mode.rsplit('-', 1)
                        label = '{} · {} · {}'.format(camera, link, mode)
                        out = run_dir / 'cell.json'
                        if out.exists():
                            out.unlink()
                        command = [sys.executable, '-m', 'tools.video_link_check',
                                   url, '--backend', backend,
                                   '--transport', transport, '--seconds', str(args.seconds), '--analyze-s', '0',
                                   '--json', str(out), '--label', label, '--show-addresses',
                                   '--settings', 'defaults']
                        for pair in args.set:
                            command += ['--set', pair]
                        print('… ' + label, flush=True)
                        try:
                            completed = subprocess.run(command, cwd=str(ROOT), capture_output=True,
                                                       encoding='utf-8', errors='replace',
                                                       timeout=args.seconds + 120, creationflags=CREATE_NO_WINDOW,
                                                       env=dict(__import__('os').environ, PYTHONIOENCODING='utf-8'))
                        except subprocess.TimeoutExpired:
                            completed = None             # a hung cell is a result, the matrix goes on
                        finally:
                            for helper in reversed(helpers):
                                _stop(helper)
                        if completed is None:
                            result = {'label': label, 'error': 'timeout after {:.0f} s'.format(args.seconds + 120)}
                        elif out.exists():
                            result = json.loads(out.read_text(encoding='utf-8'))
                        else:
                            result = {'label': label, 'error': (completed.stderr or completed.stdout)[-400:]}
                        result['camera'], result['link'], result['mode'] = camera, link, mode
                        results.append(result)
                        rows.append(row(result))
                        print(table(rows[-1:]).splitlines()[-1], flush=True)
                        Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=1),
                                                  encoding='utf-8')
                finally:
                    if proxy is not None:
                        _stop(proxy)
        finally:
            _stop(cam)
    print()
    print(table(rows))
    return 0


if __name__ == '__main__':
    sys.exit(main())
