"""Що відео камери робить на поганому зв'язку: виміри за 60 с (S7 N0).

    pixi run video_link_check rtsp://user:pass@camera/stream --backend ffmpeg --transport udp
    pixi run video_link_check rtsp://127.0.0.1:8654/weak --backend pyav --transport udp --seconds 60 --json out.json
    pixi run video_link_check robot1/передня --onvif --mtu        # a camera of a robot profile, by name (S7 V1)

Prints every 10 s and at the end:
- received / shown fps, bitrate, codec / profile / resolution, B-frames;
- measured GOP (s and frames), the average key frame size (KB and ~packets);
- RTP losses / late packets and decode errors (PyAV only: FFmpeg's own messages, counted, not printed);
- freezes (picture held > 0.5 s); smeared frames only for our own bench camera (compared with the frame it drew);
- lost packets in per cent and the bitrate over the whole check (S15 V4: on TCP and SRT a loss is repaired, no figure);
- delay: with the bench camera's burnt-in clock the real delay of every shown frame (p50 / p95 / max);
  with a real camera an estimate: arrival vs the stream's pts, relative to the best frame of the last minute
  (it does not include the fixed path delay: for glass-to-glass film a phone stopwatch next to the screen).

Backends:
- pyav / ffmpeg / gstreamer: the app's own CaptureWorker (its saved settings, open code, reader, reconnect guards;
  no detector) with frames taken as the display takes them: what the operator sees, reopens included. The stream
  numbers of pyav come from that same session; with ffmpeg / gstreamer --analyze-s N first reads N s with PyAV for
  them (default 10; 0 = off), and a failure of that is no fault of the camera;
- pyav-raw: a direct PyAV read (packets and frames).

Ctrl+C (the window's «Зупинити») ends the measurement and still gives the summary and the JSON ("stopped": true). The
JSON is also written every second while it runs ("finished" only at the end), so a killed run leaves its numbers.

S7 V1, what to change outside (video_advice: GOP, key frame size, bitrate against what the link carried,
B-frames, H.265, resolution; each with its section of docs/weak_link_setup.md); --onvif reads the camera's
encoder profiles (read only) and suggests the main / sub profile; --mtu measures the path MTU to the camera;
the tunnel to the camera (Tailscale / WireGuard / none) is shown when it can be read.

Addresses are masked (robot.privacy: the camera is shown by --name); --show-addresses shows them on this
console only, the JSON stays masked. Exit codes: 0 frames received, 1 no frame, 2 open failed, 3 bad arguments.
"""
import argparse
import json
import logging
import sys
import threading
import time
from collections import OrderedDict

import mkl_compat  # noqa: F401  (before numpy)

from robot.secret_arg import from_env
from params import PARAM_SPECS, default_settings, rtsp_open_seconds
from tools.rtsp_check import WRITE_EVERY_S, ctrl_c_stops, saved_settings, write_json
from tools import video_clock
from video_stats import FrameStats, PacketStats, install_ffmpeg_log_counters, loss_ratio, loss_text

REPORT_EVERY_S = 10.0
ANALYSIS_RETRY_S = 2.0
NO_LOSS_FIGURE = {'tcp': 'TCP', 'srt': 'SRT'}        # the transport repairs a loss itself: it shows as delay


