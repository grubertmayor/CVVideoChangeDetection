"""Capture-latency bench for the live RTSP path on a weak network (P1.0).

    python -m tools.latency_bench run --transport tcp --scenarios all --gop 1
    python -m tools.latency_bench run --transport udp --scenarios clean,disconnect_5s

Pieces (all local, nothing leaves the machine):

* generator process: 1280x720 BGR frames at 15 FPS, a moving texture plus the
  frame index as a black/white block pattern in the top-left corner; piped into
  ffmpeg (libx264, CBR, keyframe every ``--gop`` seconds) which publishes RTSP
  to a local mediamtx.  The wall-clock time each frame is written to ffmpeg is
  its send time.
* relay process: a TCP relay between the client and mediamtx (RTSP over TCP
  carries the media in the same connection).  It adds delay + jitter, caps the
  bandwidth, stalls (data held, TCP back-pressure) and drops the link (open
  connections closed; new ones held silent until the link is back).  With UDP
  only the RTSP control connection passes the relay: the media impairments do
  not apply (rows marked "not validated").
* client (this process): the app's own ``CaptureWorker`` (RTSP source, reader,
  reconnect logic, processing with ``--algorithm``) polled like the UI does
  (``take_display_frame`` every 16 ms).  Each displayed frame is decoded:
  capture latency = reader capture time - send time; display latency = poll
  time - send time.  A frame whose pattern does not decode or whose picture
  differs from the generated frame (more than ``CORRUPT_SHARE`` of a 160x90
  grey thumbnail off by > ``BAD_LEVEL``) counts as a corrupted frame shown.

The P1 before/after runs use TCP and DEFAULT_SCENARIOS; jitter, bandwidth cap
and repeated disconnects stay available with --scenarios. UDP packet loss is
not simulated.

mediamtx is not committed: put mediamtx.exe in datasets/tools/mediamtx/ (or
PATH).  ffmpeg comes from the pixi env.
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import asyncio
import json
import logging
import multiprocessing as mp
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import cv2
import numpy as np

LOG = logging.getLogger('latency_bench')
ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / 'datasets' / 'latency_bench'
MEDIAMTX_DIR = ROOT / 'datasets' / 'tools' / 'mediamtx'

WIDTH, HEIGHT, FPS = 1280, 720, 15
BITRATE = '2M'                      # CBR, a typical 720p camera main stream
SERVER_PORT, RELAY_PORT = 8554, 8555
STREAM_PATH = 'bench'
INDEX_BITS, CHECK_BITS = 16, 8
CELL = 24                           # px per pattern cell; 6 x 4 cells
GRID_COLS, GRID_ROWS = 6, 4
PATTERN_W, PATTERN_H = GRID_COLS * CELL, GRID_ROWS * CELL
THUMB = (160, 90)
BAD_LEVEL = 40.0                    # grey levels: a thumbnail pixel this far from the generated frame is "bad"
CORRUPT_SHARE = 0.02                # corrupted when > 2 % of the thumbnail is bad (clean x264: see `calibrate`)
BACK_TO_NOW_MS = 500.0              # "recovered" = displayed capture latency back under this
SEND_SLOTS = 1 << INDEX_BITS
POLL_S = 0.016                      # the UI refresh timer (app.py refresh_timer.start(16))


# ------------------------------------------------------------------ frame index pattern

def _check(index):
    return ((index * 31 + 7) ^ (index >> 8)) & 0xFF


def encode_index(frame, index):
    """Draw ``index`` (16 bits) and an 8-bit check as black/white cells in the top-left corner."""
    index &= SEND_SLOTS - 1
    bits = [(index >> b) & 1 for b in range(INDEX_BITS)] + [(_check(index) >> b) & 1 for b in range(CHECK_BITS)]
    for n, bit in enumerate(bits):
        row, col = divmod(n, GRID_COLS)
        frame[row * CELL:(row + 1) * CELL, col * CELL:(col + 1) * CELL] = 255 if bit else 0
    return frame


def decode_index(frame):
    """The index drawn by ``encode_index``, or None when the cells are unreadable or the check fails."""
    if frame is None or frame.shape[0] < PATTERN_H or frame.shape[1] < PATTERN_W:
        return None
    grey = frame[:PATTERN_H, :PATTERN_W]
    if grey.ndim == 3:
        grey = grey.mean(axis=2)
    margin = CELL // 4
    cells = grey.reshape(GRID_ROWS, CELL, GRID_COLS, CELL)[:, margin:-margin, :, margin:-margin].mean(axis=(1, 3))
    flat = cells.reshape(-1)
    if np.any(np.abs(flat - 127.5) < 64):          # a smeared cell is neither black nor white
        return None
    bits = (flat > 127.5).astype(int)
    index = sum(int(b) << n for n, b in enumerate(bits[:INDEX_BITS]))
    check = sum(int(b) << n for n, b in enumerate(bits[INDEX_BITS:]))
    return index if check == _check(index) else None


# ------------------------------------------------------------------ generated picture

def base_texture(seed=20261205):
    rng = np.random.default_rng(seed)
    # large full-contrast blobs (visible in the 160x90 thumbnail, so grey decoder blocks stand out)
    coarse = rng.integers(0, 256, (HEIGHT // 40, WIDTH // 40, 3), dtype=np.uint8)
    blobs = cv2.resize(coarse, (WIDTH, HEIGHT), interpolation=cv2.INTER_CUBIC).astype(np.int16)
    # plus fine detail, so the encoder has real bits to spend
    fine = cv2.GaussianBlur(rng.integers(0, 256, (HEIGHT, WIDTH, 3), dtype=np.uint8), (0, 0), 1.5).astype(np.int16)
    return np.clip(blobs + (fine - 128) // 2, 0, 255).astype(np.uint8)


def make_frame(texture, index):
    frame = np.roll(texture, 4 * index, axis=1)
    return encode_index(frame, index)


def reference_thumb(texture, index):
    return _thumb(make_frame(texture, index))


def bad_share(frame, texture, index):
    """Share of thumbnail pixels that differ from the generated frame by more than BAD_LEVEL."""
    return float((np.abs(_thumb(frame) - reference_thumb(texture, index)) > BAD_LEVEL).mean())


def _thumb(frame):
    small = cv2.resize(frame, THUMB, interpolation=cv2.INTER_AREA)
    small = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
    small[:int(np.ceil(PATTERN_H * THUMB[1] / HEIGHT)), :int(np.ceil(PATTERN_W * THUMB[0] / WIDTH))] = 0
    return small


# ------------------------------------------------------------------ server side

def ffmpeg_exe():
    candidate = Path(sys.executable).parent / 'Library' / 'bin' / 'ffmpeg.exe'
    return str(candidate) if candidate.is_file() else shutil.which('ffmpeg')


def mediamtx_exe():
    candidate = MEDIAMTX_DIR / 'mediamtx.exe'
    return str(candidate) if candidate.is_file() else shutil.which('mediamtx')


def write_mediamtx_config(path):
    path.write_text('\n'.join((
        'logLevel: warn',
        'api: false', 'metrics: false', 'pprof: false', 'playback: false',
        'rtmp: false', 'hls: false', 'webrtc: false', 'srt: false',
        'rtsp: true',
        'rtspTransports: [udp, tcp]',
        'rtspAddress: :{}'.format(SERVER_PORT),
        'rtpAddress: :8000', 'rtcpAddress: :8001',
        'paths:', '  all_others:', '')), encoding='utf-8')


def generator_command(gop_s, bframes=0, audio=False):
    """ffmpeg command: raw BGR frames on stdin -> H.264 (+ AAC sine with ``audio``) -> RTSP.

    ``bframes`` > 0 gives a stream like many cameras and relays (High profile,
    B-frames: decode order differs from display order).
    """
    gop = int(round(gop_s * FPS))
    cmd = [ffmpeg_exe(), '-hide_banner', '-loglevel', 'error',
           '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', '{}x{}'.format(WIDTH, HEIGHT), '-r', str(FPS), '-i', '-']
    if audio:
        cmd += ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=44100']
    cmd += ['-map', '0:v'] + (['-map', '1:a', '-c:a', 'aac', '-b:a', '64k'] if audio else [])
    # zerolatency (no lookahead, no frame threads) in both cases, so the only added
    # delay with B-frames is their reordering; b-adapt=0 needs no lookahead
    x264 = 'nal-hrd=cbr' if bframes <= 0 else 'nal-hrd=cbr:bframes={}:b-adapt=0'.format(int(bframes))
    cmd += ['-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'zerolatency']
    cmd += [] if bframes <= 0 else ['-profile:v', 'high']
    cmd += ['-pix_fmt', 'yuv420p', '-g', str(gop), '-keyint_min', str(gop), '-sc_threshold', '0',
            '-b:v', BITRATE, '-maxrate', BITRATE, '-bufsize', BITRATE, '-x264-params', x264,
            '-f', 'rtsp', '-rtsp_transport', 'tcp', 'rtsp://127.0.0.1:{}/{}'.format(SERVER_PORT, STREAM_PATH)]
    return cmd


def generator_main(send_times, started, stop, gop_s, log_path, bframes=0, audio=False):
    """Publish frames until ``stop`` is set; send_times[index % SEND_SLOTS] = wall time of the write."""
    texture = base_texture()
    cmd = generator_command(gop_s, bframes, audio)
    with open(log_path, 'ab') as log:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=log)
        t0 = time.perf_counter()
        index = 0
        try:
            while not stop.is_set():
                frame = make_frame(texture, index)
                due = t0 + index / FPS
                delay = due - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                send_times[index % SEND_SLOTS] = time.time()
                proc.stdin.write(frame.tobytes())
                if index == 0:
                    started.set()
                index += 1
        except OSError as error:            # BrokenPipeError: ffmpeg exited
            log.write('generator: {}\n'.format(error).encode())
        finally:
            try:
                proc.stdin.close()
            except OSError as error:
                log.write('generator: closing ffmpeg stdin: {}\n'.format(error).encode())
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)


# ------------------------------------------------------------------ impairment relay

class Link:
    """Impairment state shared with the relay process (wall-clock seconds)."""

    def __init__(self):
        self.delay_ms = mp.Value('d', 0.0)
        self.jitter_ms = mp.Value('d', 0.0)
        self.rate_bps = mp.Value('d', 0.0)       # 0 = no cap
        self.stall_until = mp.Value('d', 0.0)
        self.down_until = mp.Value('d', 0.0)
        self.drops = mp.Value('i', 0)           # bumped to close the open connections

    def clear(self):
        for value in (self.delay_ms, self.jitter_ms, self.rate_bps, self.stall_until, self.down_until):
            value.value = 0.0


RELAY_BUFFER = 256 * 1024   # bytes held per connection before the relay stops reading (TCP back-pressure)


async def _pump_up(reader, writer):
    while True:
        data = await reader.read(65536)
        if not data:
            break
        writer.write(data)
        await writer.drain()


async def _pump_down(reader, writer, link, rng):
    """Server -> client with delay, jitter, bandwidth cap and stalls.

    Order is preserved (TCP): a chunk never overtakes the one before it, so the
    added delay is the running maximum of delay +- jitter (head-of-line
    blocking), up to delay + jitter.
    """
    queue = asyncio.Queue()
    held = [0]

    async def receive():
        while True:
            while held[0] > RELAY_BUFFER:
                await asyncio.sleep(0.005)
            data = await reader.read(16384)
            jitter = link.jitter_ms.value
            delay = link.delay_ms.value + (rng.uniform(-jitter, jitter) if jitter else 0.0)
            held[0] += len(data)
            await queue.put((time.time() + max(0.0, delay) / 1000.0, data))
            if not data:
                return

    async def send():
        last_due = 0.0
        while True:
            due, data = await queue.get()
            due = max(due, last_due)
            last_due = due
            while True:
                now = time.time()
                wait = max(due - now, link.stall_until.value - now)
                if wait <= 0:
                    break
                await asyncio.sleep(min(wait, 0.05))
            if not data:
                writer.close()
                return
            rate = link.rate_bps.value
            if rate > 0:
                await asyncio.sleep(len(data) * 8.0 / rate)
            writer.write(data)
            await writer.drain()
            held[0] -= len(data)

    await asyncio.gather(receive(), send())


async def _relay(link, listen_port, target_port):
    rng = random.Random(1205)

    async def handle(client_reader, client_writer):
        if time.time() < link.down_until.value:
            # link down: the connection stays silent until the link is back, then it is cut
            while time.time() < link.down_until.value:
                await asyncio.sleep(0.05)
            client_writer.close()
            return
        try:
            server_reader, server_writer = await asyncio.open_connection('127.0.0.1', target_port)
        except OSError as error:
            LOG.warning('relay: server connection failed: %s', error)
            client_writer.close()
            return
        pair = (client_writer, server_writer)
        drops = link.drops.value
        tasks = [asyncio.ensure_future(_pump_up(client_reader, server_writer)),
                 asyncio.ensure_future(_pump_down(server_reader, client_writer, link, rng))]
        try:
            # one direction ending (client closed, server reset) ends the connection
            while not any(t.done() for t in tasks):
                if link.drops.value != drops or time.time() < link.down_until.value:
                    break
                await asyncio.sleep(0.02)
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except OSError as error:      # reset by the peer: the normal end of a dropped link
                    LOG.info('relay: connection ended: %s', error)
            for w in pair:
                w.close()

    server = await asyncio.start_server(handle, '127.0.0.1', listen_port)
    async with server:
        await server.serve_forever()


def relay_main(link, log_path, listen_port=RELAY_PORT, target_port=SERVER_PORT):
    logging.basicConfig(filename=str(log_path), level=logging.WARNING)
    asyncio.run(_relay(link, listen_port, target_port))


# ------------------------------------------------------------------ scenarios

# (name, total seconds, events) ; event = (at_s, kind, value)
SCENARIOS = {
    'clean': (30, []),
    'jitter_150_100': (30, [(0, 'jitter', (150, 100))]),
    'cap_1500k': (30, [(0, 'cap', 1.5e6)]),
    'stall_2s': (30, [(10, 'stall', 2.0)]),
    'disconnect_5s': (40, [(10, 'down', 5.0)]),
    'repeated_disconnects': (60, [(t, 'down', 1.0) for t in (8, 18, 28, 38, 48)]),
}
DEFAULT_SCENARIOS = ('clean', 'stall_2s', 'disconnect_5s')   # the P1 before/after set (TCP)
TCP_ONLY = ('jitter_150_100', 'cap_1500k', 'stall_2s')   # media impairments need RTSP over TCP


def apply_event(link, kind, value):
    now = time.time()
    if kind == 'jitter':
        link.delay_ms.value, link.jitter_ms.value = value
    elif kind == 'cap':
        link.rate_bps.value = value
    elif kind == 'stall':
        link.stall_until.value = now + value
    elif kind == 'down':
        link.down_until.value = now + value
        link.drops.value += 1
    return now + (value if kind in ('stall', 'down') else 0.0)


# ------------------------------------------------------------------ client

def udp_sockets_of_this_process():
    """UDP sockets open in this process (RTP/RTCP when the session really uses UDP)."""
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'UDP'], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as error:
        LOG.warning('netstat failed: %s', error)
        return None
    pid = str(os.getpid())
    return sum(1 for line in out.splitlines() if line.split() and line.split()[-1] == pid)


def cpu_seconds():
    t = os.times()
    return t.user + t.system


class Probe:
    """Polls the worker like the UI does and scores every displayed frame."""

    def __init__(self, worker, send_times, texture):
        self.worker = worker
        self.send_times = send_times
        self.texture = texture
        self.offset = time.time() - time.perf_counter()
        self.rows = []
        self.stop = threading.Event()
        self.thread_cpu = 0.0                   # CPU seconds of this probe thread, updated every poll
        self.readers = {}
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        start_cpu = time.thread_time()
        while not self.stop.is_set():
            self.thread_cpu = time.thread_time() - start_cpu
            reader = self.worker._reader
            if reader is not None:
                self.readers[id(reader)] = reader
            display = self.worker.take_display_frame()
            now = time.time()
            if display is not None:
                self._score(display, now)
            time.sleep(POLL_S)

    def _score(self, display, now):
        frame = display['frame']
        index = decode_index(frame)
        captured = display['captured_at'] + self.offset
        row = {'t': now, 'captured': captured, 'index': index, 'shape': tuple(frame.shape),
               'received': self.received()}
        if index is not None:
            sent = self.send_times[index % SEND_SLOTS]
            row['capture_ms'] = (captured - sent) * 1000.0
            row['display_ms'] = (now - sent) * 1000.0
            row['bad'] = bad_share(frame, self.texture, index)
        self.rows.append(row)

    def received(self):
        return sum(r._frame_sequence for r in self.readers.values())


def _pct(values, q):
    return float(np.percentile(values, q)) if values else None


def run_scenario(name, transport, algorithm, send_times, link, backend_settings=None):
    from PySide6.QtCore import Qt
    from app import CaptureWorker, DEFAULT_SETTINGS

    duration, events = SCENARIOS[name]
    link.clear()
    url = 'rtsp://127.0.0.1:{}/{}'.format(RELAY_PORT, STREAM_PATH)
    settings = dict(DEFAULT_SETTINGS)
    settings.update(backend_settings or {})
    worker = CaptureWorker('rtsp', url, None, settings, algorithm=algorithm, rtsp_transport=transport)
    statuses, errors = [], []
    worker.statusChanged.connect(lambda m: statuses.append((time.time(), m)), Qt.ConnectionType.DirectConnection)
    worker.errorOccurred.connect(lambda m: errors.append((time.time(), m)), Qt.ConnectionType.DirectConnection)
    probe = Probe(worker, send_times, base_texture())
    cpu0 = cpu_seconds()
    t_start = time.time()
    worker.start()
    probe.thread.start()
    impairments = []
    pending = sorted(events)        # times are relative to the first displayed frame
    first_frame_at = None
    actual_transport = None
    while time.time() - t_start < duration + 20:
        if actual_transport is None and first_frame_at is not None and time.time() - first_frame_at > 3:
            udp = udp_sockets_of_this_process()
            actual_transport = 'unknown' if udp is None else ('udp' if udp >= 2 else 'tcp')
        if first_frame_at is None and probe.rows:
            first_frame_at = probe.rows[0]['t']
        if first_frame_at is not None:
            elapsed = time.time() - first_frame_at
            while pending and elapsed >= pending[0][0]:
                at, kind, value = pending.pop(0)
                begin = time.time()
                end = apply_event(link, kind, value)
                impairments.append((kind, begin, end))
            if elapsed >= duration:
                break
        if errors and not worker.isRunning():
            break
        time.sleep(0.02)
    wall = time.time() - t_start
    cpu = cpu_seconds() - cpu0 - probe.thread_cpu      # until the end of the scenario, without stopping
    probe.stop.set()
    probe.thread.join(2)
    stop_t0 = time.perf_counter()
    worker.request('stop')
    worker.wait(15000)
    stop_ms = (time.perf_counter() - stop_t0) * 1000.0
    link.clear()
    result = summarize(name, transport, probe, impairments, t_start, first_frame_at, wall, cpu, stop_ms,
                       statuses, errors)
    result['actual_transport'] = actual_transport
    return result


def summarize(name, transport, probe, impairments, t_start, first_frame_at, wall, cpu, stop_ms,
              statuses, errors):
    rows = probe.rows
    good = [r for r in rows if r['index'] is not None]
    capture = [r['capture_ms'] for r in good]
    display = [r['display_ms'] for r in good]
    corrupted = [r for r in rows if r['index'] is None or r.get('bad', 0.0) > CORRUPT_SHARE]
    recover = []
    for n, (kind, begin, end) in enumerate(impairments):
        if kind not in ('stall', 'down'):
            continue
        # a recovery counts for this event only before the next event begins
        limit = impairments[n + 1][1] if n + 1 < len(impairments) else float('inf')
        after = [r for r in good if end <= r['t'] < limit and r['capture_ms'] <= BACK_TO_NOW_MS]
        first_new = [r for r in rows if end <= r['t'] < limit]
        recover.append({'kind': kind, 'back_to_now_s': (after[0]['t'] - end) if after else None,
                        'first_frame_s': (first_new[0]['t'] - end) if first_new else None})
    distinct = len({r['index'] for r in good})
    # frames sent between the first and the last displayed frame vs frames the reader received then
    sent = received = 0
    if len(good) > 1:
        sent = (good[-1]['index'] - good[0]['index']) % SEND_SLOTS
        received = good[-1]['received'] - good[0]['received']
    return {
        'scenario': name, 'transport': transport,
        'first_frame_s': (first_frame_at - t_start) if first_frame_at else None,
        'displayed': len(rows), 'distinct_displayed': distinct,
        'reader_frames': received, 'sent_during_display': sent, 'dropped': max(0, sent - received),
        'capture_ms': {'p50': _pct(capture, 50), 'p95': _pct(capture, 95), 'max': max(capture) if capture else None},
        'display_ms': {'p50': _pct(display, 50), 'p95': _pct(display, 95), 'max': max(display) if display else None},
        'corrupted_shown': len(corrupted),
        # frames shown after a frame with a higher index (decode order leaking to the screen)
        'out_of_order': sum(1 for a, b in zip(good, good[1:]) if b['index'] < a['index']),
        'bad_share_p99': _pct([r['bad'] for r in good], 99),
        'recover': recover,
        'cpu_pct_one_core': 100.0 * cpu / wall if wall else None,
        'stop_ms': stop_ms,
        'errors': [m for _, m in errors],
        'statuses': [(round(t - t_start, 2), m) for t, m in statuses],
        'frame_shape': rows[0]['shape'] if rows else None,
        # raw rows (seconds since start), so later reports can recompute other statistics
        'rows': [[round(r['t'] - t_start, 3), r['index'], None if r.get('capture_ms') is None else round(r['capture_ms'], 1),
                  None if r.get('bad') is None else round(r['bad'], 4)] for r in rows],
    }


# ------------------------------------------------------------------ orchestration

class Server:
    def __init__(self, gop_s, run_dir, bframes=0, audio=False):
        self.run_dir = run_dir
        self.gop_s = gop_s
        self.bframes = bframes
        self.audio = audio
        self.procs = []

    def __enter__(self):
        self.mediamtx = self.generator = self.relay = self.mtx_log = None
        try:
            return self._start()
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def _start(self):
        exe = mediamtx_exe()
        if exe is None:
            raise SystemExit('mediamtx not found: put mediamtx.exe in {} (see the module docstring)'.format(MEDIAMTX_DIR))
        if ffmpeg_exe() is None:
            raise SystemExit('ffmpeg not found')
        config = self.run_dir / 'mediamtx.yml'
        write_mediamtx_config(config)
        self.mtx_log = open(self.run_dir / 'mediamtx.log', 'ab')
        self.mediamtx = subprocess.Popen([exe, str(config)], stdout=self.mtx_log, stderr=self.mtx_log)
        _wait_port(SERVER_PORT)
        self.send_times = mp.Array('d', SEND_SLOTS, lock=False)
        self.link = Link()
        self.stop = mp.Event()
        started = mp.Event()
        self.generator = mp.Process(target=generator_main, args=(self.send_times, started, self.stop, self.gop_s,
                                                                 str(self.run_dir / 'ffmpeg.log'),
                                                                 self.bframes, self.audio), daemon=True)
        self.relay = mp.Process(target=relay_main, args=(self.link, str(self.run_dir / 'relay.log')), daemon=True)
        self.generator.start()
        self.relay.start()
        if not started.wait(20):
            raise RuntimeError('generator did not start (see ffmpeg.log)')
        _wait_port(RELAY_PORT)
        time.sleep(2.0)   # mediamtx has the stream and a keyframe
        return self

    def __exit__(self, *exc):
        if getattr(self, 'stop', None) is not None:
            self.stop.set()                 # the generator closes ffmpeg itself
        for proc in (self.generator, self.relay):
            if proc is None:
                continue
            proc.join(10 if proc is self.generator else 0.1)
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
        if self.mediamtx is not None:
            self.mediamtx.terminate()
            try:
                self.mediamtx.wait(10)
            except subprocess.TimeoutExpired:
                self.mediamtx.kill()
                self.mediamtx.wait(5)
        if self.mtx_log is not None:
            self.mtx_log.close()


def _wait_port(port, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex(('127.0.0.1', port)) == 0:
                return
        time.sleep(0.1)
    raise RuntimeError('port {} did not open'.format(port))


def calibrate(run_dir, seconds=10.0):
    """Decode the stream straight from mediamtx (no app code) and print the MAD distribution."""
    os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = 'rtsp_transport;tcp|fflags;nobuffer|flags;low_delay'
    with Server(1.0, run_dir) as server:
        # one decoder thread: OpenCV's default frame threading holds frames back
        cap = cv2.VideoCapture('rtsp://127.0.0.1:{}/{}'.format(SERVER_PORT, STREAM_PATH), cv2.CAP_FFMPEG,
                               [cv2.CAP_PROP_N_THREADS, 1])
        texture = base_texture()
        mads, indices, latency = [], 0, []
        end = time.time() + seconds
        while time.time() < end:
            ok, frame = cap.read()
            if not ok:
                continue
            index = decode_index(frame)
            if index is None:
                continue
            indices += 1
            latency.append((time.time() - server.send_times[index % SEND_SLOTS]) * 1000.0)
            mads.append(bad_share(frame, texture, index))
        cap.release()
    if not mads:
        raise SystemExit('no frame decoded; see {}'.format(run_dir))
    print('decoded {} frames; bad share p50 {:.4f} p99 {:.4f} max {:.4f}'.format(
        indices, _pct(mads, 50), _pct(mads, 99), max(mads)))
    steady = latency[len(latency) // 3:]
    floor = {'p50': _pct(steady, 50), 'p95': _pct(steady, 95)}
    print('direct read latency (floor, no app code), last 2/3: p50 {:.1f} p95 {:.1f} ms'.format(
        floor['p50'], floor['p95']))
    (OUT_DIR / 'floor.json').write_text(json.dumps(floor), encoding='utf-8')


def _fmt(value, digits=0):
    return '-' if value is None else '{:.{}f}'.format(value, digits)


def report(labels):
    """Plain-text table of every results.json whose run label is in ``labels``."""
    floor_file = OUT_DIR / 'floor.json'
    floor = json.loads(floor_file.read_text(encoding='utf-8'))['p50'] if floor_file.is_file() else 0.0
    lines = ['capture latency in ms (send -> reader); generator + decode floor {:.0f} ms p50 (calibrate)'.format(floor),
             '{:<11} {:<4} {:<4} {:<22} {:<4} {:>6} {:>6} {:>6} {:>6} {:>7} {:>9} {:>5} {:>5} {:>5} {}'.format(
                 'label', 'tr', 'gop', 'scenario', 'act', 'p50', 'p95', 'max', 'drop', 'first_s',
                 'recover_s', 'bad', 'cpu%', 'stop', 'notes')]
    for run in sorted(OUT_DIR.glob('*/results.json')):
        label = run.parent.name.split('_')[0]
        if labels and label not in labels:
            continue
        for r in json.loads(run.read_text(encoding='utf-8')):
            rec = [x['back_to_now_s'] for x in r['recover']]
            recover = '-' if not rec else ('never' if None in rec else _fmt(max(rec), 1))
            notes = []
            if r.get('backend') == 'gstreamer':
                notes.append('gst/' + r.get('decoder', '?'))
            if not r['validated']:
                notes.append('not validated')
            if r['errors']:
                notes.append('worker error: ' + r['errors'][-1][:60].replace(chr(10), ' '))
            lines.append('{:<11} {:<4} {:<4} {:<22} {:<4} {:>6} {:>6} {:>6} {:>6} {:>7} {:>9} {:>5} {:>5} {:>5} {}'.format(
                label, r['transport'], _fmt(r['gop_s']), r['scenario'], r.get('actual_transport') or '?',
                _fmt(r['capture_ms']['p50']), _fmt(r['capture_ms']['p95']), _fmt(r['capture_ms']['max']),
                r.get('dropped', '-'), _fmt(r['first_frame_s'], 1), recover, r['corrupted_shown'],
                _fmt(r['cpu_pct_one_core']), _fmt(r['stop_ms']), '; '.join(notes)))

    text = chr(10).join(lines)
    print(text)
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('run', 'calibrate', 'report'))
    parser.add_argument('--transport', default='tcp', choices=('tcp', 'udp'))
    parser.add_argument('--scenarios', default=','.join(DEFAULT_SCENARIOS),
                        help='comma-separated, or "all" (adds jitter and bandwidth cap)')
    parser.add_argument('--gop', type=float, default=1.0, help='keyframe interval, seconds')
    parser.add_argument('--bframes', type=int, default=0, help='B-frames in the generated H.264 (0 = none)')
    parser.add_argument('--audio', action='store_true', help='add an AAC audio track, like many cameras')
    parser.add_argument('--algorithm', default='subsense')
    parser.add_argument('--backend', default='ffmpeg', choices=('ffmpeg', 'gstreamer'))
    parser.add_argument('--gst-decoder', default='auto', choices=('auto', 'hardware', 'software'))
    parser.add_argument('--label', default='baseline', help='run label; for report: comma-separated labels')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    if args.command == 'report':
        text = report(args.label.split(','))
        (OUT_DIR / 'report_{}.txt'.format(args.label.replace(',', '+'))).write_text(text + chr(10), encoding='utf-8')
        return
    run_dir = OUT_DIR / '{}_{}_gop{}'.format(args.label, args.transport, args.gop)
    run_dir.mkdir(parents=True, exist_ok=True)
    if args.command == 'calibrate':
        calibrate(run_dir)
        return
    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance() or QCoreApplication([])  # noqa: F841  (QThread needs an instance)
    names = list(SCENARIOS) if args.scenarios == 'all' else args.scenarios.split(',')
    results = []
    with Server(args.gop, run_dir, args.bframes, args.audio) as server:
        for name in names:
            LOG.info('scenario %s (%s, gop %s s)', name, args.transport, args.gop)
            result = run_scenario(name, args.transport, args.algorithm, server.send_times, server.link,
                                  {'capture_backend': args.backend, 'gst_decoder': args.gst_decoder})
            result['gop_s'] = args.gop
            result['backend'] = args.backend
            decoders = [m.rsplit(' · ', 1)[-1] for _, m in result['statuses'] if ' · GStreamer · ' in m]
            result['decoder'] = decoders[-1] if decoders else ('ffmpeg' if args.backend == 'ffmpeg' else '?')
            # media impairments reach the stream only when it really runs over the relayed TCP connection
            result['validated'] = not (result['actual_transport'] != 'tcp' and name in TCP_ONLY)
            results.append(result)
            LOG.info('%s', json.dumps({k: result[k] for k in ('actual_transport', 'capture_ms', 'corrupted_shown',
                                                               'out_of_order', 'recover',
                                                               'first_frame_s', 'cpu_pct_one_core', 'errors')}))
            time.sleep(2.0)
    path = run_dir / 'results.json'
    path.write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding='utf-8')
    LOG.info('written %s', path)


if __name__ == '__main__':
    main()
