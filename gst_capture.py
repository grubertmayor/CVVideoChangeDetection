"""RTSP capture through GStreamer (PyGObject + appsink), same contract as cv2.VideoCapture.

``LatestFrameReader`` needs a capture backend with this small interface:

    isOpened() -> bool
    grab() -> bool                 wait for the next frame (bounded by the stall timeout)
    retrieve() -> (bool, ndarray)  BGR uint8, native resolution, a new array per frame
    get(cv2.CAP_PROP_*) -> float   FPS / width / height (0.0 when unknown)
    set(prop, value) -> bool
    release()

cv2.VideoCapture (FFmpeg) already has it; GstRtspCapture provides it for GStreamer:

    rtspsrc (protocols from the GUI, latency, drop-on-latency, no retransmission,
             no NTP sync, timeouts)
      -> rtph264depay ! h264parse  |  rtph265depay ! h265parse   (by the RTP caps)
      -> decoder (auto = software | hardware | software; avdec_* with output-corrupt=false; build_decoder_chain)
      -> queue leaky=downstream max-size-buffers=1  (a slow conversion drops, never queues)
      -> [d3d11 decoders: d3d11convert -> BGRA -> d3d11download]
      -> videoconvert (passthrough for the formats below) -> video/x-raw,format={I420,NV12,BGRA,BGRx,BGR}
      -> appsink; retrieve() converts to BGR with OpenCV (S7 V5: videoconvert's YUV->BGR took 55 ms (I420)
         and 134 ms (NV12) per 1080p frame on one thread, OpenCV 2.6 ms: over the 40 ms frame budget the
         leaky queue dropped frames)
      -> appsink drop=true max-buffers=1 sync=false

No scaling. ``retrieve()`` makes exactly one copy (mapped buffer -> numpy).
Nothing before the first keyframe reaches the decoder (KeyframeGate on the
parser output, re-armed on every flush): a decoder fed from mid-GOP shows
broken pictures. Buffers flagged CORRUPTED are dropped. There is no fallback
to the other transport or to FFmpeg: a failure raises with a hint.

URLs with a query (``...?token=X``): rtspsrc resolves the SDP's relative
``a=control:trackID=0`` per RFC 3986 and loses the query, so SETUP goes to
``.../trackID=0`` without the token (401 on a real relay). The controls are
made absolute the way FFmpeg builds them (``<url>/trackID=0``) before SETUP.
"""

import collections
import logging
import threading
import time

import cv2
import numpy as np

import gst_support
from rtsp_secrets import mask_rtsp_text
from video_stats import LinkMeter

LOG = logging.getLogger('gst_capture')
_LOG_INTERVAL_S = 10.0
_last_logged = {}


def _log_rate_limited(key, message, *args):
    now = time.monotonic()
    if now - _last_logged.get(key, -_LOG_INTERVAL_S) >= _LOG_INTERVAL_S:
        _last_logged[key] = now
        LOG.warning(message, *args)

DECODER_PREFERENCES = ('auto', 'hardware', 'software')
SINK_CAPS = 'video/x-raw,format={I420,NV12,BGRA,BGRx,BGR}'


def _plane(data, offset, stride, rows, width):
    """rows x width bytes at offset, rows stride apart; the last row needs only width bytes (tight buffers)."""
    flat = np.frombuffer(data, dtype=np.uint8, count=stride * (rows - 1) + width, offset=offset)
    return np.lib.stride_tricks.as_strided(flat, shape=(rows, width), strides=(stride, 1), writeable=False)


# Kr, Kb of the YUV matrices a camera may signal (VUI matrix_coefficients)
_MATRIX_K = {'bt601': (0.299, 0.114), 'bt709': (0.2126, 0.0722), 'bt2020': (0.2627, 0.0593)}


def _decode_matrix(kr, kb):
    kg = 1.0 - kr - kb
    return np.array([[1.0, 0.0, 2 * (1 - kr)],
                     [1.0, -2 * kb * (1 - kb) / kg, -2 * kr * (1 - kr) / kg],
                     [1.0, 2 * (1 - kb), 0.0]])


def remap_to_bt601(matrix):
    """3x3 A with M601 @ A == M(matrix) on centred limited-range [Y, U, V]: OpenCV's fast BT.601 decode of
    A @ yuv gives the colours of ``matrix``. Column 0 is [1, 0, 0]: luma only gains a chroma term."""
    return np.linalg.solve(_decode_matrix(*_MATRIX_K['bt601']), _decode_matrix(*_MATRIX_K[matrix]))