def build_parser():
    parser = argparse.ArgumentParser(description="Виміри відеопотоку на поганому зв'язку (S7).")
    parser.add_argument('url', help='rtsp:// URL камери, або робот/камера чи назва робота з профілю (його '
                                     'основна камера), або env:НАЗВА — URL у цій змінній оточення '
                                     '(пароль не в командному рядку)')
    parser.add_argument('--onvif', action='store_true', help='прочитати профілі кодування камери через ONVIF '
                                                             '(лише читання)')
    parser.add_argument('--mtu', action='store_true', help='виміряти MTU шляху до камери (ping з DF)')
    parser.add_argument('--backend', choices=('pyav', 'ffmpeg', 'gstreamer', 'pyav-raw'), default='pyav',
                        help='бекенд застосунку (pyav — типовий, ffmpeg = OpenCV, gstreamer); pyav-raw — пряме '
                             'читання PyAV без застосунку (кожен декодований кадр, і битий теж)')
    parser.add_argument('--transport', choices=('udp', 'tcp'), default='udp')
    parser.add_argument('--seconds', type=float, default=60.0, help='скільки секунд дивитися потік')
    parser.add_argument('--analyze-s', type=float, default=10.0,
                        help='для ffmpeg / gstreamer: спершу стільки секунд аналізу потоку через PyAV (0 = ні)')
    parser.add_argument('--name', default='камера', help='як показувати камеру замість адреси')
    parser.add_argument('--show-addresses', action='store_true', help='показати адресу в цій консолі')
    parser.add_argument('--json', default=None, help='записати підсумок у JSON-файл')
    parser.add_argument('--timeline', default=None,
                        help='S12 стенд: записати в JSON час (годинник ПК), затримку й «битість» кожного показаного '
                             'кадру та час кожного перепідключення')
    parser.add_argument('--label', default='', help='позначка рядка підсумку (для таблиць стенду)')
    parser.add_argument('--settings', choices=('saved', 'defaults'), default='saved',
                        help='налаштування застосунку: збережені (за замовчуванням) або типові (стенд)')
    parser.add_argument('--weak-link', action='store_true',
                        help="«слабкий зв'язок»: камера профілю з роллю sub (під-потік), детектор у її розмірі")
    parser.add_argument('--set', action='append', default=[], metavar='КЛЮЧ=ЗНАЧЕННЯ',
                        help='змінити одне налаштування для цієї перевірки (можна кілька разів), '
                             'напр. --set rtsp_latency_guard_ms=1000')
    return parser


def apply_overrides(settings, pairs, backend=None, transport=None):
    """--set key=value on top of the settings; the value takes the type of the parameter's default. S12 P1: a value
    of the backend + transport pair in use (video_pairs) becomes that pair's own value."""
    import video_pairs
    out = dict(settings)
    for pair in pairs:
        key, sep, raw = pair.partition('=')
        if not sep or key not in PARAM_SPECS:
            raise SystemExit('--set: невідомий параметр або немає «=»: {}'.format(pair))
        default = PARAM_SPECS[key].default
        if isinstance(default, bool):
            out[key] = raw.strip().lower() in ('1', 'true', 'так', 'yes', 'on')
        elif isinstance(default, (int, float)):
            out[key] = type(default)(float(raw)) if isinstance(default, int) else float(raw)
        else:
            out[key] = raw
        if key in video_pairs.recommended(backend, transport):
            out = video_pairs.set_own(out, backend, transport, key, out[key])
    return out


