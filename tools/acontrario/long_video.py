"""Two long videos out of real pictures, and objects pasted into their last five minutes.

M, the mosaic: four tiles of 160 x 120 px cut out at their own size where no object ever passes, branches, snow, water and a
fountain in one standing picture. S, the street of the user as it is. Minutes 0-15 only teach; minutes 15-20 are the exam, clean
and in versions with 60 objects each. What is behind minute 18, and the versions 4 and 5, stay sealed until the end.
"""
import json
import zlib
from dataclasses import dataclass, field

import cv2
import numpy as np

from tools import track_bench, track_real
from tools.acontrario import clips
from tools.opt import cdnet, compose, encode, sprites

LONG = track_real.ROOT / 'datasets' / 'long'
WIDTH, HEIGHT, FPS = 320, 240, 15
TILE = (160, 120)
COUNT, LEARN, WORK_UNTIL = 18000, 13500, 16200             # frames: 20 min, 15 min, 18 min
NEVER_OPEN = ('v4', 'v5')                                  # versions that are sealed from their beginning on
LEAD = 900                                                 # the model starts one minute before the exam piece
EXAM, SEALED_FROM = COUNT - LEARN, WORK_UNTIL - LEARN      # counted from minute 15
STREET_START_S = 600
STREET_TILE = (0, 0, 160, 120)                             # trees before the sky and the far edge of the wood; the road is below
LEAVES = {'S': (20, 30, 200, 130), 'M': (0, 20, 160, 120)}
TILES = (('snow', 'badWeather/snowFall', (160, 0)), ('water', 'dynamicBackground/boats', (0, 120)), ('fountain', 'dynamicBackground/fountain01', (160, 120)))

OBJECTS, OBJECTS_SEALED, AT_ONCE, STOPPING = 60, 24, 3, 8
HEIGHTS = ((18, 30), (30, 60))                             # px, one half each
CONTRASTS = (1.0, 0.5, 0.3)
STOP_S = 3


# -- pictures

def there_and_back(n, frames, rng, shortest=FPS):
    """Picture numbers out of n: forward and backward, turning at random places, never a jump."""
    out, i, step, left = [], int(rng.integers(n)), 1, int(rng.integers(shortest, 3 * shortest))
    while len(out) < frames:
        out.append(i)
        if left <= 0 or not 0 <= i + step < n:
            step, left = -step, int(rng.integers(shortest, max(shortest + 1, n)))
        if 0 <= i + step < n:
            i += step
        left -= 1
    return np.array(out)


def material(n, rng):
    """Picture numbers for all 20 minutes: the first 60 % of the pictures, the next 20 %, the last 20 %, each for its own part."""
    a, b = int(.6 * n), int(.8 * n)
    return np.concatenate([there_and_back(a, LEARN, rng), a + there_and_back(b - a, WORK_UNTIL - LEARN, rng),
                           b + there_and_back(n - b, COUNT - WORK_UNTIL, rng)])


def free_place(busy, size):
    """The largest box up to ``size`` (width, height) without a busy pixel; of equal ones the upper left one."""
    total = cv2.integral(busy.astype(np.uint8))
    rows, cols = busy.shape
    best = (0, 0, 0, 0)
    for height in range(min(size[1], rows), 0, -1):
        if height * size[0] <= (best[2] - best[0]) * (best[3] - best[1]):
            break
        for width in range(min(size[0], cols), 0, -1):
            if width * height <= (best[2] - best[0]) * (best[3] - best[1]):
                break
            inside = total[height:, width:] - total[:-height, width:] - total[height:, :-width] + total[:-height, :-width]
            free = np.argwhere(inside == 0)
            if len(free):
                y, x = free[0]
                best = int(x), int(y), int(x) + width, int(y) + height
                break
    return best