_REMAPS = {}


def _remap_planes(y, u, v, matrix, full_range):
    """(y, u, v) uint8 planes that cv2's BT.601 limited-range decode turns into this stream's colours (S7 V5).
    Chroma work is at chroma size; at full size only one int16 plane (the luma's chroma term) is added."""
    if matrix not in _REMAPS:
        _REMAPS[matrix] = remap_to_bt601(matrix)
    a = _REMAPS[matrix]
    u, v, y = np.ascontiguousarray(u), np.ascontiguousarray(v), np.ascontiguousarray(y)
    c = 224.0 / 255.0 if full_range else 1.0        # full range: chroma to limited range first

    def mix(row, offset, dtype):                     # a[row] . [U-128, V-128] * c + offset, saturated
        wu, wv = a[row, 1] * c, a[row, 2] * c
        return cv2.addWeighted(u, wu, v, wv, offset - 128.0 * (wu + wv), dtype=dtype)

    u2, v2 = mix(1, 128.0, cv2.CV_8U), mix(2, 128.0, cv2.CV_8U)
    if full_range:
        y = cv2.LUT(y, _FULL_TO_LIMITED_Y)
    if matrix != 'bt601':
        dy = cv2.resize(mix(0, 0.0, cv2.CV_16S), (2 * u.shape[1], 2 * u.shape[0]),
                        interpolation=cv2.INTER_NEAREST)[:y.shape[0], :y.shape[1]]
        y = cv2.add(y, dy, dtype=cv2.CV_8U)                                  # saturates
    return y, u2, v2


# the properties worth printing: what decides latency, loss handling and dropping
_SHOWN_PROPERTIES = ('protocols', 'latency', 'drop-on-latency', 'do-retransmission', 'ntp-sync', 'leaky',
                     'max-size-buffers', 'max-size-time', 'max-size-bytes', 'output-corrupt',
                     'discard-corrupted-frames', 'caps', 'drop', 'max-buffers', 'sync')


def describe_pipeline(source, chain):
    """gst-launch-like text of the running pipeline (S7 V5): factory names and the properties that matter."""
    parts = []
    for element in [source] + list(chain):
        factory = element.get_factory()
        words = [factory.get_name() if factory is not None else element.get_name()]
        for name in _SHOWN_PROPERTIES:
            if element.find_property(name) is None:
                continue
            value = element.get_property(name)
            if value is None:                            # appsink without caps of its own
                continue
            if hasattr(value, 'value_nicks'):            # flags: protocols 'tcp'
                value = '+'.join(n for n in value.value_nicks if n not in ('unknown', 'none'))
            elif hasattr(value, 'to_string'):            # caps
                value = value.to_string()
            elif hasattr(value, 'value_nick'):           # enums and flags: 'downstream', 'tcp'
                value = value.value_nick
            elif isinstance(value, bool):
                value = 'true' if value else 'false'
            if name == 'caps':
                words = [str(value)]
                break
            words.append('{}={}'.format(name, value))
        parts.append(' '.join(words))
    return ' ! '.join(parts)


_FULL_TO_LIMITED_Y = np.round(16.0 + np.arange(256) * 219.0 / 255.0).astype(np.uint8).reshape(1, 256)


