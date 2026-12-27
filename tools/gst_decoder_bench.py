"""S13 A7: how long does each GStreamer decoder of this PC hold a frame back?

    pixi run gst_decoder_bench                                # every decoder, every stream below
    pixi run gst_decoder_bench --sizes 640x480 --decoders avdec_h264,d3d11h264dec

An H.264 decoder may keep frames to put them in order. How many is written in the stream (SPS, VUI
bitstream_restriction / max_num_reorder_frames); many cameras leave it out, and then a decoder that follows the
standard waits until its picture buffer is full: up to 16 frames, a whole second at 16 fps. The bench encodes a clip
with x264 (level 4.0, as cameras declare it), removes that information («bare»), feeds the access units to the app's
own decoding chain (gst_capture.build_decoder_chain) in real time and measures each frame from the moment it goes in
to the moment the picture comes out. No network, no camera.
"""
import argparse
import subprocess
import sys
import threading
import time

import mkl_compat  # noqa: F401  (before numpy)
import numpy as np

import gst_capture
import gst_support
from tools.sim.bench_camera import ffmpeg_path

FPS = 16
HIGH_PROFILES = (100, 110, 122, 244, 44, 83, 86, 118, 128)


class _Bits:
    """Reads an RBSP bit by bit and copies what it reads to ``out``."""

    def __init__(self, data):
        self.bits = ''.join('{:08b}'.format(b) for b in data)
        self.pos = 0
        self.out = []

    def u(self, count):
        text = self.bits[self.pos:self.pos + count]
        if len(text) != count:
            raise ValueError('SPS ends too early')
        self.pos += count
        self.out.append(text)
        return int(text, 2) if text else 0

    def ue(self):
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
        return (1 << zeros) - 1 + (self.u(zeros) if zeros else 0)


def _hrd(bits):
    count = bits.ue() + 1
    bits.u(8)
    for _ in range(count):
        bits.ue()
        bits.ue()
        bits.u(1)
    bits.u(20)


def without_reorder_info(sps):
    """An SPS NAL unit (without its start code) with bitstream_restriction_flag = 0; scaling lists are not handled."""
    bits = _Bits(sps[1:].replace(b'\x00\x00\x03', b'\x00\x00'))
    profile = bits.u(8)
    bits.u(16)
    bits.ue()
    if profile in HIGH_PROFILES:
        if bits.ue() == 3:
            bits.u(1)
        bits.ue()
        bits.ue()
        bits.u(1)
        if bits.u(1):
            raise ValueError('scaling matrix in the SPS')
    bits.ue()
    order_type = bits.ue()
    if order_type == 0:
        bits.ue()
    elif order_type == 1:
        raise ValueError('pic_order_cnt_type 1')
    bits.ue()
    bits.u(1)
    bits.ue()
    bits.ue()
    if not bits.u(1):
        bits.u(1)
    bits.u(1)
    if bits.u(1):
        for _ in range(4):
            bits.ue()
    if bits.u(1):                                     # VUI
        if bits.u(1) and bits.u(8) == 255:
            bits.u(32)
        if bits.u(1):
            bits.u(1)
        if bits.u(1):
            bits.u(4)
            if bits.u(1):
                bits.u(24)
        if bits.u(1):
            bits.ue()
            bits.ue()
        if bits.u(1):
            bits.u(65)
        nal, vcl = bits.u(1), 0
        if nal:
            _hrd(bits)
        vcl = bits.u(1)
        if vcl:
            _hrd(bits)
        if nal or vcl:
            bits.u(1)
        bits.u(1)
        bits.out.append('0')                          # bitstream_restriction_flag, whatever it was
    text = ''.join(bits.out) + '1'
    text += '0' * (-len(text) % 8)
    body = bytes(int(text[i:i + 8], 2) for i in range(0, len(text), 8))
    out, zeros = bytearray(sps[:1]), 0                # emulation prevention
    for byte in body:
        if zeros >= 2 and byte <= 3:
            out.append(3)
            zeros = 0
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def nal_units(stream):
    """The NAL units of an Annex B stream, without start codes."""
    return [part.rstrip(b'\x00') if index else part for index, part in
            enumerate(stream.replace(b'\x00\x00\x00\x01', b'\x00\x00\x01').split(b'\x00\x00\x01'))][1:]


def slice_types(stream):
    """{'P': n, 'B': n, 'I': n} of the slices, to know what the clip really is."""
    count = {}
    for nal in nal_units(stream):
        if nal[0] & 0x1f in (1, 5):
            bits = _Bits(nal[1:40].replace(b'\x00\x00\x03', b'\x00\x00'))
            bits.ue()
            kind = 'PBIpi'[bits.ue() % 5]
            count[kind] = count.get(kind, 0) + 1
    return count


def access_units(stream, bare):
    """[bytes] one Annex B access unit per frame (the encoder writes AUDs); bare: no reorder information."""
    units = []
    for nal in nal_units(stream):
        kind = nal[0] & 0x1f
        if kind == 9:
            units.append(bytearray())
        if kind == 7 and bare:
            nal = without_reorder_info(nal)
        units[-1] += b'\x00\x00\x00\x01' + nal
    return [bytes(unit) for unit in units]


