"""What a video stream does on the wire and on screen, from the stream itself (S7 N0; the HUD uses it later).

Works with any camera: no ONVIF, no brand knowledge, only what the receiver sees.

- PacketStats: per compressed frame (arrival time, size, key flag, pts): bitrate, received fps, GOP (seconds
  and frames between key frames), the average key frame size in KB and in ~1400-byte RTP packets, B-frames
  (decode order differs from presentation order), and a delay estimate for a real camera: how much later
  than its best frame a frame arrives relative to its pts (arrival - pts, minus the window's minimum).
- FrameStats: per shown frame (time, measured delay or None, smeared or not): shown fps, freezes (a picture
  held longer than freeze_s), delay percentiles, smeared frames.
- LinkMeter: lost and received RTP packets and bytes with their times (S15 V4): the last 10 s for the plate on the
  picture, the totals for the video check.
- FfmpegLogCounters: a logging.Handler for PyAV's 'libav' loggers that turns FFmpeg's per-packet messages
  ('RTP: missed N packets', 'error while decoding MB ...', ...) into counters with a sequence number, so a
  reader can tell whether anything went wrong while it demuxed / decoded one frame, and keeps them off the
  console (one line per episode is the caller's job).
"""
import bisect
import logging
import re
import threading
from collections import deque

RTP_PAYLOAD_BYTES = 1400              # a camera's RTP packet payload, about (MTU 1500 - headers)
LINK_STALE_S = 2.0                    # no packet for this long: a loss or a bitrate would be an old number


