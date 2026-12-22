"""H.264 clips through the ffmpeg of the pixi env (libx264), camera-like rate."""

import shutil
import subprocess
import sys
from pathlib import Path

# [ПРИПУЩЕННЯ] 0.15 bit per pixel per frame: a 640x360 15 FPS sub-stream at
# ~520 kbit/s, typical for IP cameras.
CAMERA_BPP = 0.15
GOP_SECONDS = 2.0


def ffmpeg_path():
    candidate = Path(sys.prefix) / 'Library' / 'bin' / 'ffmpeg.exe'
    if candidate.is_file():
        return str(candidate)
    found = shutil.which('ffmpeg')
    if not found:
        raise FileNotFoundError('ffmpeg not found in the pixi env or on PATH')
    return found


def camera_bitrate(width, height, fps, bpp=CAMERA_BPP):
    return int(bpp * width * height * fps)


def write_h264(frames, path, fps, bitrate=None):
    """Encode BGR uint8 frames (same size) to an H.264 .mp4 at ``fps``."""
    frames = iter(frames)
    first = next(frames)
    height, width = first.shape[:2]
    if width % 2 or height % 2:
        raise ValueError('H.264 yuv420p needs even frame sizes, got {}x{}'.format(width, height))
    rate = bitrate or camera_bitrate(width, height, fps)
    command = [
        ffmpeg_path(), '-hide_banner', '-loglevel', 'error', '-y',
        '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', '{}x{}'.format(width, height),
        '-r', '{:g}'.format(fps), '-i', '-',
        '-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'zerolatency',
        '-b:v', str(rate), '-maxrate', str(rate), '-bufsize', str(rate),
        '-g', str(max(1, int(round(fps * GOP_SECONDS)))), '-bf', '0',
        '-pix_fmt', 'yuv420p', str(path),
    ]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    pipe_error = None
    try:
        try:
            process.stdin.write(first.tobytes())
            for frame in frames:
                if frame.shape[:2] != (height, width):
                    raise ValueError('frame size changed inside a clip')
                process.stdin.write(frame.tobytes())
        except (BrokenPipeError, OSError) as exc:
            pipe_error = exc                  # ffmpeg exited early; its stderr says why
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError) as exc:
                pipe_error = pipe_error or exc
    finally:
        error = process.stderr.read()
        process.stderr.close()
        code = process.wait()
    if code or pipe_error is not None:
        raise RuntimeError('ffmpeg failed ({}): {} {}'.format(
            code, error.decode(errors='replace').strip(), pipe_error or ''))
