"""RTSP capture through PyAV that never hands out a smeared frame (S7 V2).

Why not OpenCV's FFmpeg capture: it decodes through every lost packet and returns the concealed (smeared)
frames as good ones; FFmpeg's own AV_FRAME_FLAG_CORRUPT stays off on them (measured: 403 frames with 160 decode
errors and 118 lost RTP packets, all flagged clean), and its log goes to the console, not to the caller. PyAV
gives the packets, the key-frame flags and FFmpeg's messages (on the thread that demuxes / decodes them), so:

- a reader thread demuxes and decodes; FFmpeg's messages of that thread ('RTP: missed N packets', 'error while
  decoding MB ...', late packets) are counted by video_stats.FfmpegLogCounters through LogRouter, never printed;
- after any such damage the capture holds back every frame until a key frame decodes with no new damage:
  grab() reports nothing new and state() says 'loss' («втрата пакетів · чекаю ключовий кадр»); the caller keeps
  showing the last good frame. The detector never gets a damaged frame either;
- grab() waits at most read_timeout_ms for a new clean frame (the caller's loop never blocks for seconds);
- silence (no packet) does not close the connection: UDP packets may resume. Only after silence_timeout_ms with
  no data at all does PyAV's I/O timeout end the session (state 'dead', `error` says why), and the caller
  reopens. state() is 'no_signal' while packets are missing for more than NO_SIGNAL_S;
- the UDP receive buffer, FFmpeg's RTP reorder queue and its max wait are parameters (params.py).

Interface as cv2.VideoCapture where the app uses it: isOpened, grab, retrieve, get(CAP_PROP_FPS /
CAP_PROP_POS_MSEC / CAP_PROP_FRAME_WIDTH / CAP_PROP_FRAME_HEIGHT), set (no-op), release; plus state(),
packet_age_s(), stall_reason(), stats() and the error text of a dead session.
"""
import collections
import logging
import os
import re
import threading
import time

import cv2

from video_stats import FfmpegLogCounters, PacketStats

LOG = logging.getLogger('app.pyav')
RELEASE_JOIN_S = 2.0                  # release() waits this long for the reader (it never closes under it)
NO_SIGNAL_S = 1.0                     # no packet for this long: state 'no_signal'
PTS_JUMP_BACK_S = 1.0                 # a PTS step back this large: the camera clock restarted
LAG_FLOOR_DRIFT_PER_S = 0.010         # the lag floor may creep up this fast (camera / PC clock drift)
DEBUG_ENV = 'FRAMEGUARD_FFMPEG_LOG'   # =1: FFmpeg's messages also go to the 'ffmpeg' logger (DEBUG)

STATE_OK = 'ok'
STATE_LOSS = 'loss'
STATE_NO_SIGNAL = 'no_signal'
STATE_CATCHUP = 'catchup'
STATE_DEAD = 'dead'
STATE_TEXT = {
    STATE_OK: '',
    STATE_LOSS: 'втрата пакетів · чекаю ключовий кадр',
    STATE_NO_SIGNAL: 'немає сигналу {:.0f} с',
    STATE_CATCHUP: 'наздоганяю',
    STATE_DEAD: 'з’єднання втрачено',
}
LOSS_SHOWN_TEXT = 'втрата пакетів'


class PyAvOpenError(RuntimeError):
    """The open failed; the text is FFmpeg's (for app.rtsp_connection_error)."""


class LogRouter(logging.Handler):
    """One handler on PyAV's 'libav' logger: a record goes to the counters registered for the thread that logged
    it (FFmpeg logs synchronously on the demuxing / decoding thread), else to `unrouted`."""

    _instance = None
    _instance_lock = threading.Lock()

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self._sinks = {}
        self._sinks_lock = threading.Lock()
        self.unrouted = FfmpegLogCounters()
        self.debug = os.environ.get(DEBUG_ENV, '').strip().lower() in ('1', 'true', 'yes', 'on')

    @classmethod
    def install(cls):
        with cls._instance_lock:
            if cls._instance is None:
                import av.logging as av_logging
                router = cls()
                av_logging.set_level(av_logging.WARNING)
                logger = logging.getLogger('libav')
                logger.addHandler(router)
                logger.propagate = False          # never on the console (DEBUG_ENV: the 'ffmpeg' logger)
                logger.setLevel(logging.DEBUG)
                cls._instance = router
            return cls._instance

    def register(self, thread_ident, sink):
        with self._sinks_lock:
            self._sinks[thread_ident] = sink

    def unregister(self, thread_ident):
        with self._sinks_lock:
            self._sinks.pop(thread_ident, None)

    def emit(self, record):
        with self._sinks_lock:
            sink = self._sinks.get(record.thread)
        (sink or self.unrouted).emit(record)
        if self.debug:
            logging.getLogger('ffmpeg').debug('%s: %s', record.name, record.getMessage().strip())