def rtp_packets(size):
    """About how many RTP packets carried a compressed frame of ``size`` bytes."""
    return -(-int(size) // RTP_PAYLOAD_BYTES)


def loss_ratio(lost, received):
    total = lost + received
    return lost / total if total > 0 else None


def loss_text(loss):
    """Whole per cent; something lost is never '0 %'."""
    percent = loss * 100.0
    return '<1 %' if 0 < percent < 1 else '{:.0f} %'.format(percent)


def percentile(values, q):
    """The q-th percentile (0..100) of `values` (nearest rank on the sorted list), or None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = min(len(ordered) - 1, max(0, int(round(q / 100.0 * (len(ordered) - 1)))))
    return ordered[rank]


class PacketStats:
    def __init__(self, window_s=10.0, delay_baseline_s=60.0):
        self.window_s = float(window_s)
        self.delay_baseline_s = float(delay_baseline_s)
        self._packets = deque()            # (arrival_s, size, key, pts_s, dts_s)
        self._offsets = deque()            # (arrival_s, arrival - pts) for the delay baseline
        self.total_packets = 0
        self.total_bytes = 0
        self.keyframes = 0
        self.reordered_pts = 0              # frames whose pts is below the previous one's (B-frames)
        self._last_pts = None
        self.key_sizes = deque(maxlen=50)
        self.key_times = deque(maxlen=50)
        # S7 V6: the reader thread adds while the UI thread reads the HUD's kbit/s
        self._lock = threading.Lock()

    def add(self, arrival_s, size, key, pts_s=None, dts_s=None):
        with self._lock:
            self._add(arrival_s, size, key, pts_s, dts_s)

    def _add(self, arrival_s, size, key, pts_s=None, dts_s=None):
        self._packets.append((arrival_s, int(size), bool(key), pts_s, dts_s))
        self.total_packets += 1
        self.total_bytes += int(size)
        if key:
            self.keyframes += 1
            self.key_sizes.append(int(size))
            self.key_times.append(arrival_s if pts_s is None else pts_s)
        if pts_s is not None:
            if self._last_pts is not None and pts_s < self._last_pts:
                self.reordered_pts += 1
            self._last_pts = pts_s
            self._offsets.append((arrival_s, arrival_s - pts_s))
        while self._packets and self._packets[0][0] < arrival_s - self.window_s:
            self._packets.popleft()
        while self._offsets and self._offsets[0][0] < arrival_s - self.delay_baseline_s:
            self._offsets.popleft()

    def delay_estimate_ms(self):
        """How much later than the best frame of the last delay_baseline_s the newest frame arrived (ms):
        an estimate of the extra delay for a camera without a burnt-in clock; None without pts."""
        if not self._offsets:
            return None
        newest = self._offsets[-1][1]
        return max(0.0, (newest - min(offset for _t, offset in self._offsets)) * 1000.0)

    def snapshot(self):
        with self._lock:
            return self._snapshot()

    def _snapshot(self):
        packets = list(self._packets)
        out = {'packets': self.total_packets, 'bytes': self.total_bytes, 'keyframes': self.keyframes,
               'b_frames': self.reordered_pts > 0}
        if len(packets) >= 2:
            span = packets[-1][0] - packets[0][0]
            if span > 0:
                # n frames cover n frame intervals: the span between the first and the last plus one interval
                covered = span * len(packets) / (len(packets) - 1)
                out['bitrate_kbps'] = sum(p[1] for p in packets) * 8.0 / covered / 1000.0
                out['fps_in'] = (len(packets) - 1) / span
        if len(self.key_times) >= 2:
            gaps = [b - a for a, b in zip(list(self.key_times)[:-1], list(self.key_times)[1:]) if b > a]
            if gaps:
                out['gop_s'] = sorted(gaps)[len(gaps) // 2]
                if out.get('fps_in'):
                    out['gop_frames'] = int(round(out['gop_s'] * out['fps_in']))
        if self.key_sizes:
            mean = sum(self.key_sizes) / len(self.key_sizes)
            out['iframe_kb'] = mean / 1024.0
            out['iframe_packets'] = int(-(-mean // RTP_PAYLOAD_BYTES))
        estimate = self.delay_estimate_ms()
        if estimate is not None:
            out['delay_estimate_ms'] = estimate
        return out


class LinkMeter:
    """Lost and received RTP packets and bytes: a window with times and the totals. One thread adds, others read."""

    def __init__(self, window_s=10.0):
        self.window_s = float(window_s)
        self._lock = threading.Lock()
        self._entries = deque()               # (time, received, lost, bytes)
        self._last_at = None                  # the last time anything arrived
        self._totals = {'received': 0, 'lost': 0, 'bytes': 0}

    def add(self, now, received=0, lost=0, size=0):
        with self._lock:
            self._entries.append((now, received, lost, size))
            if received or size:
                self._last_at = now
            for key, value in (('received', received), ('lost', lost), ('bytes', size)):
                self._totals[key] += value
            self._forget(now)

    def _forget(self, now):
        while self._entries and self._entries[0][0] < now - self.window_s:
            self._entries.popleft()

    def window(self, now):
        """{'lost', 'received', 'loss' (0..1 or None), 'kbps'} of the last window; None when nothing arrived for
        LINK_STALE_S."""
        with self._lock:
            self._forget(now)
            if self._last_at is None or now - self._last_at >= LINK_STALE_S:
                return None
            entries = list(self._entries)
        received, lost, size = (sum(entry[i] for entry in entries) for i in (1, 2, 3))
        out = {'received': received, 'lost': lost, 'loss': loss_ratio(lost, received), 'kbps': None}
        span = entries[-1][0] - entries[0][0] if entries else 0.0
        if span > 0:                          # n frames cover n frame intervals
            out['kbps'] = size * 8.0 / (span * len(entries) / (len(entries) - 1)) / 1000.0
        return out

    def totals(self):
        with self._lock:
            return dict(self._totals)


class FrameStats:
    def __init__(self, freeze_s=0.5):
        self.freeze_s = float(freeze_s)
        self.frames = 0
        self.smeared = 0
        self.coded = 0                     # frames whose burnt-in clock was read
        self.delays_ms = []
        self.freezes = []                  # durations, s
        self._last = None
        self.first = None

    def add(self, t, delay=None, smeared=False):
        if self.first is None:
            self.first = t
        if self._last is not None and t - self._last > self.freeze_s:
            self.freezes.append(t - self._last)
        self._last = t
        self.frames += 1
        if smeared:
            self.smeared += 1
        if delay is not None:
            self.coded += 1
            self.delays_ms.append(float(delay))

    def close(self, t):
        """Count a freeze still going on at the end of the run (`t`)."""
        if self._last is not None and t - self._last > self.freeze_s:
            self.freezes.append(t - self._last)
            self._last = t

    def snapshot(self):
        span = (self._last - self.first) if self.frames >= 2 else 0.0
        out = {'frames': self.frames, 'smeared': self.smeared, 'coded': self.coded,
               'freezes': len(self.freezes), 'frozen_s': sum(self.freezes),
               'longest_freeze_s': max(self.freezes) if self.freezes else 0.0}
        if span > 0:
            out['fps_shown'] = (self.frames - 1) / span
        for q in (50, 95, 99):
            value = percentile(self.delays_ms, q)
            if value is not None:
                out['delay_p{}_ms'.format(q)] = value
        if self.delays_ms:
            out['delay_max_ms'] = max(self.delays_ms)
        return out


# -- FFmpeg log lines -----------------------------------------------------------------------------------------
_MISSED = re.compile(r'RTP: missed (\d+) packets')
_DECODE_ERRORS = ('error while decoding', 'concealing', 'unavailable for requested', 'slice overlaps',
                  'invalid nal', 'decode_slice_header error', 'no frame!', 'corrupted macroblock',
                  'missing reference', 'reference picture missing', 'non-existing pps', 'illegal short term',
                  'co located pocs unavailable', 'mmco: unref short failure', 'out of range intra chroma',
                  'cabac decode of qscale diff failed', 'negative number of zero coeffs', 'dc, ac, mv errors',
                  'could not find ref with poc', 'error constructing the frame rps', 'skipping invalid undecodable')


def classify_ffmpeg_message(message):
    """(kind, count) for one FFmpeg log message: kind 'rtp_missed' (count = packets), 'rtp_late',
    'max_delay', 'decode_error', 'timeout', or (None, 0) for anything else."""
    text = str(message)
    match = _MISSED.search(text)
    if match:
        return 'rtp_missed', int(match.group(1))
    lowered = text.lower()
    if 'dropping old packet' in lowered:
        return 'rtp_late', 1
    if 'max delay reached' in lowered:
        return 'max_delay', 1
    if any(marker in lowered for marker in _DECODE_ERRORS):
        return 'decode_error', 1
    if 'timeout' in lowered or 'timed out' in lowered:
        return 'timeout', 1
    return None, 0


class FfmpegLogCounters(logging.Handler):
    """Counts FFmpeg messages by kind; `sequence` grows with every counted message."""

    KINDS = ('rtp_missed', 'rtp_late', 'max_delay', 'decode_error', 'timeout')

    def __init__(self, keep=50):
        super().__init__(level=logging.DEBUG)
        self._lock_counts = threading.Lock()
        self.counts = dict.fromkeys(self.KINDS, 0)
        self.events = dict.fromkeys(self.KINDS, 0)     # messages, not packets
        self.sequence = 0
        self.other = 0
        self.recent = deque(maxlen=keep)                # (kind or None, logger name, message)
        self._damage_seq = []                           # sequence numbers of damage (missed / decode errors)

    def emit(self, record):
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            message = str(record.msg)
        kind, count = classify_ffmpeg_message(message)
        with self._lock_counts:
            self.recent.append((kind, record.name, message.strip()))
            if kind is None:
                self.other += 1
                return
            self.counts[kind] += count
            self.events[kind] += 1
            self.sequence += 1
            if kind in ('rtp_missed', 'decode_error', 'rtp_late'):
                self._damage_seq.append(self.sequence)

    def damage_since(self, sequence):
        """True when a lost packet, a late packet or a decode error was counted after `sequence`."""
        with self._lock_counts:
            index = bisect.bisect_right(self._damage_seq, sequence)
            return index < len(self._damage_seq)

    def snapshot(self):
        with self._lock_counts:
            return dict(self.counts, events=dict(self.events), sequence=self.sequence, other=self.other)


def hear_every_message():
    """PyAV gives equal messages in a row as one '(repeated N more times)': losses of the same size were counted once
    (S15 V4: 6 lost packets instead of 18)."""
    import av.logging as av_logging
    av_logging.set_skip_repeated(False)


def install_ffmpeg_log_counters(av_module=None, level=None):
    """A FfmpegLogCounters on PyAV's 'libav' logger (propagation off: nothing on the console) with FFmpeg's
    level raised to WARNING so the per-packet messages are produced, each of them (hear_every_message). Returns the
    handler."""
    if av_module is None:
        import av as av_module                  # noqa: N813
    import av.logging as av_logging
    counters = FfmpegLogCounters()
    av_logging.set_level(av_logging.WARNING if level is None else level)
    hear_every_message()
    logger = logging.getLogger('libav')
    logger.addHandler(counters)
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return counters