def to_bgr(data, fmt, width, height, offsets, strides, matrix='bt601', full_range=False):
    """A mapped raw video buffer -> a new contiguous BGR uint8 array, in the stream's colorimetry.

    BT.601 limited range (most SD streams) goes through cv2.cvtColor; other matrices or full range
    (yuvj, VUI full_range_flag) are first remapped so that the same fast decode gives their colours."""
    if fmt == 'BGR':
        return _plane(data, offsets[0], strides[0], height, width * 3).reshape(height, width, 3).copy()
    if fmt in ('BGRA', 'BGRx'):
        return cv2.cvtColor(_plane(data, offsets[0], strides[0], height, width * 4).reshape(height, width, 4),
                            cv2.COLOR_BGRA2BGR)
    ch, cw = (height + 1) // 2, (width + 1) // 2
    y = _plane(data, offsets[0], strides[0], height, width)
    if fmt == 'I420':
        u = _plane(data, offsets[1], strides[1], ch, cw)
        v = _plane(data, offsets[2], strides[2], ch, cw)
        code = cv2.COLOR_YUV2BGR_I420
    elif fmt == 'NV12':
        uv = _plane(data, offsets[1], strides[1], ch, cw * 2)
        u, v = uv[:, 0::2], uv[:, 1::2]
        code = cv2.COLOR_YUV2BGR_NV12
    else:
        raise ValueError('unsupported raw format {!r}'.format(fmt))
    if matrix not in _MATRIX_K:
        matrix = 'bt709' if height > 576 else 'bt601'       # unsignalled: GStreamer's own default
    if matrix != 'bt601' or full_range:
        y, u, v = _remap_planes(y, u, v, matrix, full_range)
        code = cv2.COLOR_YUV2BGR_I420
    if code == cv2.COLOR_YUV2BGR_I420:
        chroma = np.concatenate([np.ascontiguousarray(u).ravel(), np.ascontiguousarray(v).ravel()])
    else:
        chroma = np.ascontiguousarray(uv).ravel()
    if height % 2 or width % 2:                # OpenCV wants even sizes: pad Y by one row / column
        y = cv2.copyMakeBorder(np.ascontiguousarray(y), 0, height % 2, 0, width % 2, cv2.BORDER_REPLICATE)
    packed = np.concatenate([np.ascontiguousarray(y).ravel(), chroma]).reshape(-1, y.shape[1])
    return np.ascontiguousarray(cv2.cvtColor(packed, code)[:height, :width])
_PROTOCOLS = {'tcp': 0x4, 'udp': 0x1}          # GstRTSPLowerTrans: TCP, UDP
_PARSERS = {'H264': ('rtph264depay', 'h264parse', 'h264'), 'H265': ('rtph265depay', 'h265parse', 'h265')}


class GstreamerOpenError(RuntimeError):
    pass


def setup_control_url(location, control):
    """Absolute SETUP URL for a relative SDP control when ``location`` has a query, else None.

    Without a query rtspsrc's own RFC 3986 resolution is right and is kept.
    """
    if '?' not in location or not control or '://' in control:
        return None
    return location.rstrip('/') + '/' + control.lstrip('/')


def rewrite_sdp_controls(sdp, location):
    """Make every media's relative ``a=control`` absolute (setup_control_url), in place."""
    from gi.repository import GstSdp
    for index in range(sdp.medias_len()):
        media = sdp.get_media(index)
        for position in range(media.attributes_len()):
            attribute = media.get_attribute(position)
            if attribute.key != 'control':
                continue
            absolute = setup_control_url(location, attribute.value)
            if absolute is not None:
                replacement = GstSdp.SDPAttribute()
                replacement.set('control', absolute)
                media.replace_attribute(position, replacement)


class KeyframeGate:
    """Pass buffers only from the first keyframe on; a flush re-arms it.

    Sits on the parser's src pad (one buffer = one access unit), so it works
    for hardware and software decoders alike.
    """

    def __init__(self, Gst):
        self._Gst = Gst
        self.waiting = True
        self.dropped = 0
        self.probe_id = None
        self.on_bytes = None

    def accept(self, buffer):
        if self.waiting:
            if buffer.has_flags(self._Gst.BufferFlags.DELTA_UNIT):
                self.dropped += 1
                return False
            self.waiting = False
        return True

    def took(self, buffer):
        """S15 V4: the bytes of a frame, for the bitrate (a frame dropped here did arrive)."""
        if self.on_bytes is not None:
            self.on_bytes(buffer.get_size())

    def accept_list(self, buffers):
        """A buffer list is judged by its first buffer (h264parse/h265parse push one access unit each)."""
        if self.waiting and buffers.length() > 0:
            if buffers.get(0).has_flags(self._Gst.BufferFlags.DELTA_UNIT):
                self.dropped += buffers.length()
                return False
            self.waiting = False
        return True

    def on_event(self, event):
        if event.type in (self._Gst.EventType.FLUSH_STOP, self._Gst.EventType.STREAM_START):
            self.waiting = True

    def probe(self, _pad, info):
        Gst = self._Gst
        if info.type & Gst.PadProbeType.BUFFER:
            buffer = info.get_buffer()
            self.took(buffer)
            return Gst.PadProbeReturn.OK if self.accept(buffer) else Gst.PadProbeReturn.DROP
        if info.type & Gst.PadProbeType.BUFFER_LIST:
            buffers = info.get_buffer_list()
            for index in range(buffers.length()):
                self.took(buffers.get(index))
            return Gst.PadProbeReturn.OK if self.accept_list(buffers) else Gst.PadProbeReturn.DROP
        event = info.get_event()
        if event is not None:
            self.on_event(event)
        return Gst.PadProbeReturn.OK


