"""A machine-readable clock burnt into bench video frames, and a smear check against the expected frame (S7 N0).

The bench camera (tools/sim/bench_camera.py) draws every frame with render_frame(): a deterministic scene for
the frame index (a textured background that pans, moving boxes) and, in a strip at the top, a code of
2 x 32 black / white cells: the wall clock in ms (40 bits, time.time() modulo 2**40), the frame index
(16 bits) and a CRC-8. A receiver on the same PC reads the code (read_code) and gets

- the **delay** of the shown frame: its receive time minus the clock in the code (encoder + network +
  decoder + our pipeline; camera and receiver share one clock);
- whether the frame is **smeared** (smear_score): the frame below the strip compared with the scene the
  camera drew for that index, in 16 x 9 blocks on a 160-px-wide copy; one block far off is a smear (a
  decoder that kept a lost slice's area from older frames, or grey concealment). A frame whose code does
  not read (CRC fails) counts as smeared too: the strip itself was damaged.

Cells are 1/32 of the frame width, so the code reads at any resolution the encoder keeps; at 300 kbit/s and
640x360 a cell is 20 px, far larger than the codec's blocks.
"""
import os
import zlib

import cv2
import numpy as np

COLUMNS = 32
ROWS = 2
TIME_BITS = 40
INDEX_BITS = 16
CRC_BITS = 8
TIME_MOD = 1 << TIME_BITS
INDEX_MOD = 1 << INDEX_BITS
THUMB_WIDTH = 160
BLOCKS = (16, 9)                      # smear-check blocks across, down
SMEAR_BLOCK_MAD = 28.0                # mean |difference| of one block (0..255 grey) above which a frame is smeared


def strip_height(width):
    """Height of the code strip for a frame `width` px wide (two rows of cells)."""
    return ROWS * cell_size(width)


