"""Every row of the table on every clip, why each object was missed, and the border of missed objects against false alerts."""
import hashlib
import pickle
from dataclasses import dataclass, replace

import numpy as np

from tools.acontrario import rows, store, truth
from tools.acontrario.scene import SceneOptions, Seen, limit

NEAR = 2                                  # px around an object in which a part of the mask still belongs to it


@dataclass(frozen=True)
class Setting:
    colour: object = 25                   # the colour threshold of SuBSENSE; 'author' for the authors' own values
    smallest: int = 80
    looks: str = 'hand'
    tracker: tuple = ()                   # ((name, value), ...) where it is not the preset's
    scene: SceneOptions = SceneOptions()
    rule: rows.Rule = rows.Rule()

    def key(self):
        """What the scores depend on; the rule acts behind them."""
        return hashlib.sha1(self.spoken().encode()).hexdigest()[:12]

    def recorded(self, clip):
        return store.Recorded(clip, self.colour, self.smallest, self.looks, self.tracker)

    def spoken(self):
        """Its values, those of the scene only where they are not the usual ones."""
        def other(values, about=''):
            for name, field in values.__dataclass_fields__.items():
                value = getattr(values, name)
                if name != 'gmm' and value != field.default:
                    yield '{}{}={!r}'.format(about, name, value)
        named = ['{}={!r}'.format(name, getattr(self, name)) for name in ('colour', 'smallest', 'looks')]
        named += ['{}={!r}'.format(*each) for each in self.tracker]
        return ' '.join([*named, *other(self.scene), *other(self.scene.gmm, 'gmm.')])

    def but(self, **changes):
        """The same with other values; those of the rule are found by their name."""
        rule = {k: v for k, v in changes.items() if k in rows.Rule.__dataclass_fields__ and k != 'scene'}
        rest = {k: v for k, v in changes.items() if k not in rule}
        return replace(self, rule=replace(self.rule, **rule), **rest)


# -- one clip

def judged(clip, setting):
    path = clip.folder / 'judged_{}_{}{}.pkl'.format(setting.colour, setting.smallest, ''.join('_{}{}'.format(*each) for each in setting.tracker))
    sights = store.sights_in(clip, store.LOOKS[setting.looks][0], setting.colour, setting.smallest, setting.tracker)
    if path.exists():
        kind, hit, covers = pickle.loads(path.read_bytes())
        return truth.Judged(sights, clip.truth, kind, hit, covers)
    masks = store.masks(clip, setting.colour)
    got = truth.judge(sights, clip.truth, lambda index: masks[index])
    path.write_bytes(pickle.dumps((got.kind, got.hit, got.covers), protocol=5))
    return got


def live(clip, setting):
    """Scores of a live run from the first frame on."""
    path = clip.folder / 'seen_{}.npz'.format(setting.key())
    if not path.exists():
        store.extract(clip, setting.looks, [(setting.colour, setting.smallest)])
        keep(path, store.watch(setting.recorded(clip), setting.scene)[0])
    return kept(path)


@dataclass
class Learned:
    """What a scene had taught at one moment, frozen."""
    scene: object
    sights: object                        # of the time it learned
    seen: Seen
    until: float                          # seconds of the clip

    def factor(self, rule):
        """How much the limits are raised, from the noise tracks of that time."""
        return float(rows.noise_factor(self.sights, self.seen, rule, [self.until])[0])


def learn(recorded, setting, begin, lengths, last=None):
    """({seconds of learning: Learned}, scores) of one run that starts at the second ``begin`` and ends behind the longest time, or at
    the frame ``last``."""
    fps = recorded.clip.fps
    first = int(round(begin * fps))
    last = last or min(recorded.clip.count, first + int(round((max(lengths) + 1) * fps)))
    seen, frozen = store.watch(recorded, setting.scene, first, last, lengths)
    mine = store.cut(recorded.sights, first, last)
    return {seconds: Learned(scene, mine, seen, begin + seconds) for seconds, scene in frozen.items()}, seen


