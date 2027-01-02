"""What is recorded once per clip and used by every row: masks, sights, the looks of their cells, the pictures to learn from."""
import contextlib
import os
import tempfile
from dataclasses import dataclass, replace

import cv2
import numpy as np

from tools.acontrario import bare, features
from tools.acontrario.scene import Batch, Part, Scene, SceneOptions, Schedule, Seen

COLOURS, SMALLEST = (25, 20, 15), (80, 40)
SHORT_S = 250                         # what starts later than the clip is only learned from for so long


@dataclass(frozen=True)
class View:
    make: object                      # gives the function picture -> rows x cols x numbers
    cell: int = features.CELL         # px
    grid: tuple = None                # of a picture that is stretched to a fixed size; then ``cell`` is not used
    base: str = None                  # the numbers of this view ...
    weights: object = None            # ... each times its weight, or all through a matrix; a function that gives them: read when needed


VIEWS = {'hand': View(lambda: features.hand_made), 'net': View(features.Network, features.NETWORK_CELL),
         'res1': View(lambda: features.ResNet(1), grid=(64, 64)), 'res2': View(lambda: features.ResNet(2), grid=(32, 32))}
VIEWS['raw'] = View(lambda: features.Network(axes=lambda numbers: numbers), features.NETWORK_CELL)               # all 24, for other axes
VIEWS['raw4'] = View(lambda: features.Network(axes=lambda numbers: numbers, cell=4), 4)                              # an earlier stage, 16
VIEWS['lit'] = replace(VIEWS['raw'], base='raw', weights=lambda: features.Axes.load(features.LIGHT_AXES).turn)
VIEWS['dim'] = replace(VIEWS['hand'], base='hand', weights=(.25, 1, 1, 1, 1, 1))
LOOKS = {'hand': ('hand',), 'dim': ('dim',), 'lit': ('lit',), 'net': ('net',), 'both': ('hand', 'net'), 'resnet': ('res1', 'res2')}


@contextlib.contextmanager
def own_folder():
    """pybgs writes its parameters into the app data folder: never the user's, and one per process."""
    before = os.environ.get('FRAMEGUARD_APP_DATA_DIR')
    with tempfile.TemporaryDirectory(prefix='acontrario_', ignore_cleanup_errors=True) as folder:
        os.environ['FRAMEGUARD_APP_DATA_DIR'] = folder
        try:
            yield
        finally:
            os.environ.pop('FRAMEGUARD_APP_DATA_DIR')
            if before is not None:
                os.environ['FRAMEGUARD_APP_DATA_DIR'] = before


def masks(clip, colour=None):
    """``colour``: the colour threshold; the one of our day preset means our preset, at night that of the night (None: the same);
    'author' for the authors' own values."""
    if colour == bare.model_settings(False)['subsense_min_color_dist_threshold']:
        colour = None
    settings = bare.model_settings(clip.night, **({'author': True} if colour == 'author' else {'colour': colour}))
    name = 'author' if colour == 'author' else settings['subsense_min_color_dist_threshold']
    with own_folder():
        return bare.record(clip.folder / 'masks_{}.pkl'.format(name), clip.frames, settings)[:clip.count]


def sights(clip, colour=25, smallest=80, cell=bare.CELL, **tracker):
    about = ''.join('_{}{}'.format(key, value) for key, value in sorted(tracker.items()))
    path = clip.folder / 'sights_{}_{}_{}{}.npz'.format(colour, smallest, cell, about)
    if not path.exists():
        bare.follow(masks(clip, colour), clip.fps, clip.night, smallest, cell, **tracker).save(path)
    return bare.Sights.load(path)