def tile_of(picture, place, size=TILE):
    """The place cut out at its own size; what is missing is mirrored, so that the seam has no edge."""
    part = picture[place[1]:place[3], place[0]:place[2]]
    return cv2.copyMakeBorder(part, 0, size[1] - part.shape[0], 0, size[0] - part.shape[1], cv2.BORDER_REFLECT_101)


def marked(video):
    """(native frames of the marked part, where the ground truth ever shows an object, a shadow or something unknown)"""
    name = video.replace('/', '_')
    row = next(row for row in track_real.clip_rows([name]))
    source = cdnet.Video(video)
    step = clips.read_json(track_real.CLIPS / row['gt'])['step']
    row = clips.answered(row, video, step)
    natives = source.stepped(step)[row['eval_first'] - 1:row['eval_last']]
    busy = None
    for native in natives:
        level = source.gt(native)
        busy = level > 0 if busy is None else busy | (level > 0)
    busy[:3], busy[-3:], busy[:, :3], busy[:, -3:] = True, True, True, True                # some cameras have a dark rim
    size = WIDTH, int(round(busy.shape[0] * WIDTH / busy.shape[1]))
    return source, natives, cv2.resize(busy.astype(np.uint8) * 255, size, interpolation=cv2.INTER_AREA) > 0


def tiles(video):
    """(pictures of the tile, its place in the source)"""
    source, natives, busy = marked(video)
    place = free_place(busy, TILE)
    return np.array([tile_of(track_bench.small(source.frame(native)), place) for native in natives]), place


def painted(picture):
    """The street without the two plates that the program itself writes on the recorded screen at times (S21 knew the upper one)."""
    out = picture[:HEIGHT].copy()
    out[:29, 192:], out[225:, 250:] = (230, 230, 210), (60, 70, 60)
    return out


def street(first, last):
    from tools import false_alerts
    for picture in false_alerts.street_frames(STREET_START_S + first / FPS, (last - first) / FPS):
        yield painted(picture)


class Mosaic:
    def __init__(self):
        LONG.mkdir(parents=True, exist_ok=True)
        self.parts, self.about = [], {}
        for name, video, corner in TILES:
            pictures, place = tiles(video)
            order = material(len(pictures), np.random.default_rng(zlib.crc32(name.encode())))
            self.parts.append((pictures, order, corner))
            self.about[name] = {'from': video, 'place': place, 'pictures': len(pictures),
                                'turns': (np.flatnonzero(np.diff(np.sign(np.diff(order)))) + 1).tolist()}

    def frames(self, first, last):
        for index, picture in enumerate(street(first, last), start=first):
            out = np.zeros((HEIGHT, WIDTH, 3), np.uint8)
            out[:TILE[1], :TILE[0]] = tile_of(picture, STREET_TILE)
            for pictures, order, (x, y) in self.parts:
                out[y:y + TILE[1], x:x + TILE[0]] = pictures[order[index]]
            noise = np.random.default_rng(index).integers(-2, 3, out.shape, np.int16)
            yield np.clip(out + noise, 0, 255).astype(np.uint8)


# -- objects

@dataclass(frozen=True)
class Look:
    """What can be pasted: its kind and the shape of it."""
    kind: str                            # person, vehicle
    width: float
    height: float
    sprite: object = None


@dataclass
class Pasted:
    look: Look
    kind: str                            # person, car, truck
    height: float
    contrast: float
    speed: float                         # m/s
    positions: list
    stops: bool
    start: int = 0                       # counted from minute 15
    seed: int = 0
    boxes: dict = field(default_factory=dict)


