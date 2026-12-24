"""Bench IP cameras: MediaMTX serving H.264 / H.265 streams with a burnt-in clock (S7 N0).

    pixi run bench_camera                                   # every profile, rtsp://127.0.0.1:8554/<profile>
    pixi run bench_camera --profiles weak,typical480 --rtsp-port 8554 --srt-port 8890

Each profile is one "camera": this script draws its frames (tools/video_clock.render_frame: a moving
scene, the wall clock in ms and the frame index as a code strip, the clock as text), pipes them to an
FFmpeg encoder with the profile's settings and publishes the stream to a local MediaMTX
(.bench/mediamtx/mediamtx.exe by default; download it from github.com/bluenviron/mediamtx/releases),
which serves it as rtsp://127.0.0.1:<rtsp-port>/<profile> (UDP and TCP) and
srt://127.0.0.1:<srt-port>?streamid=read:<profile>. Frames are drawn in real time at the profile's
fps; a frame the PC could not draw in time is skipped (counted).

The profiles, as cameras ship them:
- weak:        640x360, 12 fps, H.264 Baseline, 300 kbit/s CBR, GOP 1 s, no B-frames (docs/weak_link_setup.md)
- weak150 / weakkey05: the weak camera at 150 kbit/s, or at 300 kbit/s with a key frame every 0.5 s (S12 T1)
- typical480:  640x480, 25 fps, H.264 High, 1.5 Mbit/s VBR, GOP 2 s (the 2026-12-15 camera's sub stream)
- typical720:  1280x720, 25 fps, H.264 High, 2 Mbit/s VBR, GOP 4 s
- h265:        640x480, 25 fps, H.265, 1 Mbit/s VBR, GOP 2 s
- bframes:     640x480, 25 fps, H.264 High with 2 B-frames, 1.5 Mbit/s VBR, GOP 2 s
- hd1080:      1920x1080, 25 fps, H.264 High, 4 Mbit/s VBR, GOP 2 s (S7 V5: a main stream at full size)
"""
import argparse
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import mkl_compat  # noqa: F401  (before numpy)

from tools import video_clock

ROOT = Path(__file__).resolve().parents[2]
MEDIAMTX = ROOT / '.bench' / 'mediamtx' / 'mediamtx.exe'

PROFILES = {
    'weak': dict(size=(640, 360), fps=12, codec='libx264', profile='baseline', kbps=300, cbr=True, gop_s=1.0,
                 bframes=0),
    # S12 T1: the camera advice (the weak camera with less bitrate, or key frames twice as often)
    'weak150': dict(size=(640, 360), fps=12, codec='libx264', profile='baseline', kbps=150, cbr=True, gop_s=1.0,
                    bframes=0),
    'weakkey05': dict(size=(640, 360), fps=12, codec='libx264', profile='baseline', kbps=300, cbr=True, gop_s=0.5,
                      bframes=0),
    'typical480': dict(size=(640, 480), fps=25, codec='libx264', profile='high', kbps=1500, cbr=False, gop_s=2.0,
                       bframes=0),
    'typical720': dict(size=(1280, 720), fps=25, codec='libx264', profile='high', kbps=2000, cbr=False, gop_s=4.0,
                       bframes=0),
    'h265': dict(size=(640, 480), fps=25, codec='libx265', profile=None, kbps=1000, cbr=False, gop_s=2.0,
                 bframes=0),
    'bframes': dict(size=(640, 480), fps=25, codec='libx264', profile='high', kbps=1500, cbr=False, gop_s=2.0,
                    bframes=2),
    'hd1080': dict(size=(1920, 1080), fps=25, codec='libx264', profile='high', kbps=4000, cbr=False, gop_s=2.0,
                   bframes=0),
}


def ffmpeg_path():
    bundled = Path(sys.executable).resolve().parent / 'Library' / 'bin' / 'ffmpeg.exe'
    return str(bundled) if bundled.is_file() else 'ffmpeg'


def encoder_args(spec):
    """FFmpeg output options for a profile (rawvideo BGR in, one video stream out)."""
    gop = max(1, int(round(spec['fps'] * spec['gop_s'])))
    kbps = spec['kbps']
    # x265 'veryfast' needs most of a 4-core PC at 640x480 25 fps: 'ultrafast' (bench only)
    preset = 'ultrafast' if spec['codec'] == 'libx265' else 'veryfast'
    args = ['-c:v', spec['codec'], '-pix_fmt', 'yuv420p', '-preset', preset, '-g', str(gop),
            '-keyint_min', str(gop), '-b:v', '{}k'.format(kbps)]
    if spec['cbr']:
        args += ['-minrate', '{}k'.format(kbps), '-maxrate', '{}k'.format(kbps), '-bufsize', '{}k'.format(kbps)]
    else:
        args += ['-maxrate', '{}k'.format(int(kbps * 1.5)), '-bufsize', '{}k'.format(kbps * 2)]
    if spec['codec'] == 'libx264':
        args += ['-profile:v', spec['profile'], '-bf', str(spec['bframes']), '-sc_threshold', '0']
        params = ['scenecut=0', 'repeat-headers=1']
        if spec['cbr']:
            params.append('nal-hrd=cbr')
        args += ['-x264-params', ':'.join(params)]
        if spec['bframes'] == 0:
            args += ['-tune', 'zerolatency']
    else:
        args += ['-x265-params', 'scenecut=0:repeat-headers=1:bframes={}:log-level=error'.format(spec['bframes']),
                 '-tune', 'zerolatency', '-tag:v', 'hvc1']
    return args