def cell_size(width):
    return max(4, int(width) // COLUMNS)


def _crc8(value):
    return zlib.crc32(int(value).to_bytes(7, 'little')) & 0xFF


def encode_bits(time_ms, index):
    """The 64 code bits, most significant first: time (40), index (16), CRC-8 of both."""
    payload = ((int(time_ms) % TIME_MOD) << INDEX_BITS) | (int(index) % INDEX_MOD)
    word = (payload << CRC_BITS) | _crc8(payload)
    return [(word >> (ROWS * COLUMNS - 1 - i)) & 1 for i in range(ROWS * COLUMNS)]


def decode_bits(bits):
    """(time_ms, index) from 64 bits, or None when the CRC does not match."""
    word = 0
    for bit in bits:
        word = (word << 1) | (1 if bit else 0)
    payload, crc = word >> CRC_BITS, word & 0xFF
    if _crc8(payload) != crc:
        return None
    return payload >> INDEX_BITS, payload & (INDEX_MOD - 1)


def draw_code(frame, time_ms, index):
    """Paint the code strip on top of a BGR or grey frame (in place); returns the frame."""
    cell = cell_size(frame.shape[1])
    bits = encode_bits(time_ms, index)
    for i, bit in enumerate(bits):
        row, col = divmod(i, COLUMNS)
        frame[row * cell:(row + 1) * cell, col * cell:(col + 1) * cell] = 255 if bit else 0
    return frame


def read_code(frame):
    """(time_ms, index) read from a frame's strip, or None when it does not read."""
    if frame is None or frame.ndim < 2 or frame.shape[1] < COLUMNS * 4:
        return None
    grey = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    cell = cell_size(grey.shape[1])
    if grey.shape[0] < ROWS * cell:
        return None
    inner = max(1, cell // 4)
    bits = []
    for i in range(ROWS * COLUMNS):
        row, col = divmod(i, COLUMNS)
        y0, x0 = row * cell + inner, col * cell + inner
        bits.append(grey[y0:y0 + cell - 2 * inner, x0:x0 + cell - 2 * inner].mean() >= 128)
    return decode_bits(bits)


def delay_ms(time_ms, now_ms):
    """Receive time minus the code's clock, ms (both modulo 2**40, so a wrap does not matter)."""
    return ((int(now_ms) - int(time_ms) + TIME_MOD // 2) % TIME_MOD) - TIME_MOD // 2


# -- the scene ------------------------------------------------------------------------------------------------
_TEXTURES = {}


def _texture(width, height):
    """A seeded camera-like background twice as wide as the frame (it pans), grey."""
    key = (width, height)
    if key not in _TEXTURES:
        rng = np.random.default_rng(7)
        noise = rng.integers(0, 256, size=(height, width * 2), dtype=np.uint8)
        coarse = cv2.resize(rng.integers(40, 216, size=(max(2, height // 24), max(2, width // 12)), dtype=np.uint8),
                            (width * 2, height), interpolation=cv2.INTER_CUBIC)
        texture = cv2.addWeighted(cv2.GaussianBlur(noise, (0, 0), 2.5), 0.35, coarse, 0.65, 0)
        _TEXTURES[key] = texture
    return _TEXTURES[key]


SCENE_ENV = 'FRAMEGUARD_BENCH_SCENE'   # S12 U1: 'drive' = the driving scene below (camera and checker alike)
DRIVE_CYCLE = 600                       # frames: 40 s at 15 fps


def _drive_phase(index):
    """S12 U1 'drive' scene, a 600-frame cycle: 0-149 driving (pan 2 px/frame), 150-224 a fast turn (16 px/frame),
    225-299 a plain wall, 300-449 driving with a sudden light change at 300 and back at 375, 450-599 driving."""
    k = index % DRIVE_CYCLE
    if 150 <= k < 225:
        return 'turn', k
    if 225 <= k < 300:
        return 'wall', k
    if 300 <= k < 375:
        return 'bright', k
    return 'drive', k


def render_scene(index, width, height):
    """The deterministic grey scene for frame `index` (without the code strip): a background that pans 2 px a
    frame and back, and three boxes moving on their own paths. Periodic in INDEX_MOD: the strip carries the
    index modulo 2**16, and the smear check re-renders from that. With FRAMEGUARD_BENCH_SCENE=drive (S12 U1) a fast
    turn, a plain wall and a sudden light change come in turn (_drive_phase)."""
    index = int(index) % INDEX_MOD
    texture = _texture(width, height)
    period = width                                     # the pan goes `width` px right, then back
    drive = os.environ.get(SCENE_ENV) == 'drive'
    phase = _drive_phase(index)[0] if drive else 'drive'
    travel = 2 * index
    if drive:                                          # the turn adds 14 px a frame on top of the 2
        turned = min(75, max(0, index % DRIVE_CYCLE - 150))
        travel += 14 * (75 * (index // DRIVE_CYCLE) + turned)
    step = travel % (2 * period)
    offset = step if step < period else 2 * period - step
    frame = np.ascontiguousarray(texture[:, offset:offset + width])
    if phase == 'wall':
        frame[:] = 128                                 # a plain wall: nothing but the boxes moves
    elif phase == 'bright':
        frame = cv2.convertScaleAbs(frame, alpha=1.0, beta=70)     # the sun comes out
    for k, (speed, shade, size) in enumerate(((3.0, 250, 0.16), (5.0, 15, 0.10), (2.0, 200, 0.22))):
        w = max(4, int(width * size))
        h = max(4, int(height * size * 1.2))
        travel_x = max(1, width - w)
        travel_y = max(1, height - h)
        px = int(index * speed + k * 97) % (2 * travel_x)
        py = int(index * speed * 0.6 + k * 53) % (2 * travel_y)
        x = px if px < travel_x else 2 * travel_x - px
        y = py if py < travel_y else 2 * travel_y - py
        frame[y:y + h, x:x + w] = shade
    return frame


def render_frame(index, width, height, time_ms, label=True):
    """A BGR frame for the bench camera: the scene, the code strip, and a readable clock under it."""
    grey = render_scene(index, width, height)
    draw_code(grey, time_ms, index)
    frame = cv2.cvtColor(grey, cv2.COLOR_GRAY2BGR)
    if label:
        seconds = (int(time_ms) // 1000) % 86400
        text = '{:02d}:{:02d}:{:02d}.{:03d}  #{}'.format(seconds // 3600, seconds // 60 % 60, seconds % 60,
                                                         int(time_ms) % 1000, int(index) % INDEX_MOD)
        scale = max(0.4, width / 1280.0)
        y = strip_height(width) + int(28 * scale) + 4
        cv2.putText(frame, text, (6, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), max(2, int(4 * scale)),
                    cv2.LINE_AA)
        cv2.putText(frame, text, (6, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255), max(1, int(2 * scale)),
                    cv2.LINE_AA)
    return frame


def _thumb(grey, width):
    height = max(BLOCKS[1], int(round(grey.shape[0] * THUMB_WIDTH / float(width))))
    return cv2.resize(grey, (THUMB_WIDTH, height), interpolation=cv2.INTER_AREA).astype(np.float32)


def smear_score(frame, index):
    """Largest block mean |difference| (0..255) between `frame` below its strip (and the clock text) and the
    scene drawn for `index`; > SMEAR_BLOCK_MAD means the frame shows damage."""
    grey = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    height, width = grey.shape[:2]
    top = strip_height(width) + int(40 * max(0.4, width / 1280.0)) + 8     # skip the strip and the clock text
    expected = render_scene(index, width, height)
    got, want = _thumb(grey[top:], width), _thumb(expected[top:], width)
    diff = np.abs(got - want)
    rows, cols = BLOCKS[1], BLOCKS[0]
    h, w = diff.shape
    worst = 0.0
    for r in range(rows):
        for c in range(cols):
            block = diff[r * h // rows:(r + 1) * h // rows, c * w // cols:(c + 1) * w // cols]
            if block.size:
                worst = max(worst, float(block.mean()))
    return worst


def damaged_share(frame, index):
    """S12 U1: the share (0..1) of the 16 x 9 blocks below the strip that differ from the scene drawn for `index`
    by more than SMEAR_BLOCK_MAD: 0 = clean, 1 = ruined as a whole."""
    grey = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    height, width = grey.shape[:2]
    top = strip_height(width) + int(40 * max(0.4, width / 1280.0)) + 8
    expected = render_scene(index, width, height)
    diff = np.abs(_thumb(grey[top:], width) - _thumb(expected[top:], width))
    rows, cols = BLOCKS[1], BLOCKS[0]
    h, w = diff.shape
    off = total = 0
    for r in range(rows):
        for c in range(cols):
            block = diff[r * h // rows:(r + 1) * h // rows, c * w // cols:(c + 1) * w // cols]
            if block.size:
                total += 1
                off += float(block.mean()) > SMEAR_BLOCK_MAD
    return off / total if total else 0.0


def is_smeared(frame, code=None):
    """True when the frame's code does not read or the frame differs from its expected scene."""
    code = read_code(frame) if code is None else code
    if code is None:
        return True
    return smear_score(frame, code[1]) > SMEAR_BLOCK_MAD