class LinkWatch:
    """S15 V4: lost and received packets from the rtpjitterbuffer's own counters (they only grow: differences), bytes
    from the parser's probe. ``poll`` runs on the reader thread, at most every POLL_S."""

    POLL_S = 0.5

    def __init__(self, transport):
        self.transport = transport
        self.meter = LinkMeter()
        self._lock = threading.Lock()
        self._buffers = []                    # [jitter buffer, lost, pushed at the last poll]
        self._bytes = 0
        self._polled_at = None

    def watch(self, jitterbuffer):
        with self._lock:
            self._buffers.append([jitterbuffer, 0, 0])

    def took(self, size):
        with self._lock:
            self._bytes += size

    @staticmethod
    def _is_video(jitterbuffer):
        """False only for a buffer known to carry something else (the sound's losses are not the picture's)."""
        pad = jitterbuffer.get_static_pad('sink') if hasattr(jitterbuffer, 'get_static_pad') else None
        caps = pad.get_current_caps() if pad is not None else None
        media = caps.get_structure(0).get_string('media') if caps is not None and caps.get_size() else None
        return media in (None, 'video')

    def poll(self, now):
        if self._polled_at is not None and now - self._polled_at < self.POLL_S:
            return
        self._polled_at = now
        with self._lock:
            buffers, size, self._bytes = list(self._buffers), self._bytes, 0
        lost = received = 0
        for entry in buffers:
            if not self._is_video(entry[0]):
                continue
            stats = entry[0].get_property('stats')
            now_lost, now_pushed = (stats.get_uint64(key)[1] for key in ('num-lost', 'num-pushed'))
            lost += max(0, now_lost - entry[1])
            received += max(0, now_pushed - entry[2])
            entry[1:] = now_lost, now_pushed
        self.meter.add(now, received, lost, size)

    def numbers(self, now):
        numbers = self.meter.window(now)
        if numbers is None:
            return None
        if self.transport != 'udp':
            numbers['loss'] = None
        return dict(numbers, kind=self.transport)


def choose_decoder(codec, preference, decoders):
    """Decoder element for ``codec`` ('h264'|'h265'): ``decoders`` lists installed names. 'auto' is the software one
    (S13 A7: no hardware decoder of the bench PC was faster on every stream, 320 / 640 px cost little CPU); the
    hardware one only when there is no other."""
    software = [name for name in decoders.get(codec, ()) if name in gst_support.SOFTWARE_DECODERS[codec]]
    hardware = [name for name in decoders.get(codec, ()) if name in gst_support.HARDWARE_DECODERS[codec]]
    if preference == 'software':
        candidates = software
    elif preference == 'hardware':
        candidates = hardware
    else:
        candidates = software + hardware
    if not candidates:
        raise GstreamerOpenError('немає {} декодера {} у GStreamer'.format(
            {'hardware': 'апаратного', 'software': 'програмного'}.get(preference, ''), codec.upper()).replace('  ', ' '))
    return candidates[0]


def _element(Gst, factory):
    element = Gst.ElementFactory.make(factory, None)
    if element is None:
        raise GstreamerOpenError('GStreamer element {!r} is missing (see {})'.format(factory, gst_support.SETUP_DOC))
    return element