def stretched(sights_, size, grid):
    """The same sights in the cells of a picture of ``size`` stretched to ``grid``: cells covered by half, at least the fullest one."""
    cells, begin = [], [0]
    for i in range(len(sights_)):
        mask = np.zeros((size[1], size[0]), np.float32)
        for row, col in sights_.cells[sights_.begin[i]:sights_.begin[i + 1]].tolist():
            mask[row * bare.CELL:(row + 1) * bare.CELL, col * bare.CELL:(col + 1) * bare.CELL] = 1
        share = cv2.resize(mask, grid[::-1], interpolation=cv2.INTER_AREA)
        cells.append(np.argwhere(share >= min(.5, share.max())).astype(np.int16))
        begin.append(begin[-1] + len(cells[-1]))
    return bare.Sights(sights_.frame, sights_.track, sights_.box, sights_.area, np.array(begin, np.int64),
                       np.concatenate(cells) if cells else np.zeros((0, 2), np.int16), sights_.fps, tuple(grid), sights_.count)


def sights_in(clip, view, colour, smallest, tracker=()):
    about, tracker = VIEWS[view], dict(tracker)
    if not about.grid:
        return sights(clip, colour, smallest, about.cell, **tracker)
    path = clip.folder / 'sights_{}_{}_{}{}.npz'.format(colour, smallest, view, ''.join('_{}{}'.format(*each) for each in sorted(tracker.items())))
    if not path.exists():
        stretched(sights(clip, colour, smallest, **tracker), clip.size, about.grid).save(path)
    return bare.Sights.load(path)


def learned_frames(clip, options=SceneOptions(), begin=0):
    return Schedule.frames(options, clip.fps, begin, clip.count)


def _looks_path(clip, looks, colour, smallest, about=''):
    return clip.folder / 'looks_{}_{}_{}{}.npy'.format(looks, colour, smallest, about)


def extract(clip, looks='hand', chosen=None):
    for view in LOOKS[looks]:
        _extract(clip, VIEWS[view].base or view, chosen)


def _extract(clip, looks, chosen):
    """One pass over the pictures: the features of every sight's cells and of the pictures to learn from (in the first 5 s after
    each of ``clip.begins`` they are taken more often)."""
    chosen = chosen or [(colour, smallest) for colour in COLOURS for smallest in SMALLEST]
    wanted = {key: sights_in(clip, looks, *key) for key in chosen if not _looks_path(clip, looks, *key).exists()}
    pictures = clip.folder / 'pictures_{}.npy'.format(looks)
    numbers = sorted({index for begin in clip.begins for index in learned_frames(clip, begin=int(round(begin * clip.fps)))
                      if not begin or index < (begin + SHORT_S) * clip.fps})
    learn = not pictures.exists() and bool(clip.begins)
    if not wanted and not learn:
        return
    describe, unfinished = VIEWS[looks].make(), pictures.with_suffix('.part')
    at = {key: np.searchsorted(each.frame, np.arange(clip.count + 1)) for key, each in wanted.items()}
    out, kept, place = {key: [] for key in wanted}, None, {index: i for i, index in enumerate(numbers)}
    for index, frame in enumerate(clip.frames()):
        busy = [key for key in wanted if at[key][index] < at[key][index + 1]]
        if not busy and not (learn and index in place):
            continue
        cells = describe(frame)
        if learn and index in place:
            if kept is None:
                kept = np.lib.format.open_memmap(unfinished, mode='w+', dtype=np.float32, shape=(len(numbers), *cells.shape))
            kept[place[index]] = cells
        for key in busy:
            part = wanted[key].cells[wanted[key].begin[at[key][index]]:wanted[key].begin[at[key][index + 1]]]
            out[key].append(cells[part[:, 0], part[:, 1]])
    for key, each in out.items():
        _save(_looks_path(clip, looks, *key), np.concatenate(each) if each else np.zeros((0, 6), np.float32))
    if learn:
        _save(clip.folder / 'pictures_{}_frames.npy'.format(looks), np.array(numbers))
        kept.flush()
        del kept
        unfinished.replace(pictures)


def _save(path, values):
    with bare.whole_file(path) as sink:
        np.save(sink, values)


def weighed(looks, weights):
    if weights is None or not len(looks):
        return looks
    return looks @ weights if weights.ndim == 2 else looks * weights


