"""RTSP check: open a stream exactly as the app does and report what arrives.

    python -m tools.rtsp_check rtsp://user:pass@camera:554/stream --transport tcp --seconds 10
    set FRAMEGUARD_RTSP_URL=rtsp://...  &&  python -m tools.rtsp_check --backend gstreamer --show

The URL comes from the command line or the FRAMEGUARD_RTSP_URL environment variable, never
from this file. The stream is opened by the app's own CaptureWorker open code (same FFmpeg
options or GStreamer pipeline, same timeouts, same single retry, transport strictly as given),
frames go through the app's corrupted-frame filter, and a failed open prints the app's own
hint (401 / 461 / firewall ...). Credentials and tokens are masked in all output.

Settings (timeouts, GStreamer latency/decoder, processing size, corrupted-frame filter) are
the app's saved ones, read-only. Exit codes: 0 frames received, 1 opened but no frame,
2 open failed, 3 bad arguments, 4 the stream failed while reading.
"""

import argparse
import json
import os
import sys
import time

import mkl_compat  # noqa: F401  (must precede numpy import)
import cv2
import numpy as np

ENV_URL = 'FRAMEGUARD_RTSP_URL'


def build_parser():
    parser = argparse.ArgumentParser(description='Open an RTSP stream like the app and report what arrives.')
    parser.add_argument('url', nargs='?', help='rtsp:// URL (default: ${})'.format(ENV_URL))
    parser.add_argument('--transport', choices=('tcp', 'udp'), default='tcp',
                        help='RTSP transport, used strictly (no fallback); default tcp')
    parser.add_argument('--backend', choices=('ffmpeg', 'gstreamer'), default='ffmpeg',
                        help='capture backend, as in the app; default ffmpeg')
    parser.add_argument('--seconds', type=_positive, default=10.0, help='how long to read frames (default 10)')
    parser.add_argument('--open-timeout', type=_positive, default=None,
                        help='open timeout in s (default: the saved app setting rtsp_open_timeout_s)')
    parser.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                        help='change one app setting for this check (repeatable)')
    parser.add_argument('--json', default=None, help='write the numbers to this JSON file')
    parser.add_argument('--show', action='store_true', help='show the frames in a window (Esc stops)')
    return parser


def _positive(text):
    value = float(text)
    if value <= 0:
        raise argparse.ArgumentTypeError('must be greater than zero')
    return value


def saved_settings():
    """The app's saved settings (read-only: nothing is written), migrated and sanitized."""
    import app
    from params import (RTSP_TIMEOUT_MIGRATION, migrate_rtsp_timeout, migrate_min_area_settings,
                        migrate_morphology_settings, migrate_warmup_settings)
    store = app.open_settings_store()
    stored = {key: store.value(key) for key in app.DEFAULT_SETTINGS if store.contains(key)}
    if not store.contains(RTSP_TIMEOUT_MIGRATION):
        migrate_rtsp_timeout(stored)
    stored = migrate_min_area_settings(migrate_morphology_settings(migrate_warmup_settings(stored)))
    if store.value(app.LAST_SOURCE_KEY) == 'rtsp':
        from robot.robot_profiles import ProfileStore
        options = ProfileStore().stream_options(str(store.value(app.LAST_PROFILE_KEY, '') or ''))
        stored.update({k: v for k, v in options.items() if k in app.VIDEO_OPTIONS})
    return app.sanitize_settings(dict(app.DEFAULT_SETTINGS, **stored))


def _percentile(values, q):
    return float(np.percentile(values, q)) if values else float('nan')


