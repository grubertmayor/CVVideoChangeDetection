"""SRT -> RTSP on this PC (S7 V7): a local MediaMTX pulls the robot's SRT stream and serves it as RTSP on 127.0.0.1.

    pixi run srt_gateway "srt://ROBOT:8890?streamid=read:cam"            # then open rtsp://127.0.0.1:8564/robot
    pixi run srt_gateway "srt://ROBOT:8890?streamid=read:cam" --latency-ms 600 --rtsp-port 8564 --name robot

Why: our FFmpeg (PyAV, OpenCV) and GStreamer builds have no libsrt; MediaMTX speaks SRT itself. The gateway
listens on 127.0.0.1 only (nothing is opened to the network), reads SRT with the given latency (SRT waits that
long for a resent packet; at least 3-4 link RTTs), and the app reads rtsp://127.0.0.1:PORT/NAME over TCP (a
localhost hop: no loss, < 1 ms). MediaMTX: .bench/mediamtx/mediamtx.exe, or --mediamtx PATH
(github.com/bluenviron/mediamtx/releases).
"""
import argparse
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from robot.secret_arg import from_env

ROOT = Path(__file__).resolve().parents[2]
MEDIAMTX = ROOT / '.bench' / 'mediamtx' / 'mediamtx.exe'
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def local_url(rtsp_port, name):
    return 'rtsp://127.0.0.1:{}/{}'.format(int(rtsp_port), name)


def gateway_config(srt_source, latency_ms=400, rtsp_port=8564, name='robot'):
    """MediaMTX config: only RTSP on 127.0.0.1, one path pulling the SRT source. MediaMTX reads the source URL's
    'latency' in milliseconds (measured: latency=400 -> ~0.6 s glass to glass, latency=400000 -> 7 s)."""
    _head, sep, query = srt_source.partition('?')
    has_latency = any(pair.split('=', 1)[0].lower() == 'latency' for pair in query.split('&')) if sep else False
    # the URL as typed (streamid / passphrase untouched); MediaMTX takes latency in milliseconds, so an FFmpeg-style
    # value (microseconds, 10000 and above: docs/weak_link_setup.md writes latency=400000) becomes milliseconds
    source = re.sub(r'([?&]latency=)(\d{5,})(?=&|$)', lambda m: m.group(1) + str(int(m.group(2)) // 1000), srt_source,
                    count=1, flags=re.IGNORECASE)
    source = source if has_latency else '{}{}latency={}'.format(srt_source, '&' if sep else '?', int(latency_ms))
    return '\n'.join((
        'logLevel: info',
        'logDestinations: [stdout]',
        'api: false', 'metrics: false', 'pprof: false', 'playback: false',
        'rtmp: false', 'hls: false', 'webrtc: false', 'moq: false', 'srt: false',
        'rtsp: true',
        'rtspTransports: [tcp]',
        'rtspAddress: 127.0.0.1:{}'.format(int(rtsp_port)),
        'writeQueueSize: 512',
        'paths:',
        '  {}:'.format(name),
        '    source: {}'.format(source),
        '    sourceOnDemand: no',
        '',
    ))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog='pixi run srt_gateway', description=__doc__.split('\n\n')[0])
    parser.add_argument('source', help='srt://HOST:PORT?streamid=... of the robot (its board relay), or env:NAME: '
                                       'the URL in that environment variable (a passphrase off the command line)')
    parser.add_argument('--latency-ms', type=int, default=400, help='SRT latency, ms (default 400: 3-4 RTT)')
    parser.add_argument('--rtsp-port', type=int, default=8564, help='local RTSP port (default 8564)')
    parser.add_argument('--name', default='robot', help='local path: rtsp://127.0.0.1:PORT/NAME')
    parser.add_argument('--mediamtx', default=str(MEDIAMTX))
    parser.add_argument('--seconds', type=float, default=0.0, help='stop after this long (0 = until Ctrl+C)')
    args = parser.parse_args(argv)
    try:
        args.source = from_env(args.source)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv=None):
    args = parse_args(argv)
    if not args.source.lower().startswith('srt://'):
        raise SystemExit('srt_gateway: потрібна адреса srt://…')
    if not Path(args.mediamtx).is_file():
        raise SystemExit('srt_gateway: немає MediaMTX ({}); завантажте mediamtx_*_windows_amd64.zip з '
                         'github.com/bluenviron/mediamtx/releases'.format(args.mediamtx))
    folder = tempfile.TemporaryDirectory(prefix='srt_gateway_')   # the config holds the passphrase: removed after
    workdir = Path(folder.name)
    config = workdir / 'mediamtx.yml'
    config.write_text(gateway_config(args.source, args.latency_ms, args.rtsp_port, args.name), encoding='utf-8')
    process = subprocess.Popen([args.mediamtx, str(config)], cwd=str(workdir), creationflags=CREATE_NO_WINDOW)
    print('srt_gateway: відкривайте {} (TCP)'.format(local_url(args.rtsp_port, args.name)), flush=True)
    try:
        deadline = time.monotonic() + args.seconds if args.seconds > 0 else None
        while process.poll() is None and (deadline is None or time.monotonic() < deadline):
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stopped_here = process.poll() is None
        if stopped_here:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
        try:
            folder.cleanup()
        except OSError as exc:
            print('srt_gateway: could not remove {}: {}'.format(workdir, exc), file=sys.stderr)
    return 0 if stopped_here else (process.returncode or 0)


if __name__ == '__main__':
    sys.exit(main())