def encode(size, profile, frames, bframes=0, order_type=0):
    """order_type 0: pic_order_cnt_type 0, as cameras write it although every frame is P (x264 alone would write 2,
    which already says «nothing is reordered»): B-frames allowed, but the encoder is told never to choose one."""
    if bframes or order_type != 0 or profile == 'baseline':
        extra = ':b-adapt=0' if bframes else ''
    else:
        bframes, extra = 1, ':b-adapt=1:b-bias=-100'
    command = [ffmpeg_path(), '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
               'testsrc2=size={}:rate={}'.format(size, FPS), '-frames:v', str(frames), '-pix_fmt', 'yuv420p',
               '-c:v', 'libx264', '-preset', 'veryfast', '-profile:v', profile, '-level', '4.0', '-g', str(FPS),
               '-bf', str(bframes), '-x264-params', 'aud=1:repeat-headers=1:scenecut=0:ref=1:b-pyramid=none' + extra,
               '-f', 'h264', '-']
    return subprocess.run(command, capture_output=True, check=True, timeout=120).stdout


def run(units, decoder, compliance=None, paced=True, reorder=None, measure=False):
    """{'delays': [ms per frame out], 'frames': [small grey pictures]} of one decoder fed in real time."""
    Gst = gst_support.gst()
    pipeline = Gst.Pipeline.new(None)
    source = Gst.ElementFactory.make('appsrc', None)
    source.set_property('caps', Gst.Caps.from_string(
        'video/x-h264,stream-format=byte-stream,alignment=au,framerate={}/1'.format(FPS)))
    source.set_property('format', Gst.Format.TIME)
    source.set_property('is-live', True)
    parse = Gst.ElementFactory.make('h264parse', None)
    chain = gst_capture.build_decoder_chain(Gst, 'h264', decoder)
    if compliance is not None:
        chain[0].set_property('compliance', compliance)
    meter = gst_capture.DecoderDelay()
    if measure:
        meter.watch(Gst, chain)
    convert = Gst.ElementFactory.make('videoconvert', None)
    caps = Gst.ElementFactory.make('capsfilter', None)
    caps.set_property('caps', Gst.Caps.from_string('video/x-raw,format=BGRx'))
    sink = Gst.ElementFactory.make('appsink', None)
    for name, value in (('drop', False), ('max-buffers', 0), ('sync', False)):
        sink.set_property(name, value)
    elements = [source, parse] + chain + [convert, caps, sink]
    for element in elements:
        pipeline.add(element)
    if not all(a.link(b) for a, b in zip(elements, elements[1:])):
        raise RuntimeError('cannot link {}'.format(decoder))
    came = {}

    def out_of_the_decoder(_pad, info):
        came[info.get_buffer().pts] = time.perf_counter()
        return Gst.PadProbeReturn.OK
    # the conversion behind it belongs to the bench: 2 ms, 14 on an idle PC with a slow clock
    convert.get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, out_of_the_decoder)
    pipeline.set_state(Gst.State.PLAYING)
    pushed = {}

    def feed():
        start = time.perf_counter()
        for index, unit in enumerate(units):
            if paced:
                time.sleep(max(0.0, start + index / FPS - time.perf_counter()))
            buffer = Gst.Buffer.new_wrapped(unit)
            order = reorder[index] if reorder else index
            buffer.pts = order * Gst.SECOND // FPS
            buffer.duration = Gst.SECOND // FPS
            pushed[order] = time.perf_counter()
            source.emit('push-buffer', buffer)
        source.emit('end-of-stream')
    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    delays, frames, orders = [], [], []
    deadline = time.monotonic() + len(units) / FPS + 10
    try:
        while time.monotonic() < deadline:
            sample = sink.try_pull_sample(100 * 1_000_000)
            if sample is None:
                if sink.is_eos():
                    break
                continue
            buffer = sample.get_buffer()
            now = came.pop(buffer.pts, None) or time.perf_counter()
            order = round(buffer.pts * FPS / Gst.SECOND)
            orders.append(order)
            if order in pushed:
                delays.append((now - pushed[order]) * 1000.0)
            ok, info = buffer.map(Gst.MapFlags.READ)
            if ok:
                frames.append(np.frombuffer(info.data, np.uint8)[::97].astype(np.int16))
                buffer.unmap(info)
    finally:
        feeder.join(5)
        pipeline.set_state(Gst.State.NULL)
    return {'delays': delays, 'frames': frames, 'orders': orders, 'chain_ms': meter.ms(),
            'chain_frames': meter.held_frames()}


def steady(delays):
    """Median of the frames of the steady state: not the first second (start-up), not the last (flushed at the end)."""
    middle = delays[FPS:-FPS] or delays
    return float(np.median(middle)) if middle else float('nan')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sizes', default='320x240,640x480')
    parser.add_argument('--profiles', default='baseline,main,high')
    parser.add_argument('--decoders', default='', help='comma list; default: every one installed')
    parser.add_argument('--compliance', default='', help='d3d11 / d3d12: auto,strict,normal,flexible (default: as the app)')
    parser.add_argument('--frames', type=int, default=80)
    args = parser.parse_args(argv)
    status = gst_support.gstreamer_status()
    if not status.available:
        print(status.message)
        return 1
    decoders = [d for d in args.decoders.split(',') if d] or status.decoders['h264']
    print('{:9} {:9} {:7} {:14} {:10} {:>9} {:>6}'.format('size', 'profile', 'info', 'decoder', 'compliance',
                                                         'delay ms', 'held'))
    for size in args.sizes.split(','):
        for profile in args.profiles.split(','):
            stream = encode(size, profile, args.frames)
            for bare in (False, True):
                units = access_units(stream, bare)
                for decoder in decoders:
                    levels = [c for c in args.compliance.split(',') if c] if decoder.startswith('d3d1') else []
                    for compliance in levels or [None]:
                        delay = steady(run(units, decoder, compliance)['delays'])
                        print('{:9} {:9} {:7} {:14} {:10} {:9.1f} {:6.1f}'.format(
                            size, profile, 'bare' if bare else 'told', decoder, compliance or 'app', delay,
                            delay * FPS / 1000.0), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
