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
      -> decoder (auto | hardware | software; avdec_* with output-corrupt=false)
      -> queue leaky=downstream max-size-buffers=1  (a slow conversion drops, never queues)
      -> [d3d11 decoders: d3d11convert -> BGRA -> d3d11download]
      -> videoconvert -> video/x-raw,format=BGR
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

import logging
import threading
import time

import cv2
import numpy as np

import gst_support
from rtsp_secrets import mask_rtsp_text

LOG = logging.getLogger('gst_capture')
_LOG_INTERVAL_S = 10.0
_last_logged = {}


def _log_rate_limited(key, message, *args):
    now = time.monotonic()
    if now - _last_logged.get(key, -_LOG_INTERVAL_S) >= _LOG_INTERVAL_S:
        _last_logged[key] = now
        LOG.warning(message, *args)

DECODER_PREFERENCES = ('auto', 'hardware', 'software')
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

    def accept(self, buffer):
        if self.waiting:
            if buffer.has_flags(self._Gst.BufferFlags.DELTA_UNIT):
                self.dropped += 1
                return False
            self.waiting = False
        return True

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
            return Gst.PadProbeReturn.OK if self.accept(info.get_buffer()) else Gst.PadProbeReturn.DROP
        if info.type & Gst.PadProbeType.BUFFER_LIST:
            return Gst.PadProbeReturn.OK if self.accept_list(info.get_buffer_list()) else Gst.PadProbeReturn.DROP
        event = info.get_event()
        if event is not None:
            self.on_event(event)
        return Gst.PadProbeReturn.OK


def choose_decoder(codec, preference, decoders):
    """Decoder element for ``codec`` ('h264'|'h265'): ``decoders`` lists installed names, hardware first."""
    software = [name for name in decoders.get(codec, ()) if name in gst_support.SOFTWARE_DECODERS[codec]]
    hardware = [name for name in decoders.get(codec, ()) if name in gst_support.HARDWARE_DECODERS[codec]]
    if preference == 'software':
        candidates = software
    elif preference == 'hardware':
        candidates = hardware
    else:
        candidates = hardware + software
    if not candidates:
        raise GstreamerOpenError('немає {} декодера {} у GStreamer'.format(
            {'hardware': 'апаратного', 'software': 'програмного'}.get(preference, ''), codec.upper()).replace('  ', ' '))
    return candidates[0]


class GstRtspCapture:
    """cv2.VideoCapture-like RTSP capture via a GStreamer appsink pipeline."""

    def __init__(self, url, transport='tcp', latency_ms=0, decoder='auto',
                 open_timeout_ms=5000, stall_timeout_ms=2000):
        status = gst_support.gstreamer_status()
        if not status.available:
            raise GstreamerOpenError(status.message)
        self._Gst = Gst = gst_support.gst()
        from gi.repository import GstVideo
        self._GstVideo = GstVideo
        self._caps = None
        self._stride = 0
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
        self._url = url

        self._pipeline = Gst.Pipeline.new('rtsp')
        source = Gst.ElementFactory.make('rtspsrc', 'source')
        source.set_property('location', url)
        source.set_property('protocols', _PROTOCOLS[transport])
        source.set_property('latency', int(latency_ms))
        source.set_property('drop-on-latency', True)
        source.set_property('do-retransmission', False)
        source.set_property('ntp-sync', False)
        source.set_property('timeout', int(stall_timeout_ms) * 1000)          # UDP: µs without data
        source.set_property('tcp-timeout', int(open_timeout_ms) * 1000)       # µs per TCP operation
        source.set_property('teardown-timeout', 200 * 1_000_000)             # ns, keeps stop fast
        self._convert = Gst.ElementFactory.make('videoconvert', 'convert')
        caps = Gst.ElementFactory.make('capsfilter', 'bgr')
        caps.set_property('caps', Gst.Caps.from_string('video/x-raw,format=BGR'))
        self._sink = Gst.ElementFactory.make('appsink', 'sink')
        for name, value in (('drop', True), ('max-buffers', 1), ('sync', False), ('emit-signals', False)):
            self._sink.set_property(name, value)
        for element in (source, self._convert, caps, self._sink):
            self._pipeline.add(element)
        self._convert.link(caps)
        caps.link(self._sink)
        source.connect('pad-added', self._on_pad_added)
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

    def _gate_keyframes(self, parse):
        gate = KeyframeGate(self._Gst)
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
        element = self._Gst.ElementFactory.make(factory, None)
        if element is None:
            raise GstreamerOpenError('GStreamer element {!r} is missing (see {})'.format(
                factory, gst_support.SETUP_DOC))
        return element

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
        decoder = self._make(decoder_name)
        if decoder.find_property('output-corrupt') is not None:
            decoder.set_property('output-corrupt', False)     # libav: drop frames with missing data
        if decoder.find_property('discard-corrupted-frames') is not None:
            decoder.set_property('discard-corrupted-frames', True)   # hardware decoders: same
        # A slow conversion drops decoded frames here instead of backing up into the
        # network buffers (a backlog would grow the latency without bound).
        queue = self._make('queue')
        for name, value in (('leaky', 2), ('max-size-buffers', 1), ('max-size-bytes', 0), ('max-size-time', 0)):
            queue.set_property(name, value)
        chain = [depay, parse, decoder, queue]
        if decoder_name.startswith('d3d11'):
            # colour conversion on the GPU; reading NV12 textures in videoconvert is too slow
            convert = self._make('d3d11convert')
            gpu_caps = self._make('capsfilter')
            gpu_caps.set_property('caps', Gst.Caps.from_string('video/x-raw(memory:D3D11Memory),format=BGRA'))
            download = self._make('d3d11download')
            chain += [convert, gpu_caps, download]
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
        LOG.info('GStreamer RTSP %s via %s (%s)', codec, decoder_name, self.transport)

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
            self._width, self._height, self._stride = info.width, info.height, info.stride[0]
            self._fps = info.fps_n / info.fps_d if info.fps_d and info.fps_n else 0.0
        return True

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
            height, width, stride = self._height, self._width, self._stride
            rows = np.frombuffer(info.data, dtype=np.uint8, count=stride * height).reshape(height, stride)
            frame = rows[:, :width * 3].reshape(height, width, 3).copy()   # the one copy
        except ValueError as error:
            _log_rate_limited('layout', 'GStreamer frame does not match its caps (%sx%s, stride %s): %s',
                              width, height, stride, error)
            return False, None
        finally:
            buffer.unmap(info)
        return True, frame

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