def _way(rng, kind, look, height, stops, leaves, longest):
    """(speed, positions) of a way through the picture that takes at most ``longest`` frames."""
    width = height * look.width / look.height
    size, metres = (height, compose.CLASSES['person'][1]) if kind == 'person' else (max(width, height), compose.CLASSES[kind][1])
    for _ in range(1000):
        walks = kind == 'person' and rng.random() < compose.WALK_SHARE
        speed = float(rng.uniform(*(compose.WALK_SPEED if walks else compose.CLASSES[kind][3])))
        step = compose.px_per_frame(speed, size, metres, FPS)
        begin, velocity = compose._edge_path(rng, WIDTH, HEIGHT, max(width, height) / 2, step)
        if stops:                                          # through a place behind the leaves, and a rest there
            target = rng.uniform(leaves[0], leaves[2]), rng.uniform(leaves[1], leaves[3])
            way = np.hypot(target[0] - begin[0], target[1] - begin[1])
            velocity = (target[0] - begin[0]) * step / way, (target[1] - begin[1]) * step / way
        positions = compose._walk(begin, velocity, WIDTH, HEIGHT, max(width, height) / 2)
        if stops:
            middle = min(range(len(positions)), key=lambda i: np.hypot(positions[i][0] - target[0], positions[i][1] - target[1]))
            positions[middle:middle] = [positions[middle]] * int(STOP_S * FPS)
        if 8 <= len(positions) <= longest:
            return speed, positions
    raise ValueError('no way short enough')