class Recorded:
    """A clip at one sensitivity: in every view the looks of its sights and its pictures to learn from."""

    def __init__(self, clip, colour=25, smallest=80, looks='hand', tracker=()):
        self.clip, self.views, self.pictures, self.weights = clip, [], [], []
        for view in LOOKS[looks]:
            kept = VIEWS[view].base or view
            looks_ = np.load(_looks_path(clip, kept, colour, smallest))
            weights = VIEWS[view].weights() if callable(VIEWS[view].weights) else VIEWS[view].weights
            self.weights.append(None if weights is None else np.array(weights, np.float32))
            self.views.append((sights_in(clip, view, colour, smallest, tracker), weighed(looks_, self.weights[-1])))
            path = clip.folder / 'pictures_{}.npy'.format(kept)
            if path.exists():
                numbers = np.load(clip.folder / 'pictures_{}_frames.npy'.format(kept))
                self.pictures.append((np.load(path, mmap_mode='r'), {int(f): i for i, f in enumerate(numbers)}))
        self.cells = [(clip.size[0] / VIEWS[v].grid[1], clip.size[1] / VIEWS[v].grid[0]) if VIEWS[v].grid else (VIEWS[v].cell,) * 2
                      for v in LOOKS[looks]]

    @classmethod
    def of(cls, clip, sights_, looks, picture):
        """One view out of what is given instead of files; ``picture(index)``: the features of a picture to learn from."""
        out = cls.__new__(cls)
        out.clip, out.views, out.cells, out.picture = clip, [(sights_, looks)], None, lambda index: (picture(index),)
        return out

    @property
    def sights(self):
        return self.views[0][0]

    def picture(self, index):
        return tuple(weighed(pictures[at[index]], weights) for (pictures, at), weights in zip(self.pictures, self.weights))

    def batch(self, first, last):
        """The sights of the frames first ... last - 1."""
        a, b = np.searchsorted(self.sights.frame, (first, last))
        parts = []
        for each, looks in self.views:
            part = slice(each.begin[a], each.begin[b])
            parts.append(Part(each.begin[a:b + 1] - each.begin[a], each.cells[part], looks[part]))
        return Batch(self.sights.frame[a:b], self.sights.track[a:b], self.sights.box[a:b], tuple(parts))


def watch(recorded, options=SceneOptions(), begin=0, end=None, freeze_at=()):
    """(Seen of every sight, {seconds: the scene as it was known after learning that long}) of a live run over the frames
    begin ... end - 1."""
    clip = recorded.clip
    end, scene = end or clip.count, Scene([each.grid for each, _looks in recorded.views], clip.size, clip.fps, options, recorded.cells)
    parts, frozen, done, left = [], {}, begin, sorted(freeze_at)
    for index in learned_frames(clip, options, begin):
        if index >= end:
            break
        parts.append(scene.see(index / clip.fps, recorded.batch(done, index + 1)))
        scene.picture(index / clip.fps, recorded.picture(index))
        done = index + 1
        while left and index - begin >= left[0] * clip.fps - 1e-6:
            frozen[left.pop(0)] = scene.frozen()
    parts.append(scene.see(end / clip.fps, recorded.batch(done, end)))
    seen = Seen(*(np.concatenate([getattr(part, name) for part in parts]) for name in ('x', 'rank', 'noise', 'known')))
    return seen, frozen


def cut(sights_, first, last):
    """Only the sights of the frames first ... last - 1, as a clip of their own."""
    a, b = np.searchsorted(sights_.frame, (first, last))
    part = slice(sights_.begin[a], sights_.begin[b])
    return bare.Sights(sights_.frame[a:b], sights_.track[a:b], sights_.box[a:b], sights_.area[a:b], sights_.begin[a:b + 1] - sights_.begin[a],
                       sights_.cells[part], sights_.fps, sights_.grid, last)


__all__ = ['Recorded', 'cut', 'extract', 'masks', 'own_folder', 'sights', 'sights_in', 'stretched', 'watch']