def srt_url(url, latency_ms):
    """S7 V7: an srt:// URL with FFmpeg's latency (microseconds) and caller mode, unless the URL sets them.

    The URL's own text stays as typed (a streamid '#!::r=cam,m=request' or a passphrase must not be re-encoded);
    only missing keys are appended. A URL latency below 10000 is taken as milliseconds (MediaMTX's and most
    guides' unit; 10 ms in FFmpeg's microseconds would be useless) and converted."""
    keys = {}
    _head, sep, query = url.partition('?')
    for pair in query.split('&') if sep else ():
        key, _eq, value = pair.partition('=')
        keys.setdefault(key.lower(), value)
    if 'latency' in keys:
        value = keys['latency']
        if value.isdigit() and int(value) < 10000:
            url = re.sub(r'([?&])latency={}(?=&|$)'.format(value), r'\g<1>latency={}'.format(int(value) * 1000),
                         url, count=1, flags=re.IGNORECASE)
    extra = []
    if 'latency' not in keys:
        extra.append('latency={}'.format(int(latency_ms) * 1000))
    if 'mode' not in keys:
        extra.append('mode=caller')
    if not extra:
        return url
    return url + ('&' if sep else '?') + '&'.join(extra)


def ffmpeg_options(transport, udp_buffer_kb=4096, reorder_queue=64, max_delay_ms=100):
    """The demuxer options: the transport strictly as chosen; a big UDP buffer (a key frame burst must not
    overflow the OS buffer: those losses are ours, not the network's); FFmpeg's RTP reorder queue and its
    longest wait for a missing packet (a late packet beyond it counts as lost); no input buffering."""
    if transport == 'srt':                # S7 V7: SRT does its own loss recovery and latency
        return {'fflags': 'nobuffer', 'flags': 'low_delay', 'probesize': '500000', 'analyzeduration': '1000000'}
    # S12 R1: little probing. The camera's SDP carries the codec parameters; probing reads stream bytes for them
    # (at 130 ms RTT, weak camera: 500 kB / 1 s -> open 1.92 s, first frame 2.35 s; 4 kB / 0.5 s -> 0.85 s, 1.35 s)
    options = {
        'rtsp_transport': transport,
        'fflags': 'nobuffer',
        'flags': 'low_delay',
        'probesize': '4096',
        'analyzeduration': '500000',
        'max_delay': str(int(max(0, max_delay_ms)) * 1000),
        'reorder_queue_size': str(int(max(0, reorder_queue))),
    }
    if transport == 'udp':
        options['buffer_size'] = str(int(max(64, udp_buffer_kb)) * 1024)
    return options


GOP_WINDOW = 5                        # S12 U1: key frames in the medians of GOP length and key-frame packets
RTP_PAYLOAD_BYTES = 1400              # [ПРИПУЩЕННЯ] video bytes in one RTP packet (MTU 1500 minus headers)
GAP_FACTOR = 1.5                      # S7 V7: a frame step this many times the usual one means a missing frame
GAP_WINDOW = 50                       # frame steps in the median
GAP_MIN_STEPS = 10                    # no gap rule before this many steps (the usual step is not known yet)