def plan(version, bank, leaves=LEAVES['S']):
    """60 objects of one version: half of them lower than 30 px, a third each with full, half and 0.3 contrast, never more than
    three at once, nobody both before and behind minute 18."""
    rng = np.random.default_rng(1000 + version)
    heights = [float(rng.uniform(*HEIGHTS[i % 2])) for i in range(OBJECTS)]
    contrasts = [CONTRASTS[i % 3] for i in range(OBJECTS)]
    rng.shuffle(heights)
    rng.shuffle(contrasts)
    stops = set(rng.choice(OBJECTS, STOPPING, replace=False).tolist())
    kinds = {'person': ['person'], 'vehicle': ['car', 'car', 'truck']}
    sorts = sorted({look.kind for look in bank})
    out = []
    parts = ((0, SEALED_FROM, OBJECTS - OBJECTS_SEALED), (SEALED_FROM, EXAM, OBJECTS_SEALED))
    for begin, end, count in parts:
        for lane in range(AT_ONCE):
            mine, room = [], end - begin
            for _ in range(count // AT_ONCE):
                number = len(out) + len(mine)
                sort = sorts[int(rng.integers(len(sorts)))]
                looks = [look for look in bank if look.kind == sort]
                look, kind = looks[int(rng.integers(len(looks)))], str(rng.choice(kinds[sort]))
                speed, positions = _way(rng, kind, look, heights[number], number in stops, leaves, room // 3)
                mine.append(Pasted(look, kind, heights[number], contrasts[number], speed, positions, number in stops, seed=number))
            while sum(len(p.positions) for p in mine) > room * .95:          # too long together: the longest one takes another way
                longest = max(mine, key=lambda p: len(p.positions))
                longest.speed, longest.positions = _way(rng, longest.kind, longest.look, longest.height, longest.stops, leaves,
                                                        len(longest.positions) - 1)
            gaps = rng.dirichlet(np.ones(len(mine) + 1)) * (room - sum(len(p.positions) for p in mine))
            at = begin
            for p, gap in zip(mine, gaps):
                p.start = at + int(gap)
                at = p.start + len(p.positions)
            out += mine
    return out


def draw(picture, rgba, cx, cy, contrast, behind_leaves=False):
    """Into the picture, in place; which pixels show the object, or None. Its colour is mixed with the mean colour of the place."""
    rows, cols = picture.shape[:2]
    x, y = int(round(cx - rgba.shape[1] / 2)), int(round(cy - rgba.shape[0] / 2))
    x1, y1, x2, y2 = max(0, x), max(0, y), min(cols, x + rgba.shape[1]), min(rows, y + rgba.shape[0])
    if x1 >= x2 or y1 >= y2:
        return None
    part, place = rgba[y1 - y:y2 - y, x1 - x:x2 - x], picture[y1:y2, x1:x2]
    alpha = part[..., 3].astype(np.float32) / 255
    if not (alpha > .5).any():
        return None
    if behind_leaves:                                      # what is darker than its surroundings is a leaf before the object
        gray = cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY).astype(np.float32)
        alpha = alpha * (gray >= cv2.blur(gray, (15, 15)))[y1:y2, x1:x2]
    behind = place[part[..., 3] > 127].mean(0)
    colour = contrast * part[..., :3] + (1 - contrast) * behind
    picture[y1:y2, x1:x2] = np.clip(np.rint(place * (1 - alpha[..., None]) + colour * alpha[..., None]), 0, 255).astype(np.uint8)
    drawn = np.zeros((rows, cols), bool)
    drawn[y1:y2, x1:x2] = alpha > .5
    return drawn


def bank():
    return [Look(s.kind, s.meta['width'], s.meta['height'], s) for s in sprites.load_bank('tune')]


def with_objects(frames, first, objects, leaves):
    """The pictures from ``first`` (counted from minute 15, may be negative) with the objects in them; fills their boxes, frames from 1."""
    images = {id(p): compose.sprite_images(p.look.sprite, p.height if p.kind == 'person' else p.height * max(1, p.look.width / p.look.height),
                                           True, p.positions[-1][0] - p.positions[0][0], np.random.default_rng(p.seed)) for p in objects}
    for number, picture in enumerate(frames):
        at = first + number
        for p in objects:
            i = at - p.start
            if not 0 <= i < len(p.positions):
                continue
            (x0, y0), (x, y) = p.positions[max(0, i - 1)], p.positions[i]
            rgba = compose.motion_blur(images[id(p)](i if (x0, y0) != (x, y) else 0), x - x0, y - y0)
            hidden = p.stops and leaves[0] <= x <= leaves[2] and leaves[1] <= y <= leaves[3]
            drawn = draw(picture, rgba, x, y, p.contrast, hidden)
            if drawn is not None and drawn.sum() >= compose.MIN_VISIBLE_PX:
                ys, xs = np.nonzero(drawn)
                p.boxes[number + 1] = [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]
        yield picture


# -- files

def source(video):
    """(first, last) -> pictures"""
    return street if video == 'S' else Mosaic().frames


def write_whole(video):
    """All 20 minutes, without objects of ours."""
    LONG.mkdir(parents=True, exist_ok=True)
    if video == 'M':
        mosaic = Mosaic()
        clips.write_json(LONG / 'M.json', mosaic.about)
        frames = mosaic.frames
    else:
        frames = street
    _encode(frames(0, COUNT), LONG / '{}.mp4'.format(video))


def write_piece(video, version, sealed=False, frames=None):
    """Minute 14 to 18 (``sealed``: to 20) without objects (version 0) or with those of the version."""
    last = EXAM if sealed else SEALED_FROM
    objects = [p for p in plan(version, bank(), LEAVES[video]) if sealed or p.start < SEALED_FROM] if version else []
    name = piece(video, version, sealed)
    pictures = with_objects((frames or source(video))(LEARN - LEAD, LEARN + last), -LEAD, objects, LEAVES[video])
    _encode(pictures, LONG / (name + '.mp4'))
    about = [{'id': 's{}_{:02d}'.format(version, n), 'kind': p.kind, 'height': round(p.height, 1), 'contrast': p.contrast, 'speed': round(p.speed, 2),
              'stops': p.stops, 'sprite': p.look.sprite.meta['video'], 'boxes': p.boxes} for n, p in enumerate(objects) if p.boxes]
    clips.write_json(LONG / (name + '.json'), about)


def piece(video, version, sealed=False):
    return '{}_{}{}'.format(video, 'v{}'.format(version) if version else 'clean', '_sealed' if sealed else '')


def _encode(frames, path):
    part = path.with_name(path.stem + '.part.mp4')
    encode.write_h264(frames, part, FPS)
    part.replace(path)


def read_objects(name):
    return json.loads((LONG / (name + '.json')).read_text(encoding='utf-8'))