class DecoderDelay:
    """How long the decoding chain keeps a frame: from the access unit going in to its picture coming out, matched by
    PTS. Median of the last frames, so a network pause does not show (S13 A7)."""

    WINDOW = 48
    MIN_FRAMES = 12

    def __init__(self):
        self._lock = threading.Lock()
        self._inside = collections.OrderedDict()          # PTS -> when it went in
        self._delays = collections.deque(maxlen=self.WINDOW)
        self._held = collections.deque(maxlen=self.WINDOW)

    def watch(self, Gst, chain):
        """Probes on the chain's first sink pad and last source pad."""
        def probe(note):
            def on_buffer(_pad, info):
                pts = info.get_buffer().pts
                if pts != Gst.CLOCK_TIME_NONE:
                    note(pts, time.perf_counter())
                return Gst.PadProbeReturn.OK
            return on_buffer
        chain[0].get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, probe(self.entered))
        chain[-1].get_static_pad('src').add_probe(Gst.PadProbeType.BUFFER, probe(self.left))

    def entered(self, pts, now):
        with self._lock:
            self._inside[pts] = now
            while len(self._inside) > 64:                 # frames the decoder never gave back
                self._inside.popitem(last=False)

    def left(self, pts, now):
        with self._lock:
            start = self._inside.get(pts)
            if start is None:
                return
            while next(iter(self._inside)) != pts:        # went in earlier and never came out: dropped
                self._inside.popitem(last=False)
            del self._inside[pts]
            self._delays.append(now - start)
            self._held.append(len(self._inside))          # went in later, so the decoder waited for them

    def ms(self):
        """Median delay in ms; None before enough frames."""
        with self._lock:
            if len(self._delays) < self.MIN_FRAMES:
                return None
            return float(np.median(self._delays)) * 1000.0

    def held_frames(self):
        """How many later frames the decoder wants before it gives one out; not derived from the arrival times, which
        come in bursts on a weak link."""
        with self._lock:
            return float(np.median(self._held)) if len(self._held) >= self.MIN_FRAMES else None


def build_decoder_chain(Gst, codec, decoder_name):
    """[decoder, leaky queue, GPU conversion...]: from parsed access units to raw frames in memory."""
    decoder = _element(Gst, decoder_name)
    if codec == 'h264' and decoder.find_property('compliance') is not None:
        # give a frame out as soon as its order is certain, not when the picture buffer is full: 73 -> 5 ms at
        # 16 fps for a camera that does not say how many frames it reorders; order kept with B-frames (S13 A7)
        decoder.set_property('compliance', 'flexible')
    if decoder.find_property('max-display-delay') is not None:
        decoder.set_property('max-display-delay', 0)      # NVIDIA: no picture kept for smooth display
    if decoder.find_property('output-corrupt') is not None:
        decoder.set_property('output-corrupt', False)     # libav: drop frames with missing data
    if decoder.find_property('discard-corrupted-frames') is not None:
        decoder.set_property('discard-corrupted-frames', True)   # hardware decoders: same
    # A slow conversion drops decoded frames here instead of backing up into the
    # network buffers (a backlog would grow the latency without bound).
    queue = _element(Gst, 'queue')
    for name, value in (('leaky', 2), ('max-size-buffers', 1), ('max-size-bytes', 0), ('max-size-time', 0)):
        queue.set_property(name, value)
    chain = [decoder, queue]
    if decoder_name.startswith('d3d11'):
        # colour conversion on the GPU; reading NV12 textures in videoconvert is too slow
        convert = _element(Gst, 'd3d11convert')
        gpu_caps = _element(Gst, 'capsfilter')
        gpu_caps.set_property('caps', Gst.Caps.from_string('video/x-raw(memory:D3D11Memory),format=BGRA'))
        chain += [convert, gpu_caps, _element(Gst, 'd3d11download')]
    return chain