def ask(recorded, learned):
    """Scores of every sight of an exam piece; nothing is learned from it."""
    return learned.scene.see(0.0, recorded.batch(0, recorded.clip.count))


def keep(path, seen):
    with open(path.with_suffix('.part'), 'wb') as sink:
        np.savez(sink, x=seen.x, rank=seen.rank, noise=seen.noise, known=seen.known)
    path.with_suffix('.part').replace(path)


def kept(path):
    with np.load(path) as data:
        return Seen(*(data[name] for name in ('x', 'rank', 'noise', 'known')))


# -- why

def why_missed(name, sights, seen, found, mask_of, rule, factor, row='E'):
    """The first step that lost the object: the mask, the size, the track, a contrario, CUSUM; None if nothing did."""
    objects = found.truth.gt['objects']
    event = next(e for number, e in found.events if number == name)
    largest = 0
    for frame in range(event['first_object_frame'], min(event['last_frame'], sights.count) + 1):
        for box in (o for o in objects.get(str(frame), ()) if o[4] == name):
            x1, y1, x2, y2 = (int(round(v)) for v in box[:4])
            part = mask_of(frame - 1)[max(0, y1 - NEAR):y2 + NEAR, max(0, x1 - NEAR):x2 + NEAR]
            largest = max(largest, int((part > 0).sum()))
    mine = [i for i, covers in enumerate(found.covers) if name in covers or found.hit[i] == name]
    if not mine:
        return 'blob too small' if largest else 'not in the mask'
    tracks = set(sights.track[mine].tolist())
    alerts = rows.decide(sights, seen, rule, factor, chosen=('A', 'B', 'C', row))
    last = {t: sights.frame[mine][sights.track[mine] == t].max() for t in tracks}
    passed = {key: any(t in alerts[key] and alerts[key][t] <= last[t] for t in tracks) for key in alerts}
    if not passed['A']:
        return 'track broke'
    if passed[row]:
        return None
    return 'CUSUM' if passed['B'] else 'a contrario'


def evidence(sights, seen, rule, factor, track, frame):
    """What was known about a track at the frame: sights so far, x, c_f, U, noise sights, C / h_T, phase."""
    order = rows.Order(sights)
    share = rows.over_limit(order, seen.rank[order.by_track], rule)
    here = np.flatnonzero((order.track == track) & (order.frame <= frame))
    i = order.by_track[here[-1]]
    raised = factor[i] if np.ndim(factor) else factor
    phase = 'no model' if np.isnan(seen.x[i]) else 'little noise' if seen.known[i] < rule.least else 'full'
    return {'track': int(track), 'frame': int(frame) + 1, 'box': sights.box[i].tolist(), 'sights': len(here), 'x': round(float(seen.x[i]), 2),
            'c_f': round(float(limit(rule.of_noise(seen.noise)[i], seen.known[i], rule.factor, rule.scene)), 2), 'U': round(float(seen.rank[i]), 3),
            'm': int(seen.known[i]), 'C/h': round(float(share[here[-1]] / raised), 2), 'phase': phase}


# -- the border

def border(points):
    """Of (name, missed, false): for every number of missed objects the fewest false alerts that go with it, without what is worse in
    both."""
    kept = []
    for point in sorted(points, key=lambda p: (p[1], p[2])):
        if not kept or point[2] < kept[-1][2]:
            kept.append(point)
    return kept


def proposed(points, objects, hours, most_missed=None, price=20.0):
    """From the fewest false alerts along the border towards fewer missed ones, while one percentage point costs at most ``price``
    more false alerts an hour. ``most_missed``: only points that miss no more than that."""
    walk = border([p for p in points if most_missed is None or p[1] <= most_missed])[::-1]
    here = walk[0]
    for point in walk[1:]:
        won = (here[1] - point[1]) / objects * 100
        if (point[2] - here[2]) / hours > price * won:
            break
        here = point
    return here


def summed(results):
    """Of {clip: score}: (missed, objects, false)."""
    objects = [o for each in results.values() for o in each['objects']]
    return sum(not o['shown'] for o in objects), len(objects), sum(len(each['false']) for each in results.values())