class Masker:
    def __init__(self, url, name, show):
        from urllib.parse import urlsplit
        from robot import privacy
        from rtsp_secrets import mask_rtsp_text
        self.show = show
        self._privacy, self._rtsp = privacy, mask_rtsp_text
        parts = urlsplit(url)
        if parts.hostname:
            privacy.register(parts.hostname, parts.port or 554, name=name)

    def __call__(self, text):
        return self._privacy.mask(self._rtsp(str(text)), show=self.show)

    def values(self, value):
        """The texts of a result masked, for the JSON (never shown there); the numbers stay numbers."""
        if isinstance(value, dict):
            return {key: self.values(each) for key, each in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.values(each) for each in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self._privacy.mask(self._rtsp(str(value)))


def _fmt(value, pattern='{:.0f}', missing='н/д'):
    return missing if value is None else pattern.format(value)


def link_loss_text(link):
    """The loss of a result's 'link' in words: per cent, 'TCP' / 'SRT', or '—' when the backend does not say."""
    if link.get('loss') is not None:
        return loss_text(link['loss'])
    return NO_LOSS_FIGURE.get(link.get('kind'), '—')


def describe(result):
    """Ukrainian lines for a result dict (stream / packets / frames)."""
    s, p, f, logs = result.get('stream', {}), result.get('packets', {}), result.get('frames', {}), result.get('logs')
    lines = []
    if s:
        lines.append('потік: {} {} {}x{}{}'.format(s.get('codec', '?'), s.get('profile') or '', s.get('width', '?'),
                                                   s.get('height', '?'), ', B-кадри' if p.get('b_frames') else ''))
    if p:
        lines.append('надходить {} кадр/с · {} кбіт/с · GOP {} с ({} кадрів) · ключовий кадр {} КБ ≈ {} пакетів'.format(
            _fmt(p.get('fps_in'), '{:.1f}'), _fmt(p.get('bitrate_kbps')), _fmt(p.get('gop_s'), '{:.2f}'),
            _fmt(p.get('gop_frames')), _fmt(p.get('iframe_kb'), '{:.1f}'), _fmt(p.get('iframe_packets'))))
    link = result.get('link') or {}
    if link:
        lines.append('втрати {} · {} кбіт/с'.format(link_loss_text(link), _fmt(link.get('kbps'))))
    if logs is not None:
        lines.append('втрачено RTP-пакетів {} · запізнілих {} · таймаутів {}'.format(
            logs.get('rtp_missed', 0), logs.get('rtp_late', 0), logs.get('timeout', 0)))
    if f:
        errors = (logs or {}).get('decode_error')
        lines.append('помилок декодування {}'.format(errors if errors is not None else '— не вимірюється'))
        # S15 V3: smeared frames and the full delay only for our own bench camera, which draws its clock
        smeared = ' · розмазаних {}'.format(f.get('smeared', 0)) if f.get('coded') else ''
        lines.append('показано {} кадрів ({} кадр/с){} · завмирань {} (разом {:.1f} с, найдовше {:.1f} с)'
                     .format(f.get('frames', 0), _fmt(f.get('fps_shown'), '{:.1f}'), smeared,
                             f.get('freezes', 0), f.get('frozen_s', 0.0), f.get('longest_freeze_s', 0.0)))
        if f.get('coded'):
            lines.append('затримка (годинник стенду) p50 {} · p95 {} · макс {} мс'.format(
                _fmt(f.get('delay_p50_ms')), _fmt(f.get('delay_p95_ms')), _fmt(f.get('delay_max_ms'))))
        elif p.get('delay_estimate_ms') is not None:
            lines.append('затримка (оцінка за pts) {} мс'.format(_fmt(p['delay_estimate_ms'])))
    if result.get('reopens') is not None:
        lines.append('перепідключень {} · перевищень затримки (behind) {}'.format(result['reopens'],
                                                                                 result.get('behind', 0)))
    if result.get('attempts'):
        lines.append('спроб підключення {} · зайвих (стара сесія повернулась) {} · проб зв’язку {}'.format(
            result['attempts'], result.get('needless_attempts', 0), result.get('probes', 0)))
    return lines


TIMELINE = None          # S12 N3 (--timeline): [wall time, delay ms or None, smeared] of every shown frame


def _frame_sample(frames, image, now_s):
    code = video_clock.read_code(image)
    wall = time.time()
    delay = video_clock.delay_ms(code[0], wall * 1000.0) if code else None
    smeared = video_clock.is_smeared(image, code) if code or frames.coded else False
    frames.add(now_s, delay, smeared)
    if TIMELINE is not None:
        TIMELINE['frames'].append((round(wall, 4), None if delay is None else round(delay, 1), int(bool(smeared))))


# -- PyAV ---------------------------------------------------------------------------------------------------
def pyav_options(transport, timeout_s=PARAM_SPECS['rtsp_open_timeout_s'].default):
    return {'rtsp_transport': transport, 'buffer_size': str(4 * 1024 * 1024), 'fflags': 'nobuffer',
            'flags': 'low_delay', 'max_delay': '500000', 'reorder_queue_size': '64',
            'timeout': str(int(timeout_s * 1_000_000)), 'probesize': '1000000', 'analyzeduration': '1000000'}


def resolve_camera(word, store=None, weak_link=False):
    """(url, name): an rtsp:// URL as given (named by --name), or 'robot/camera' / 'robot' (its main camera) from
    the robot profiles. Raises ValueError (Ukrainian) for a name it cannot find."""
    if '://' in word:
        if weak_link:
            raise ValueError("--weak-link бере SD-потік основної камери з профілю робота; для URL під-потоку "
                             'дайте його самого без --weak-link')
        return word, None
    from robot.robot_profiles import ProfileStore
    robot, _, camera = word.partition('/')
    try:
        profile = (store or ProfileStore()).get(robot)
    except (KeyError, ValueError):
        raise ValueError('немає профілю робота «{}» (pixi run robot_profile list)'.format(robot)) from None
    cameras = list(profile.cameras)
    if camera and weak_link:
        raise ValueError('--weak-link з іменем камери: дайте лише робота («{}»), під-потік — SD основної камери'
                         .format(robot))
    if camera:
        cameras = [c for c in cameras if c.name == camera]
    else:
        cameras = sorted(cameras, key=lambda c: c.role != 'main')
    if not cameras:
        raise ValueError('у профілі «{}» немає камери{}'.format(robot, ' «{}»'.format(camera) if camera else ''))
    chosen = cameras[0]
    from robot.camera_secrets import CameraSecrets
    secrets = CameraSecrets()                # S10 U3: the profile keeps the URL, the password is in DPAPI
    if weak_link:                            # S7 V6 / S10 U3: the main camera's SD stream, strictly
        if not chosen.sd_url:
            raise ValueError("у профілі «{}» в основної камери немає SD-потоку для «слабкого зв'язку»".format(robot))
        return secrets.full_url(chosen.sd_url), '{}/{} SD'.format(profile.name, chosen.name)
    return secrets.full_url(chosen.hd_url or chosen.sd_url), '{}/{}'.format(profile.name, chosen.name)


def advice_lines(result):
    """What to change outside (video_advice), from the stream numbers and the RTP loss."""
    import video_advice
    # The byte count and lost packets must refer to the same interval.
    packets, logs = result.get('packets') or {}, result.get('logs_analysis') or result.get('logs') or {}
    loss = (result.get('link') or {}).get('loss')
    if loss is None and packets:
        loss = video_advice.rtp_loss_ratio(logs.get('rtp_missed', 0), packets.get('bytes', 0))
    link = video_advice.link_estimate_kbps(packets.get('bitrate_kbps'), loss)
    lines = []
    if loss:
        lines.append('втрати RTP ≈{:.1%}{}'.format(loss, '' if link is None else
                                                    "; зв'язок доніс ≈{:.0f} кбіт/с відео".format(link)))
    warnings = video_advice.stream_warnings(result.get('stream'), packets, link_kbps=link)
    result['warnings'] = [w.code for w in warnings]
    lines += ['! ' + w.text for w in warnings]
    if result.get('transport') == 'udp' and (
            (result.get('logs') or {}).get('decode_error', 0) > 0
            or (result.get('frames') or {}).get('longest_freeze_s', 0) > 1):
        lines.append('на цьому каналі краще TCP')
        result['warnings'].append('prefer_tcp')
    if packets and not result['warnings']:
        lines.append('потік підходить для слабкого зв\'язку (за docs/weak_link_setup.md, розділ 1)')
    return lines


def run_pyav(url, transport, seconds, decode=True, say=print, stop=None, settings=None, write=None):
    counters = install_ffmpeg_log_counters()
    try:
        return _read_pyav(url, transport, seconds, decode, say, stop, settings, counters, write or (lambda _r: None))
    finally:
        logging.getLogger('libav').removeHandler(counters)


def _read_pyav(url, transport, seconds, decode, say, stop, settings, counters, write):
    import av
    result = {'backend': 'pyav', 'transport': transport}
    try:
        timeout = rtsp_open_seconds(settings or {})
        container = av.open(url, options=pyav_options(transport, timeout), timeout=(timeout, timeout))
    except (av.error.FFmpegError, OSError) as exc:
        result.update(error=str(exc), open_failed=True)
        return result
    packets, frames = PacketStats(window_s=max(10.0, seconds)), FrameStats()
    try:
        stream = container.streams.video[0]
        stream.thread_type = 'SLICE'
        ctx = stream.codec_context
        result['stream'] = {'codec': ctx.name, 'profile': ctx.profile, 'width': ctx.width, 'height': ctx.height}
        tb = float(stream.time_base) if stream.time_base else None
        start = last_report = last_write = time.perf_counter()

        def numbers(now):
            return dict(result, packets=packets.snapshot(), frames=frames.snapshot(), logs=counters.snapshot(),
                        watched_s=now - start)
        try:
            for packet in container.demux(stream):
                now = time.perf_counter()
                if now - start >= seconds or (stop is not None and stop.is_set()):
                    break
                if packet.size:
                    pts = packet.pts * tb if packet.pts is not None and tb else None
                    packets.add(now, packet.size, packet.is_keyframe, pts)
                if decode:
                    try:
                        decoded = packet.decode()
                    except av.error.FFmpegError:
                        decoded = []
                    for frame in decoded:
                        _frame_sample(frames, frame.to_ndarray(format='bgr24'), time.perf_counter())
                if now - last_write >= WRITE_EVERY_S:
                    last_write = now
                    write(numbers(now))
                if now - last_report >= REPORT_EVERY_S:
                    last_report = now
                    for line in describe(numbers(now)):
                        say('  ' + line)
                    say('')
        except (av.error.FFmpegError, OSError) as exc:
            # a read timeout or a reset on a bad link ends the run, not the report: keep what was measured
            result['error'] = 'потік обірвався: {}'.format(exc)
        ended = time.perf_counter()
        frames.close(ended)
    finally:
        container.close()
    result.update(packets=packets.snapshot(), logs=counters.snapshot(), watched_s=ended - start)
    if decode:
        result['frames'] = frames.snapshot()
    return result


# -- the app's CaptureWorker ----------------------------------------------------------------------------------
class _LogCount(logging.Handler):
    def __init__(self):
        super().__init__()
        self.behind = 0
        self.reopen_failed = 0
        self.lines = []

    def emit(self, record):
        message = record.getMessage()
        if 'behind; reopening' in message:
            self.behind += 1
        if 'reopen attempt' in message:
            self.reopen_failed += 1
        self.lines.append(message)


class SessionNumbers:
    """S15 V2, V4: what the check's own captures say of their stream; a reconnect brings a new capture."""

    def __init__(self, transport):
        self.transport = transport
        self.stream = {}
        self.packets = {}
        self._kbps = None                     # of the last 10 s that had video: the opening is not in it
        self._totals = OrderedDict()          # id(capture) -> (the capture itself, so that no id comes twice, totals)

    def look(self, capture):
        if capture is None:
            return
        ask = {name: getattr(capture, name, None) for name in ('link_totals', 'stream_info', 'link_numbers')}
        if callable(ask['link_totals']):
            self._totals[id(capture)] = capture, ask['link_totals']()
        if callable(ask['stream_info']):
            self.stream = ask['stream_info']()
        if callable(ask['link_numbers']):
            self._kbps = (ask['link_numbers']() or {}).get('kbps') or self._kbps
        packets = getattr(getattr(capture, 'packets', None), 'snapshot', None)
        if callable(packets):
            now = packets()
            if now.get('packets'):
                self.packets = now

    def link(self):
        """{'kind', 'loss', 'lost', 'received', 'kbps'} over the whole check."""
        totals = [numbers for _capture, numbers in self._totals.values()]
        lost, received = (sum(each.get(key, 0) for each in totals) for key in ('lost', 'received'))
        kind = totals[-1].get('kind', self.transport) if totals else self.transport
        out = {'kind': kind, 'loss': loss_ratio(lost, received) if kind == 'udp' else None}
        if totals:
            out.update(lost=lost, received=received, kbps=self._kbps)
        return out


def run_app(url, transport, backend, seconds, say=print, settings=None, name=None, weak_link=False, stop=None,
            write=None):
    """``stop``: an Event that ends it early; ``write``(result) gets the numbers so far every WRITE_EVERY_S."""
    import app
    from PySide6.QtCore import QCoreApplication
    _qt = QCoreApplication.instance() or QCoreApplication([])     # noqa: F841  (the worker is a QObject)
    settings = dict(settings if settings is not None else saved_settings(), capture_backend=backend)
    log_count = _LogCount()
    logging.getLogger('app').addHandler(log_count)
    worker = app.CaptureWorker('rtsp', url, None, settings, rtsp_transport=transport)
    worker.display_only = True               # S15 V2: the video is checked, not the detector
    worker.camera_name = name                # S7 V3: errors name the camera instead of showing its URL
    worker.native_processing = weak_link     # S7 V6: as the app's «слабкий зв'язок»
    statuses = []
    worker.statusChanged.connect(lambda text: statuses.append(text))
    errors = []
    worker.errorOccurred.connect(lambda text: errors.append(text))
    frames = FrameStats()
    result = {'backend': backend, 'transport': transport}
    start = time.perf_counter()
    # One camera per tool process. Keep counting across CaptureWorker reconnects,
    # separately from the optional packet-only analysis that ran before it.
    counters = install_ffmpeg_log_counters() if backend == 'pyav' else None
    first = None
    last_report = start
    last_write = float('-inf')
    reopens_seen = 0
    stop, write = stop or threading.Event(), write or (lambda _result: None)
    session = SessionNumbers(transport)

    def numbers(now):
        session.look(getattr(worker, '_capture', None))
        shown = frames.snapshot()
        out = dict(result, frames=shown, reopens=worker.take_metrics().get('reconnects', 0), behind=log_count.behind,
                   watched_s=now - start, stopped=stop.is_set(), errors=list(errors), link=session.link(),
                   open_failed=bool(errors) and not shown['frames'])
        if session.stream:
            out['stream'] = session.stream
        if session.packets:
            out['packets'] = session.packets
        if counters is not None:
            out['logs'] = counters.snapshot()
        return out
    try:
        worker.start()
        while time.perf_counter() - start < seconds and worker.isRunning() and not stop.is_set():
            display = worker.take_display_frame()
            now = time.perf_counter()
            if TIMELINE is not None:                 # S12 N3: when each reopen happened (wall clock)
                count = worker.take_metrics().get('reconnects', 0)
                if count > reopens_seen:
                    TIMELINE['reopens'] += [round(time.time(), 4)] * (count - reopens_seen)
                    reopens_seen = count
            if display is not None and display.get('frame') is not None:
                if first is None:
                    first = now - start
                _frame_sample(frames, display['frame'], now)
            else:
                time.sleep(1.0 / 60.0)
            if now - last_write >= WRITE_EVERY_S:
                last_write = now
                write(numbers(now))
            if now - last_report >= REPORT_EVERY_S:
                last_report = now
                for line in describe(numbers(now)):
                    say('  ' + line)
                say('')
        ended = time.perf_counter()
        frames.close(ended)
        result = numbers(ended)
        write(result)                            # before the capture is let go: that may take longer than a stop allows
        stats = getattr(getattr(worker, '_capture', None), 'stats', None)
        if callable(stats):
            result['capture'] = stats()          # PyAV: frames held back after a loss, waits for a key frame
        pipeline = getattr(getattr(worker, '_capture', None), 'pipeline', '')
        if pipeline:
            result['pipeline'] = pipeline        # GStreamer: the exact running pipeline (S7 V5)
            say('конвеєр GStreamer: ' + pipeline)
    finally:
        worker.request('stop')
        worker.wait(15000)
        logging.getLogger('app').removeHandler(log_count)
        if counters is not None:
            logging.getLogger('libav').removeHandler(counters)
            result['logs'] = counters.snapshot()
    metrics = worker.take_metrics()
    result.update(frames=frames.snapshot(), reopens=metrics.get('reconnects', 0),
                  # S12 R1: full opens tried, those closed because the old session came back, link probes
                  attempts=metrics.get('reconnect_attempts', 0), needless_attempts=metrics.get('needless_attempts', 0),
                  probes=metrics.get('reconnect_probes', 0),
                  behind=log_count.behind, reopen_failed=log_count.reopen_failed, first_frame_s=first,
                  errors=errors, statuses=statuses[-20:],
                  open_failed=bool(errors) and not frames.frames)
    return result


def extra_checks(args, result, say):
    """S7 V1: the tunnel to the camera, ONVIF (--onvif) and the path MTU (--mtu); each optional, read only."""
    from urllib.parse import urlsplit
    host = urlsplit(args.url).hostname
    if not host:
        return
    from robot.tunnel import TunnelWatch
    watch = TunnelWatch(host)
    if watch.available:
        path = watch.check()
        result['tunnel'] = path.short() or path.kind
        say('тунель: ' + path.journal_text())
    if args.mtu:
        from tools.path_mtu_check import measure
        measured = measure(host, args.name)
        result['path_mtu'] = measured.mtu
        say(measured.text())
    if args.onvif:
        from tools import onvif_read
        user, password = onvif_read.credentials_from(args.url)
        try:
            profiles, mtu = onvif_read.OnvifReader(onvif_read.device_url_for(args.url), user, password).read_all()
        except onvif_read.OnvifError as exc:
            say('ONVIF недоступний: {} — лишається аналіз самого потоку.'.format(exc))
            return
        result['onvif'] = [vars(p) for p in profiles]
        for line in onvif_read.report_lines(profiles, mtu):
            say(line)


def analyse(args, settings, stop, say):
    """The stream numbers for a backend that does not give them: a PyAV session of its own before the check. One retry;
    its failure says nothing about the camera (S15 V2)."""
    say('аналіз потоку (PyAV, {:.0f} с)…'.format(args.analyze_s))
    for attempt in range(2):
        analysis = run_pyav(args.url, args.transport, args.analyze_s, decode=False, say=lambda _t: None,
                            settings=settings, stop=stop)
        if not analysis.get('error') or stop.is_set():
            break
        if attempt == 0:
            stop.wait(ANALYSIS_RETRY_S)
    out = {'stream': analysis.get('stream', {}), 'packets': analysis.get('packets', {}),
           'logs_analysis': analysis.get('logs')}
    if analysis.get('error') and not stop.is_set():
        out['analysis_error'] = analysis['error']
        say('додатковий аналіз не вдався, на перевірку це не впливає')
    return out


def main(argv=None):
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')      # a cp1251 console or a pipe: no crash on '≈'
    if args.seconds <= 0:
        print('--seconds має бути більше 0', file=sys.stderr)
        return 3
    analysed = args.backend not in ('pyav', 'pyav-raw') and args.analyze_s > 0
    if args.backend in ('pyav', 'pyav-raw') or analysed:
        from tools.robot_deps import require_av
        require_av()
    try:
        args.url, profile_name = resolve_camera(from_env(args.url), weak_link=args.weak_link)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 3
    args.name = profile_name or args.name
    mask = Masker(args.url, args.name, args.show_addresses)

    def say(text):
        print(mask(text), flush=True)

    say('{} · {} · {} · {:.0f} с'.format(args.name, args.backend, args.transport.upper(), args.seconds))
    if args.show_addresses:
        say('адреса: {}'.format(args.url))
    result = {'label': args.label, 'seconds': args.seconds}
    stop = threading.Event()

    def write(numbers):
        write_json(args.json, json.dumps(mask.values({**result, **numbers}), ensure_ascii=False, indent=1))
    settings = default_settings() if args.settings == 'defaults' else saved_settings()
    if args.set:
        settings = apply_overrides(settings, args.set, args.backend, args.transport)
    global TIMELINE
    if args.timeline:
        TIMELINE = {'frames': [], 'reopens': []}
    with ctrl_c_stops(stop):
        write({'watched_s': 0.0})
        if args.backend == 'pyav-raw':
            result.update(run_pyav(args.url, args.transport, args.seconds, say=say, settings=settings, stop=stop,
                                   write=write))
        else:
            if analysed:
                result.update(analyse(args, settings, stop, say))
            if not stop.is_set():
                app_result = run_app(args.url, args.transport, args.backend, args.seconds, say=say, settings=settings,
                                     name=args.name, weak_link=args.weak_link, stop=stop, write=write)
                result.update({k: v for k, v in app_result.items() if k not in ('stream', 'packets') or not analysed})
                if analysed and app_result.get('link') and app_result['link'].get('kbps') is None:
                    result['link'] = dict(app_result['link'], kbps=(result.get('packets') or {}).get('bitrate_kbps'))
        result['stopped'] = stop.is_set()
        result.setdefault('watched_s', 0.0)
        write({})
        say('— підсумок —')
        if stop.is_set():
            say('перевірку зупинено через {:.0f} с'.format(result['watched_s']))
        for line in describe(result):
            say(line)
        for line in advice_lines(result):
            say(line)
        if not stop.is_set():
            try:
                extra_checks(args, result, say)
            except Exception as exc:          # an optional check must not lose the measurement and its JSON
                result['extra_error'] = str(exc)
                say('додаткова перевірка не вдалася: {}'.format(exc))
        if result.get('error'):
            say('помилка відкриття: {}'.format(result['error']))
        for text in result.get('errors') or ():
            say('помилка: {}'.format(text))
        result['finished'] = True
        write({})
    if args.timeline:
        with open(args.timeline, 'w', encoding='utf-8') as handle:
            json.dump(TIMELINE, handle)
    if result.get('error'):
        return 2
    return 0 if (result.get('frames') or {}).get('frames') or (result.get('packets') or {}).get('packets') else 1


if __name__ == '__main__':
    threading.current_thread().name = 'video_link_check'
    sys.exit(main())