class GstRtspCapture:
    """cv2.VideoCapture-like RTSP capture via a GStreamer appsink pipeline."""

    _color_logged = False

    def __init__(self, url, transport='tcp', latency_ms=0, decoder='auto',
                 open_timeout_ms=5000, stall_timeout_ms=2000, drop_on_latency=True, retransmission=False,
                 udp_timeout_ms=None, rtp_timestamps=False):
        status = gst_support.gstreamer_status()
        if not status.available:
            raise GstreamerOpenError(status.message)
        self._Gst = Gst = gst_support.gst()
        from gi.repository import GstVideo
        self._GstVideo = GstVideo
        self._caps = None
        self._format = 'BGR'
        self._matrix, self._full_range = 'bt601', False
        self._offsets = (0,)
        self._strides = (0,)
        self.transport = transport
        self.decoder_preference = decoder if decoder in DECODER_PREFERENCES else 'auto'
        self.decoder_name = ''
        self.codec = ''
        self._decoders = status.decoders
        self._stall_ns = int(stall_timeout_ms) * 1_000_000
        self._lock = threading.Lock()
        self._error = None
        self._sample = None
        self._width = self._height = 0
        self._fps = 0.0
        self._opened = False
        self._pts_ms = 0.0
        self.corrupted_dropped = 0
        self._gates = []
        self._decoder_delay = DecoderDelay()
        self._link = LinkWatch(transport)
        self._url = url

        self._pipeline = Gst.Pipeline.new('rtsp')
        source = Gst.ElementFactory.make('rtspsrc', 'source')
        source.set_property('location', url)
        source.set_property('protocols', _PROTOCOLS[transport])
        source.set_property('latency', int(latency_ms))
        source.set_property('drop-on-latency', bool(drop_on_latency))
        # RTX (RFC 4588) asks the server to resend lost UDP packets; only when it offers RTX, and only on UDP
        source.set_property('do-retransmission', bool(retransmission) and transport == 'udp')
        source.set_property('ntp-sync', False)
        if rtp_timestamps:
            # S12 T1: frame times from the RTP timestamps (buffer-mode none) instead of the arrival: a TCP backlog
            # then shows as arrival running ahead of the stream's clock (CaptureWorker's stream lag, latency guard)
            source.set_property('buffer-mode', 0)
        # UDP: µs without data before rtspsrc gives the session up (S12 R1: the old session is kept that long)
        source.set_property('timeout', int(udp_timeout_ms if udp_timeout_ms is not None else stall_timeout_ms) * 1000)
        source.set_property('tcp-timeout', int(open_timeout_ms) * 1000)       # µs per TCP operation
        source.set_property('teardown-timeout', 200 * 1_000_000)             # ns, keeps stop fast
        self._convert = Gst.ElementFactory.make('videoconvert', 'convert')
        caps = Gst.ElementFactory.make('capsfilter', 'bgr')
        caps.set_property('caps', Gst.Caps.from_string(SINK_CAPS))
        self._sink = Gst.ElementFactory.make('appsink', 'sink')
        for name, value in (('drop', True), ('max-buffers', 1), ('sync', False), ('emit-signals', False)):
            self._sink.set_property(name, value)
        self._source, self._caps_filter = source, caps
        self.pipeline = ''
        for element in (source, self._convert, caps, self._sink):
            self._pipeline.add(element)
        self._convert.link(caps)
        caps.link(self._sink)
        source.connect('pad-added', self._on_pad_added)
        source.connect('new-manager', self._on_new_manager)
        if '?' in url:
            source.connect('on-sdp', self._on_sdp)      # only a query is lost by rtspsrc
        self._bus = self._pipeline.get_bus()

        if self._pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self._fail_open('pipeline did not start')
        deadline = time.monotonic() + open_timeout_ms / 1000.0
        while time.monotonic() < deadline:
            self._poll_bus()
            if self._error is not None:
                self._fail_open(self._error)
            sample = self._sink.try_pull_sample(50 * 1_000_000)
            if sample is not None and self._accept(sample):
                self._sample = sample
                self._opened = True
                return
        self._fail_open('no frame within {} ms'.format(open_timeout_ms))

    # -- pipeline -------------------------------------------------------------------------------

    def _on_sdp(self, _source, sdp):
        # runs on rtspsrc's thread before SETUP: keep a query (token) in the SETUP URLs
        try:
            rewrite_sdp_controls(sdp, self._url)
        except (TypeError, ValueError, AttributeError) as error:
            self._set_error('cannot adjust the SDP control URLs: {}'.format(error))

    def _on_new_manager(self, _source, manager):
        # rtpbin; on GStreamer's thread, before the first packet
        try:
            manager.connect('new-jitterbuffer', lambda _bin, buffer, _session, _ssrc: self._link.watch(buffer))
        except TypeError as error:              # another RTP manager without that signal: no loss figure
            LOG.info('GStreamer: no packet counters: %s', error)

    def _gate_keyframes(self, parse):
        gate = KeyframeGate(self._Gst)
        gate.on_bytes = self._link.took
        Gst = self._Gst
        if parse.find_property('config-interval') is not None:
            # SPS/PPS with every keyframe: the first frame after the gate decodes even when the
            # camera sends them only once or only in the SDP
            parse.set_property('config-interval', -1)
        gate.probe_id = parse.get_static_pad('src').add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST
            | Gst.PadProbeType.EVENT_DOWNSTREAM | Gst.PadProbeType.EVENT_FLUSH,
            gate.probe)
        self._gates.append(gate)
        return gate

    @property
    def pre_keyframe_dropped(self):
        return sum(gate.dropped for gate in self._gates)

    def _on_pad_added(self, source, pad):
        # runs on a GStreamer streaming thread: every failure must reach _error
        try:
            self._link_video_pad(pad)
        except Exception as error:
            self._set_error('cannot build the decoding chain: {}'.format(error))

    def _make(self, factory):
        return _element(self._Gst, factory)

    def _link_video_pad(self, pad):
        Gst = self._Gst
        caps = pad.get_current_caps() or pad.query_caps(None)
        structure = caps.get_structure(0)
        if structure.get_string('media') != 'video':
            return
        encoding = (structure.get_string('encoding-name') or '').upper()
        if encoding not in _PARSERS:
            self._set_error('unsupported RTP video encoding {!r}'.format(encoding))
            return
        depay_name, parse_name, codec = _PARSERS[encoding]
        try:
            decoder_name = choose_decoder(codec, self.decoder_preference, self._decoders)
        except GstreamerOpenError as error:
            self._set_error(str(error))
            return
        depay = self._make(depay_name)
        parse = self._make(parse_name)
        self._gate_keyframes(parse)
        decoding = build_decoder_chain(Gst, codec, decoder_name)
        self._decoder_delay.watch(Gst, decoding)
        chain = [depay, parse] + decoding
        for element in chain:
            self._pipeline.add(element)
        linked = all(a.link(b) for a, b in zip(chain, chain[1:])) and chain[-1].link(self._convert)
        if not linked:
            self._set_error('cannot link {} -> {} -> {}'.format(depay_name, parse_name, decoder_name))
            return
        for element in chain:
            element.sync_state_with_parent()
        if pad.link(depay.get_static_pad('sink')) != Gst.PadLinkReturn.OK:
            self._set_error('cannot link the RTSP pad to {}'.format(depay_name))
            return
        self.codec, self.decoder_name = codec, decoder_name
        self.pipeline = describe_pipeline(self._source, chain + [self._convert, self._caps_filter, self._sink])
        LOG.info('GStreamer RTSP %s via %s (%s): %s', codec, decoder_name, self.transport, self.pipeline)

    def _set_error(self, text):
        text = mask_rtsp_text(text)
        with self._lock:
            if self._error is None:
                self._error = text
        _log_rate_limited('error', 'GStreamer RTSP error: %s', text)

    def _poll_bus(self):
        Gst = self._Gst
        while True:
            message = self._bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if message is None:
                return
            if message.type == Gst.MessageType.EOS:
                self._set_error('end of stream')
            else:
                error, debug = message.parse_error()
                where = (debug or '').strip().splitlines()
                self._set_error('{} ({})'.format(error.message, where[-1]) if where else error.message)

    def _fail_open(self, reason):
        self.release()
        raise GstreamerOpenError(reason)

    def _accept(self, sample):
        buffer = sample.get_buffer()
        if buffer.has_flags(self._Gst.BufferFlags.CORRUPTED):
            self.corrupted_dropped += 1
            return False
        caps = sample.get_caps()
        if self._caps is None or not caps.is_equal(self._caps):
            # first frame, or the camera changed resolution: re-read the layout
            info = self._GstVideo.VideoInfo.new_from_caps(caps)
            if info is None:
                _log_rate_limited('caps', 'GStreamer sample without video caps: %s', caps.to_string())
                return False
            self._caps = caps
            self._width, self._height = info.width, info.height
            planes = info.finfo.n_planes
            self._format = info.finfo.name
            self._offsets = tuple(info.offset[:planes])
            self._strides = tuple(info.stride[:planes])
            self._matrix, self._full_range = self._colorimetry(info)
            self._fps = info.fps_n / info.fps_d if info.fps_d and info.fps_n else 0.0
        return True

    def decoder_delay(self):
        """(decoder, ms, frames held) as measured on this stream; None before enough frames."""
        ms, frames = self._decoder_delay.ms(), self._decoder_delay.held_frames()
        return None if ms is None or frames is None else (self.decoder_name, ms, frames)

    def link_numbers(self, now=None):
        """S15 V4: as PyAvRtspCapture.link_numbers."""
        return self._link.numbers(time.perf_counter() if now is None else now)

    def link_totals(self):
        return dict(self._link.meter.totals(), kind=self.transport)

    # -- cv2.VideoCapture contract ----------------------------------------------------------------

    @property
    def error(self):
        return self._error

    def isOpened(self):
        return self._opened

    def grab(self):
        if not self._opened:
            return False
        if self._sample is not None:          # the frame that proved the open
            return True
        self._poll_bus()
        self._link.poll(time.perf_counter())
        if self._error is not None:
            return False
        deadline = time.monotonic() + self._stall_ns / 1e9
        while self._opened:          # release() from another thread ends the wait
            sample = self._sink.try_pull_sample(min(self._stall_ns, 100 * 1_000_000))
            if sample is not None and self._accept(sample):
                self._sample = sample
                return True
            self._poll_bus()
            if self._error is not None or time.monotonic() >= deadline:
                return False
        return False

    def retrieve(self):
        sample, self._sample = self._sample, None
        if sample is None:
            return False, None
        buffer = sample.get_buffer()
        if buffer.pts != self._Gst.CLOCK_TIME_NONE:
            self._pts_ms = buffer.pts / 1e6
        ok, info = buffer.map(self._Gst.MapFlags.READ)
        if not ok:
            return False, None
        try:
            offsets, strides = self._layout(buffer)
            frame = to_bgr(info.data, self._format, self._width, self._height, offsets, strides,
                           self._matrix, self._full_range)
        except (ValueError, cv2.error) as error:
            _log_rate_limited('layout', 'GStreamer frame does not match its caps (%s %sx%s, strides %s): %s',
                              self._format, self._width, self._height, self._strides, error)
            return False, None
        finally:
            buffer.unmap(info)
        return True, frame

    def _layout(self, buffer):
        """(offsets, strides): a decoder's padded layout (GstVideoMeta) overrides the caps' one."""
        try:
            meta = self._GstVideo.buffer_get_video_meta(buffer)
            if meta is None:
                return self._offsets, self._strides
            planes = len(self._offsets)
            return tuple(meta.offset[:planes]), tuple(meta.stride[:planes])
        except (AttributeError, TypeError, ValueError, NotImplementedError, RuntimeError) as error:
            _log_rate_limited('video-meta', 'GStreamer video meta unreadable, using the caps layout: %s', error)
            return self._offsets, self._strides

    def _colorimetry(self, info):
        """(matrix, full_range) of the stream's caps; unknown -> None (to_bgr picks by size)."""
        problems = []
        try:
            matrices = self._GstVideo.VideoColorMatrix
            matrix = {matrices.BT601: 'bt601', matrices.BT709: 'bt709',
                      matrices.BT2020: 'bt2020'}.get(info.colorimetry.matrix)
        except (AttributeError, TypeError, ValueError, RuntimeError) as error:
            matrix = None
            problems.append('matrix: {}'.format(error))
        try:
            # GST_VIDEO_COLOR_RANGE_0_255 = 1. PyGObject may expose it as "0_255".
            full = int(info.colorimetry.range) == 1
        except (AttributeError, TypeError, ValueError, RuntimeError) as error:
            full = False
            problems.append('range: {}'.format(error))
        if not self._color_logged:
            self._color_logged = True
            LOG.log(logging.WARNING if problems else logging.INFO,
                    'GStreamer frames: %s, %s %s range, converted by OpenCV%s', info.finfo.name,
                    matrix or 'auto matrix', 'full' if full else 'limited',
                    ' (' + ', '.join(problems) + ')' if problems else '')
        return matrix, full

    def get(self, prop):
        if prop == cv2.CAP_PROP_FPS:
            return float(self._fps)
        if prop == cv2.CAP_PROP_POS_MSEC:
            return float(self._pts_ms)          # stream time of the last retrieved frame
        if prop == cv2.CAP_PROP_FRAME_WIDTH:
            return float(self._width)
        if prop == cv2.CAP_PROP_FRAME_HEIGHT:
            return float(self._height)
        return 0.0

    def set(self, _prop, _value):
        return False

    def release(self):
        pipeline, self._pipeline = getattr(self, '_pipeline', None), None
        self._opened = False
        self._sample = None
        if pipeline is not None:
            pipeline.set_state(self._Gst.State.NULL)