def check(url, transport='tcp', backend='ffmpeg', seconds=10.0, open_timeout=None, show=False,
          out=print, worker_factory=None, clock=time.perf_counter, settings=None):
    """Run the check; returns (exit code, report dict). ``out`` gets masked lines only."""
    import app
    from rtsp_secrets import mask_rtsp_text, mask_rtsp_url

    def say(text):
        out(mask_rtsp_text(str(text)))

    settings = dict(settings if settings is not None else app.DEFAULT_SETTINGS, capture_backend=backend)
    if open_timeout is not None:
        settings['rtsp_open_timeout_s'] = float(open_timeout)
    factory = worker_factory or app.CaptureWorker
    worker = factory('rtsp', url, None, settings, rtsp_transport=transport)
    worker.statusChanged.connect(lambda message: say('status: {}'.format(message)))
    say('URL: {} · transport {} · backend {}'.format(mask_rtsp_url(url), transport.upper(), backend))
    report = {'opened': False, 'frames': 0, 'corrupted': 0, 'ended_early': False}
    started = clock()
    try:
        capture = worker._open_rtsp_capture(report=True)
    except RuntimeError as error:          # the app's message: already masked, with the hint
        say('OPEN FAILED: {}'.format(error))
        report['error'] = str(error)
        return 2, report
    report['opened'] = True
    report['open_s'] = clock() - started
    say('opened in {:.2f} s'.format(report['open_s']))
    read_ms, lag_ms = [], []
    first_pts = first_wall = None
    shape = None
    deadline = clock() + max(0.0, float(seconds))
    try:
        while clock() < deadline:
            before = clock()
            # grab + retrieve like the app's reader (the GStreamer capture has no read())
            try:
                ok = capture.grab()
                frame = capture.retrieve()[1] if ok else None
            except (cv2.error, OSError, RuntimeError) as error:
                say('STREAM ERROR after {} frames: {}'.format(report['frames'], error))
                report['error'] = str(error)
                return 4, report
            now = clock()
            if not ok or frame is None:
                say('read failed after {} frames'.format(report['frames']))
                report['ended_early'] = True
                break
            read_ms.append((now - before) * 1000.0)
            if report['frames'] == 0:
                report['first_frame_s'] = now - started
                shape = frame.shape
                report['stream_fps'] = float(capture.get(cv2.CAP_PROP_FPS) or 0.0) if hasattr(capture, 'get') else 0.0
            report['frames'] += 1
            processing = worker._prepare_processing_frame(frame, settings['processing_max_dimension'])
            if worker._corruption_reason(processing, settings) is not None:
                report['corrupted'] += 1
            pts = capture.get(cv2.CAP_PROP_POS_MSEC) if hasattr(capture, 'get') else 0.0
            if pts and pts > 0:
                if first_pts is None:
                    first_pts, first_wall = pts, now
                else:
                    # how far arrival fell behind the stream clock since the first frame
                    lag_ms.append((now - first_wall) * 1000.0 - (pts - first_pts))
            if show:
                cv2.imshow('rtsp_check', frame)
                if cv2.waitKey(1) == 27:
                    break
    finally:
        capture.release()
        if show:
            cv2.destroyAllWindows()
    elapsed = max(1e-9, clock() - (started + report['open_s']))
    report['measured_fps'] = report['frames'] / elapsed
    report['watched_s'] = elapsed
    if shape is not None:
        report['resolution'] = '{}x{}'.format(shape[1], shape[0])
        say('resolution {} · stream FPS {:.1f} · measured FPS {:.1f}'.format(
            report['resolution'], report['stream_fps'], report['measured_fps']))
        say('frames {} · corrupted {} · first frame after {:.2f} s'.format(
            report['frames'], report['corrupted'], report['first_frame_s']))
        say('read() wait p50 {:.1f} ms · p95 {:.1f} ms'.format(_percentile(read_ms, 50), _percentile(read_ms, 95)))
        if lag_ms:
            report['lag_growth_ms'] = lag_ms[-1]
            say('capture latency estimate: arrival vs stream clock drift {:+.0f} ms over the run '
                '(max {:+.0f} ms); a growing value means frames queue up'.format(lag_ms[-1], max(lag_ms)))
        else:
            say('capture latency estimate: n/a (the backend gives no stream timestamps)')
        return 0, report
    say('opened, but no frame arrived. ' + app.rtsp_connection_error(transport, 'no frame', url))
    return 1, report


def main(argv=None):
    args = build_parser().parse_args(argv)
    from robot.secret_arg import from_env
    try:                                  # S10 U8: 'env:NAME' from the window (a password never on the command line)
        url = from_env(args.url) or os.environ.get(ENV_URL, '')
    except ValueError as error:
        print(error, file=sys.stderr)
        return 3
    if not url:
        print('No URL: pass it as an argument or set {}.'.format(ENV_URL), file=sys.stderr)
        return 3
    import app
    if not app.is_valid_rtsp_url(url):
        from rtsp_secrets import mask_rtsp_url
        print('Not an rtsp:// URL: {}'.format(mask_rtsp_url(url)), file=sys.stderr)
        return 3
    from PySide6.QtCore import QCoreApplication
    _qt = QCoreApplication.instance() or QCoreApplication([])   # noqa: F841  (the worker is a QObject)
    settings = saved_settings()
    if args.set:
        from tools.video_link_check import apply_overrides
        settings = apply_overrides(settings, args.set, args.backend, args.transport)
    code, report = check(url, args.transport, args.backend, args.seconds, args.open_timeout, args.show,
                         settings=settings)
    if args.json:                          # S14 C3: the numbers for the table of the window (no address in them)
        with open(args.json, 'w', encoding='utf-8') as handle:
            json.dump(report, handle, ensure_ascii=False, indent=1)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