def mediamtx_config(rtsp_port, srt_port, rtp_port):
    return '\n'.join((
        'logLevel: info',
        'logDestinations: [file]',
        'logFile: mediamtx.log',
        'api: false', 'metrics: false', 'pprof: false', 'playback: false',
        'rtmp: false', 'hls: false', 'webrtc: false', 'moq: false',
        'rtsp: true',
        'rtspTransports: [udp, tcp]',
        'rtspAddress: :{}'.format(rtsp_port),
        'rtpAddress: :{}'.format(rtp_port),
        'rtcpAddress: :{}'.format(rtp_port + 1),
        'srt: true',
        'srtAddress: :{}'.format(srt_port),
        'writeQueueSize: 512',
        'paths:',
        '  all_others:',
        '',
    ))


class Camera(threading.Thread):
    def __init__(self, name, spec, rtsp_port, seconds=None, ffmpeg=None):
        super().__init__(name='camera-' + name, daemon=True)
        self.camera, self.spec, self.port, self.seconds = name, spec, rtsp_port, seconds
        self.ffmpeg = ffmpeg or ffmpeg_path()
        self.frames = self.skipped = 0
        self.error = None
        self.stop_event = threading.Event()

    def command(self):
        width, height = self.spec['size']
        return ([self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'bgr24',
                 '-s', '{}x{}'.format(width, height), '-r', str(self.spec['fps']), '-i', '-']
                + encoder_args(self.spec)
                + ['-f', 'rtsp', '-rtsp_transport', 'tcp', 'rtsp://127.0.0.1:{}/{}'.format(self.port, self.camera)])

    def run(self):
        width, height = self.spec['size']
        period = 1.0 / self.spec['fps']
        try:
            proc = subprocess.Popen(self.command(), stdin=subprocess.PIPE,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError as exc:
            self.error = 'ffmpeg did not start: {}'.format(exc)
            return
        start = time.perf_counter()
        index = 0
        try:
            while not self.stop_event.is_set():
                due = start + index * period
                now = time.perf_counter()
                if self.seconds is not None and now - start >= self.seconds:
                    break
                if now < due:
                    time.sleep(min(period, due - now))
                    continue
                if now - due > period:                       # late by more than a frame: skip it
                    index += 1
                    self.skipped += 1
                    continue
                frame = video_clock.render_frame(index, width, height, int(time.time() * 1000))
                proc.stdin.write(frame.tobytes())
                self.frames += 1
                index += 1
        except (BrokenPipeError, OSError) as exc:
            self.error = 'ffmpeg pipe closed: {}'.format(exc)
        finally:
            try:
                proc.stdin.close()
            except OSError as exc:
                self.error = self.error or 'ffmpeg pipe close failed: {}'.format(exc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def start_mediamtx(path, rtsp_port, srt_port, rtp_port, workdir):
    workdir.mkdir(parents=True, exist_ok=True)
    config = workdir / 'mediamtx.yml'
    config.write_text(mediamtx_config(rtsp_port, srt_port, rtp_port), encoding='utf-8')
    return subprocess.Popen([str(path), str(config)], cwd=str(workdir),
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Bench IP cameras with a burnt-in clock (MediaMTX + FFmpeg).')
    parser.add_argument('--profiles', default=','.join(PROFILES),
                        help='comma-separated: ' + ', '.join(PROFILES) + ' (default all)')
    parser.add_argument('--rtsp-port', type=int, default=8554)
    parser.add_argument('--srt-port', type=int, default=8890)
    parser.add_argument('--rtp-port', type=int, default=8000, help='MediaMTX RTP port (RTCP = +1)')
    parser.add_argument('--mediamtx', default=str(MEDIAMTX))
    parser.add_argument('--no-server', action='store_true', help='publish to a MediaMTX that already runs')
    parser.add_argument('--seconds', type=float, default=None, help='stop after this long (default: Ctrl+C)')
    args = parser.parse_args(argv)
    args.profiles = [p.strip() for p in args.profiles.split(',') if p.strip()]
    unknown = [p for p in args.profiles if p not in PROFILES]
    if unknown:
        parser.error('unknown profile(s): {}'.format(', '.join(unknown)))
    return args


def main(argv=None):
    args = parse_args(argv)
    server = None
    if not args.no_server:
        if not Path(args.mediamtx).is_file():
            print('MediaMTX not found: {} (download mediamtx_*_windows_amd64.zip from '
                  'github.com/bluenviron/mediamtx/releases into .bench/mediamtx/)'.format(args.mediamtx))
            return 2
        server = start_mediamtx(args.mediamtx, args.rtsp_port, args.srt_port, args.rtp_port,
                                ROOT / '.bench' / 'run' / 'mediamtx-{}'.format(args.rtsp_port))
        time.sleep(1.0)
    cameras = [Camera(name, PROFILES[name], args.rtsp_port, args.seconds) for name in args.profiles]
    for camera in cameras:
        camera.start()
        print('camera {}: rtsp://127.0.0.1:{}/{}  srt://127.0.0.1:{}?streamid=read:{}'.format(
            camera.camera, args.rtsp_port, camera.camera, args.srt_port, camera.camera), flush=True)
    try:
        while any(camera.is_alive() for camera in cameras):
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for camera in cameras:
            camera.stop_event.set()
        for camera in cameras:
            camera.join(timeout=10)
            print('camera {}: {} frames, {} skipped{}'.format(
                camera.camera, camera.frames, camera.skipped, '; ' + camera.error if camera.error else ''))
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
    return 0 if all(camera.error is None for camera in cameras) else 1


if __name__ == '__main__':
    os.environ.setdefault('PYTHONUNBUFFERED', '1')
    sys.exit(main())