class PyAvRtspCapture:
    def __init__(self, url, transport='tcp', open_timeout_ms=5000, read_timeout_ms=200, silence_timeout_ms=10000,
                 udp_buffer_kb=4096, reorder_queue=64, max_delay_ms=100, opener=None, clock=time.perf_counter,
                 latency_guard_ms=0, catchup_timeout_ms=5000, gap_hold=True, hide_ruined=False):
        self.url = url
        self.transport = transport
        self.read_timeout_s = max(0.01, read_timeout_ms / 1000.0)
        self.silence_timeout_s = max(0.5, silence_timeout_ms / 1000.0)
        self._clock = clock
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._frame = None                # the newest clean av.VideoFrame (or ndarray from a fake), not yet taken
        self._frame_pts_ms = 0.0
        self._sequence = 0
        self._taken = 0
        self._retrieved = None
        self._retrieved_pts_ms = 0.0
        self._state = STATE_OK
        self._waiting_since = None        # damage seen: no clean key frame yet since then
        self._need_key = True             # a new session: nothing before its first clean key frame (no reference)
        # S12 U1: on UDP the picture keeps moving: damaged frames are shown (marked, never analysed); with
        # hide_ruined only a frame known to be ruined as a whole (no usable key frame behind it) is held back
        self.show_damage = transport == 'udp'
        self.hide_ruined = bool(hide_ruined) and self.show_damage
        self.frame_sink = None            # bench only: (frame, hidden) of every UDP frame after a loss (video_link_check)
        self._ruined = False              # the key frame behind the current frames is missing or mostly lost
        self._retrieved_damaged = False
        self._frame_damaged = False
        self._missed_seen = 0             # RTP packets missed (FFmpeg's count) up to the previous packet
        self._missed_since_key = 0
        self._frames_since_key = None
        self._gops = collections.deque(maxlen=GOP_WINDOW)          # frames between key frames
        self._key_packets = collections.deque(maxlen=GOP_WINDOW)   # RTP packets of a whole key frame
        self._last_packet_at = clock()
        self.error = None
        self.counters = FfmpegLogCounters()
        self.packets = PacketStats(window_s=10.0)
        self._released = False
        # S7 V4, TCP only: a backlog (packets arriving more than latency_guard_ms behind their PTS) is skipped
        # up to the newest key frame instead of being decoded and shown late; 0 = off
        self.latency_guard_s = max(0.0, latency_guard_ms / 1000.0) if transport == 'tcp' else 0.0
        self._lag_floor = None            # min(arrival - pts) of this session: the network + decode floor
        self._lag_floor_at = None
        self._catching_up = False
        self._catchup_since = None
        self.catchup_timeout_s = catchup_timeout_ms / 1000.0
        self._last_pts = None
        self.lag_s = None
        # S7 V7: a missing frame (a relay such as the SRT gateway drops frames whole) is damage: hold until a key
        self.gap_hold = bool(gap_hold)
        self._frame_pts = None            # the previous decoded frame's PTS (display order)
        self._frame_steps = collections.deque(maxlen=GAP_WINDOW)
        self._stats = {'pts_gaps': 0, 'corrupt_frames': 0,
                       'demuxed': 0, 'skipped': 0, 'catchups': 0, 'decoded': 0, 'delivered': 0, 'held_back': 0, 'episodes': 0, 'wait_s': [],
                       'decode_exceptions': 0, 'shown_damaged': 0, 'hidden_ruined': 0, 'ruined_keys': 0,
                       'missing_keys': 0}
        self.router = LogRouter.install()
        opener = opener or self._open_av
        options = ffmpeg_options(transport, udp_buffer_kb, reorder_queue, max_delay_ms)
        try:
            self._container = opener(url, options, open_timeout_ms / 1000.0, self.silence_timeout_s)
        except Exception as exc:          # PyAV raises its own FFmpegError subclasses, OSError, TimeoutError
            raise PyAvOpenError(str(exc)) from exc
        self._last_packet_at = clock()    # the open may take seconds on a weak link: silence counts from here
        stream = self._container.streams.video[0]
        self._stream = stream
        self._time_base = float(stream.time_base) if stream.time_base else None
        rate = stream.average_rate or getattr(stream, 'guessed_rate', None)
        self.fps = float(rate) if rate else 0.0
        ctx = stream.codec_context
        sar = getattr(stream, 'sample_aspect_ratio', None) or getattr(ctx, 'sample_aspect_ratio', None)
        self._sar = sar or 1
        self.width, self.height = int(ctx.width or 0), int(ctx.height or 0)
        self.codec = ctx.name
        self._thread = threading.Thread(target=self._run, name='pyav-capture', daemon=True)
        self._thread.start()

    @staticmethod
    def _open_av(url, options, open_timeout_s, read_timeout_s):
        import av
        container = av.open(url, options=options, timeout=(open_timeout_s, read_timeout_s))
        stream = container.streams.video[0]
        # one decoding thread: FFmpeg logs a slice's decode errors on the thread that decodes it, and the damage
        # check routes messages by thread (slice workers would make them 'unrouted'); frame threading would also
        # hold frames back. One thread decodes 1080p H.264 within a frame period (as the OpenCV path, S5)
        stream.codec_context.thread_count = 1
        return container

    # -- the reader thread ------------------------------------------------------------------------------------
    def _run(self):
        ident = threading.get_ident()
        if self.router is not None:
            self.router.register(ident, self.counters)
        mark = self.counters.sequence
        try:
            for packet in self._container.demux(self._stream):
                if self._stop.is_set():
                    break
                now = self._clock()
                self._last_packet_at = now
                self._stats['demuxed'] += 1
                pts_s = packet.pts * self._time_base if packet.pts is not None and self._time_base else None
                if packet.size:
                    self.packets.add(now, packet.size, packet.is_keyframe, pts_s)
                if self._skip_for_catch_up(now, pts_s, packet.is_keyframe):
                    self._stats['skipped'] += 1
                    mark = self.counters.sequence
                    continue
                if self.show_damage:
                    self._key_facts(packet)
                try:
                    frames = packet.decode()
                except Exception as exc:    # an FFmpegError on a damaged packet: damage like a logged error
                    self._stats['decode_exceptions'] += 1
                    frames = []
                    self._damage(now, 'decode: {}'.format(exc))
                damaged = self.counters.damage_since(mark) or bool(getattr(packet, 'is_corrupt', False))
                mark = self.counters.sequence
                if damaged:
                    self._damage(now)
                for frame in frames:
                    self._stats['decoded'] += 1
                    if getattr(frame, 'is_corrupt', False) or getattr(frame, 'decode_error_flags', 0):
                        # S7 V7: FFmpeg concealed errors in this frame; a relay (MediaMTX from SRT) can hand on a
                        # damaged stream in intact RTP, so neither RTP loss nor a log line shows it
                        self._stats['corrupt_frames'] += 1
                        self._damage(now, 'decoder marked the frame corrupt')
                        damaged = True
                    # the frame's own key flag: with B-frames the frame out is not the packet in
                    if self._frame_gap(frame.pts, getattr(frame, 'key_frame', packet.is_keyframe)):
                        self._stats['pts_gaps'] += 1
                        self._damage(now, 'a frame is missing (PTS gap)')
                        damaged = True
                    if self._waiting_since is not None or self._need_key or self._ruined:
                        if packet.is_keyframe and not damaged:
                            self._need_key = False
                            self._ruined = False
                            if self._waiting_since is not None:
                                self._recovered(now)
                        elif self.show_damage:
                            # S12 U1: shown as it is, marked damaged; hidden only when ruined as a whole
                            hide = self.hide_ruined and (self._need_key or self._ruined)
                            if self.frame_sink is not None:
                                self.frame_sink(frame, hide)
                            if hide:
                                self._stats['hidden_ruined'] += 1
                                continue
                            self._stats['shown_damaged'] += 1
                            self._deliver(frame, damaged=True)
                            continue
                        else:
                            self._stats['held_back'] += 1
                            continue
                    self._deliver(frame, damaged=damaged)
            if not self._stop.is_set():
                self._end('потік закінчився (сервер закрив сесію)')
        except Exception as exc:          # PyAV: TimeoutError (silence), ConnectionError, FFmpegError ...
            if not self._stop.is_set():
                self._end(str(exc) or type(exc).__name__)
        finally:
            if self.router is not None:
                self.router.unregister(ident)
            container, self._container = self._container, None
            if container is not None:
                try:
                    container.close()       # on the reader thread, after demux returned
                except Exception as exc:    # PyAV raises its own errors on a broken session: log, nothing to do
                    LOG.debug('pyav close: %s', exc)

    def _frame_gap(self, pts, keyframe):
        """S7 V7: True when a non-key frame comes more than GAP_FACTOR usual frame steps after the previous one:
        a frame it may reference is missing. The usual step is the median of the last GAP_WINDOW steps."""
        if not self.gap_hold or pts is None:
            return False
        previous, self._frame_pts = self._frame_pts, pts
        if previous is None:
            return False
        step = pts - previous
        if step <= 0:                         # a restarted clock or a repeated PTS: measure afresh
            self._frame_steps.clear()
            return False
        usual = None
        if len(self._frame_steps) >= GAP_MIN_STEPS:
            usual = sorted(self._frame_steps)[len(self._frame_steps) // 2]
        self._frame_steps.append(step)
        return usual is not None and not keyframe and step > GAP_FACTOR * usual

    def _skip_for_catch_up(self, now, pts_s, keyframe):
        """TCP: True for a packet to drop unseen. Behind by more than the guard: drop everything up to a key
        frame that is itself within the guard (a key frame needs no earlier frame, so nothing smears)."""
        if pts_s is None:
            return False
        if self._last_pts is not None and pts_s < self._last_pts - PTS_JUMP_BACK_S:
            self._lag_floor = None            # the camera restarted its clock: measure the floor afresh
            if self._catching_up:
                self._end_catch_up()
        self._last_pts = pts_s
        offset = now - pts_s
        if self._lag_floor is None or offset < self._lag_floor:
            self._lag_floor, self._lag_floor_at = offset, now
        else:                                  # follow slow clock drift (10 ms/s) without hiding a backlog
            self._lag_floor = min(offset, self._lag_floor + LAG_FLOOR_DRIFT_PER_S * (now - self._lag_floor_at))
            self._lag_floor_at = now
        self.lag_s = offset - self._lag_floor
        if self.latency_guard_s <= 0:
            return False
        behind = self.lag_s > self.latency_guard_s
        if not self._catching_up:
            if not behind:
                return False
            self._catching_up = True
            self._catchup_since = now
            self._stats['catchups'] += 1
            self._flush_decoder()           # frames it still holds are older than the backlog
            with self._cond:
                if self._state == STATE_OK:
                    self._state = STATE_CATCHUP
            LOG.debug('pyav: %.0f ms behind, skipping to the newest key frame', self.lag_s * 1000)
        if keyframe and not behind:
            # a key frame may be a recovery point, not an IDR: frames that reference skipped ones make the
            # decoder log errors, and the damage path holds them back like after a loss
            self._end_catch_up()
            self._need_key = False
            return False
        return True

    def _end_catch_up(self):
        self._catching_up = False
        self._catchup_since = None
        with self._cond:
            if self._state == STATE_CATCHUP:
                self._state = STATE_OK

    def _flush_decoder(self):
        try:
            self._stream.codec_context.flush_buffers()
        except (AttributeError, ValueError, OSError) as exc:     # a fake stream or a closed codec
            LOG.debug('pyav: decoder flush failed: %s', exc)

    def catching_up_s(self, now=None):
        since = self._catchup_since
        return 0.0 if since is None else max(0.0, (self._clock() if now is None else now) - since)

    def _damage(self, now, why=None):
        if self._waiting_since is None:
            self._waiting_since = now
            self._stats['episodes'] += 1
            with self._cond:
                self._state = STATE_LOSS
        if why:
            LOG.debug('pyav damage: %s', why)

    def _recovered(self, now):
        waited = now - self._waiting_since
        self._stats['wait_s'].append(waited)
        self._waiting_since = None
        snapshot = self.counters.snapshot()
        episodes = self._stats['episodes']
        level = logging.INFO if episodes in (1, 10) or episodes % 100 == 0 else logging.DEBUG   # rate-limited
        LOG.log(level, 'video: packet loss episode %d over after %.2f s (RTP lost %d, decode errors %d so far)',
                episodes, waited, snapshot['rtp_missed'], snapshot['decode_error'])
        with self._cond:
            self._state = STATE_OK

    def _key_facts(self, packet):
        """S12 U1, UDP: what the packets say about the key frame behind the coming frames. Ruined (until the next
        whole key frame) when a key frame lost more RTP packets than arrived, or when the key frame is overdue
        (more than a GOP + 2 frames since the last one) and at least half a key frame's packets went missing
        meanwhile. Packet counts only, never the picture: a plain wall or a turn cannot trigger it."""
        missed_total = self.counters.counts.get('rtp_missed', 0)
        missed, self._missed_seen = max(0, missed_total - self._missed_seen), missed_total
        if packet.is_keyframe:
            if self._frames_since_key is not None:
                self._gops.append(self._frames_since_key)
            received = max(1, -(-int(packet.size or 0) // RTP_PAYLOAD_BYTES))
            if missed > received:
                self._ruined = True
                self._stats['ruined_keys'] += 1
            elif missed == 0:
                self._key_packets.append(received)
            self._frames_since_key = 0
            self._missed_since_key = 0
            return
        if self._frames_since_key is None:
            return
        self._frames_since_key += 1
        self._missed_since_key += missed
        if self._ruined or len(self._gops) < 2 or not self._key_packets:
            return
        gop = sorted(self._gops)[len(self._gops) // 2]
        key = sorted(self._key_packets)[len(self._key_packets) // 2]
        if self._frames_since_key > gop + 2 and self._missed_since_key * 2 >= key:
            self._ruined = True
            self._stats['missing_keys'] += 1

    def frame_damaged(self):
        """S12 U1: the frame last retrieved is known to be damaged (shown, not for the detector)."""
        return self._retrieved_damaged

    def _deliver(self, frame, damaged=False):
        pts = getattr(frame, 'pts', None)
        pts_ms = pts * self._time_base * 1000.0 if pts is not None and self._time_base else 0.0
        with self._cond:
            self._frame = frame
            self._frame_damaged = bool(damaged)
            self._frame_pts_ms = pts_ms
            self._sequence += 1
            self._stats['delivered'] += 1
            self._cond.notify_all()

    def _end(self, text):
        self.error = text
        LOG.info('video: RTSP session ended: %s', text)
        with self._cond:
            self._state = STATE_DEAD
            self._cond.notify_all()

    # -- the capture interface ------------------------------------------------------------------------------
    def isOpened(self):
        return self._container is not None and not self._released

    def grab(self):
        """True when a new clean frame is there; waits at most read_timeout_ms for one."""
        deadline = time.perf_counter() + self.read_timeout_s      # real time: the injected clock may stand still
        with self._cond:
            while self._sequence <= self._taken and self._state != STATE_DEAD and not self._stop.is_set():
                left = deadline - time.perf_counter()
                if left <= 0:
                    return False
                self._cond.wait(left)
            if self._sequence <= self._taken:
                return False
            self._taken = self._sequence
            self._retrieved, self._retrieved_pts_ms = self._frame, self._frame_pts_ms
            self._retrieved_damaged = self._frame_damaged
            self._frame = None
            return True

    def retrieve(self):
        frame = self._retrieved
        if frame is None:
            return False, None
        self._retrieved = None
        image = frame.to_ndarray(format='bgr24') if hasattr(frame, 'to_ndarray') else frame
        return True, image

    def read(self):
        if not self.grab():
            return False, None
        return self.retrieve()

    def get(self, prop):
        if prop == cv2.CAP_PROP_SAR_NUM:
            return self._sar.numerator
        if prop == cv2.CAP_PROP_SAR_DEN:
            return self._sar.denominator
        if prop == cv2.CAP_PROP_FPS:
            return self.fps
        if prop == cv2.CAP_PROP_POS_MSEC:
            return self._retrieved_pts_ms
        if prop == cv2.CAP_PROP_FRAME_WIDTH:
            return float(self.width)
        if prop == cv2.CAP_PROP_FRAME_HEIGHT:
            return float(self.height)
        return 0.0

    def set(self, _prop, _value):
        return False

    def packet_age_s(self, now=None):
        return max(0.0, (self._clock() if now is None else now) - self._last_packet_at)

    def state(self, now=None):
        """(state, text) for the overlay / HUD: ok, loss, no_signal, dead."""
        age = self.packet_age_s(now)
        with self._cond:
            state = self._state
        if state != STATE_DEAD and age >= NO_SIGNAL_S:
            return STATE_NO_SIGNAL, STATE_TEXT[STATE_NO_SIGNAL].format(age)
        if state == STATE_LOSS and self.show_damage:
            return state, LOSS_SHOWN_TEXT        # S12 U1: the picture moves on, damage and all
        return state, STATE_TEXT[state]

    def stall_reason(self):
        """'dead' when the session ended (the caller reopens), else None: silence alone is not a reason here,
        PyAV ends the session after silence_timeout_ms itself."""
        with self._cond:
            if self._state == STATE_DEAD:
                return 'dead'
        if self.catching_up_s() >= self.catchup_timeout_s > 0:
            return 'catchup'                 # S7 V4: could not catch up in time: a fresh session will
        return None

    def stats(self):
        out = dict(self._stats)
        waits = out.pop('wait_s')
        out['recoveries'] = len(waits)
        out['wait_mean_s'] = sum(waits) / len(waits) if waits else 0.0
        out['wait_max_s'] = max(waits) if waits else 0.0
        out.update({'ffmpeg': self.counters.snapshot(), 'packets': self.packets.snapshot()})
        return out

    def release(self):
        """Stop the reader; the reader closes the container itself when its demux returns (closing it from here
        while demux runs would free it under FFmpeg). A blocked demux returns within the I/O timeout."""
        self._stop.set()
        self._released = True
        with self._cond:
            self._cond.notify_all()
        if threading.current_thread() is not self._thread:
            self._thread.join(RELEASE_JOIN_S)
            if self._thread.is_alive():
                LOG.info('pyav: reader still in a blocking read; it closes the session when the read returns')
