"""The work data of section 6: every row on every clip, sums, targets. What is sealed has no name here."""
import json
import pickle
from dataclasses import dataclass

from tools.acontrario import bare, clips, evaluate, pipeline, rows, store, truth
from tools.acontrario.scene import SceneOptions

CDNET = tuple(clips.CAUSES)
STREET = 'S'                                           # live, minutes 0-18
CLEAN = ('S_clean', 'M_clean')
WITH_OBJECTS = tuple('{}_v{}'.format(video, version) for version in (1, 2, 3) for video in 'SM')
DRAWN = ('hand', 'light')
LEARNED_S = 900
SHARE, SHARE_OF_ONE, FEW = .05, .20, 2                 # target 2

USUAL = evaluate.Setting()                             # the bare rows A, A15 and C of the table: SuBSENSE as in our presets
START = evaluate.Setting()                             # E as the task starts: 5 x median, C above 2 h
# what the rounds of section 6 came to: E+
_LIMITS = SceneOptions(side='smaller', limit_range=(.35, 2.5), limit_first=.8, limit_least=5)
BEST = evaluate.Setting(smallest=60, looks='lit', tracker=(('tracker_max_age', 10),), scene=SceneOptions(side='smaller'),
                        rule=rows.Rule(factor=.9, level=.95, soft=99.0, k=.5, arl=50, least=30, scene=_LIMITS))
CALM = BEST.but(smallest=80, soft=2.0)                 # behind the masks of our preset: B, C, D, the soft form E and F of the table


# -- scores

def learned(video, setting, lengths=(LEARNED_S,), begin=0):
    """{seconds: evaluate.Learned}, kept on the disk."""
    folder = clips.WORK / 'clips' / video
    paths = {length: folder / 'learned_{}_{}_{}.pkl'.format(setting.key(), begin, length) for length in lengths}
    if not all(path.exists() for path in paths.values()):
        clip, about = clips.long_clip(video), (setting.colour, setting.smallest)
        store.extract(clip, setting.looks, [about])
        found, seen = evaluate.learn(setting.recorded(clip), setting, begin, lengths, None if begin else clip.count)
        if not begin:                                  # the same run is the live one
            evaluate.keep(clip.folder / 'seen_{}.npz'.format(setting.key()), seen)
        for length, each in found.items():
            with bare.whole_file(paths[length]) as sink:
                pickle.dump(each, sink, protocol=5)
    return {length: pickle.loads(path.read_bytes()) for length, path in paths.items()}


def asked(name, setting, length=LEARNED_S, begin=0, lengths=None):
    """(judged sights, scores, Learned) of an exam piece after so many seconds of learning. ``lengths``: others that are wanted of the
    same run."""
    clip = clips.any_clip(name)
    known = learned(name[0], setting, lengths or (length,), begin)[length]
    path = clip.folder / 'asked_{}_{}_{}.npz'.format(setting.key(), begin, length)
    if not path.exists():
        store.extract(clip, setting.looks, [(setting.colour, setting.smallest)])
        evaluate.keep(path, evaluate.ask(setting.recorded(clip), known))
    return evaluate.judged(clip, setting), evaluate.kept(path), known


def prepared(name, setting):
    """[(judged sights, scores, factor or None for live)]: everything but the decision."""
    if name in DRAWN:
        return [(evaluate.judged(clip, setting), evaluate.live(clip, setting), None) for clip in clips.drawn_clips(name)]
    if name[:2] in ('S_', 'M_'):
        found, seen, known = asked(name, setting)
        return [(found, seen, known)]
    clip = clips.any_clip(name)
    return [(evaluate.judged(clip, setting), evaluate.live(clip, setting), None)]


def plain(name, setting, needed=rows.SEEN):
    """The score of the bare rule alone: ``needed`` sights. Nothing has to be learned for it."""
    out = {'false': [], 'shadow': [], 'objects': []}
    for number, clip in enumerate(clips.drawn_clips(name) if name in DRAWN else [clips.any_clip(name)]):
        found = evaluate.judged(clip, setting)
        _add(out, found.score(bare.counted(found.sights, needed)), number if name in DRAWN else None)
    return out


def scored(name, setting, chosen=rows.ROWS, ready=None):
    """{row: score} of one name; the clips of a bench are put together."""
    out = {row: {'false': [], 'shadow': [], 'objects': []} for row in chosen}
    for number, (found, seen, known) in enumerate(ready or prepared(name, setting)):
        factor = None if known is None else known.factor(setting.rule)
        about = found.truth
        proof = bare.proofs(found.sights, bool(about.row['night']), about.size, **dict(setting.tracker)) if 'F' in chosen else None
        for row, alerts in rows.decide(found.sights, seen, setting.rule, factor, chosen, proof).items():
            _add(out[row], found.score(alerts), number if name in DRAWN else None)
    return out


def reasons(name, setting, row='E'):
    """A line for every false alert and every missed object of a clip: what was known, and the first step that decided wrongly."""
    lines, clip = [], None if name in DRAWN else clips.any_clip(name)
    for number, (found, seen, known) in enumerate(prepared(name, setting)):
        drawn = clip or list(clips.drawn_clips(name))[number]
        sights, rule, masks = found.sights, setting.rule, store.masks(drawn, setting.colour)
        factor = rows.live_factor(sights, seen, rule) if known is None else known.factor(rule)
        alerts = rows.decide(sights, seen, rule, factor, (row,))[row]
        score = found.score(alerts)
        for frame, track in score['false']:
            lines.append('false {}'.format(evaluate.evidence(sights, seen, rule, factor, track, frame - 1)))
        for each in (o for o in score['objects'] if not o['shown']):
            step = evaluate.why_missed(each['id'], sights, seen, found, masks.__getitem__, rule, factor, row)
            last = {int(sights.track[i]): int(sights.frame[i]) for i in range(len(sights)) if found.hit[i] == each['id'] or each['id'] in found.covers[i]}
            lines.append('missed {} {} frames {}-{}: {} {}'.format(each['id'], each['kind'], each['first'], each['last'], step,
                                                                   [evaluate.evidence(sights, seen, rule, factor, *item) for item in last.items()]))
    return lines


def _add(into, more, number):
    into['false'] += more['false']
    into['shadow'] += more['shadow']
    into['objects'] += more['objects'] if number is None else [dict(o, id='{}:{}'.format(number, o['id'])) for o in more['objects']]


def ours(name):
    """The score of row G."""
    if name in DRAWN:
        path = clips.WORK / 'clips' / 'whole_{}.json'.format(name)          # of obvious_bench, whose clips these are
        found = json.loads(path.read_text(encoding='utf-8'))
        return {'false': [(0, i) for i, r in enumerate(found) for _ in range(r.get('false', r['alerts']))], 'shadow': [],
                'objects': [{'id': '{}:s1'.format(i), 'shown': r['delay_s'] is not None, 'tta_s': r['delay_s']} for i, r in enumerate(found) if name == 'hand']}
    clip = clips.any_clip(name)
    sights, alerts, _about = pipeline.stored(clip)
    masks = None
    if clip.truth.pixels is not None:
        from tools import track_real
        masks = track_real.masks(clip.about['row'], 'subsense', track_real.CACHE)
    return truth.judge(sights, clip.truth, None if masks is None else lambda index: masks[index]).score(alerts)


# -- sums and targets

def group(name):
    return 'CDnet' if '/' in name else 'pasted' if '_v' in name else 'hands' if name == 'hand' else None


def counted(name):
    """Do its false alerts count? Pieces with objects only repeat those of the clean one, and S_clean is a part of S."""
    return '/' in name or name in (STREET, 'M_clean') or name.endswith('_clean_sealed')


def sums(results):
    """{row: {'false', 'missed' and 'objects' per group, 'light'}} of {name: {row: score}}."""
    out = {}
    for name, each in results.items():
        for row, got in each.items():
            mine = out.setdefault(row, {'false': 0, 'missed': {}, 'objects': {}, 'light': 0})
            if name == 'light':
                mine['light'] += len(got['false'])
            elif counted(name):
                mine['false'] += len(got['false'])
            if group(name):
                mine['missed'][group(name)] = mine['missed'].get(group(name), 0) + sum(not o['shown'] for o in got['objects'])
                mine['objects'][group(name)] = mine['objects'].get(group(name), 0) + len(got['objects'])
    return out


def table(results):
    """Text: false alerts / missed objects, a line per name and a column per row."""
    chosen = list(dict.fromkeys(row for each in results.values() for row in each))
    lines = ['| {:30s} | objects | '.format('false / missed') + ' | '.join('{:>7s}'.format(row) for row in chosen) + ' |', '|---' * (len(chosen) + 2) + '|']
    for name, each in results.items():
        count = len(next(iter(each.values()))['objects'])
        lines.append('| {:30s} | {:7d} | '.format(name, count) + ' | '.join('{:>7s}'.format('{} / {}'.format(
            len(each[row]['false']), sum(not o['shown'] for o in each[row]['objects'])) if row in each else '-') for row in chosen) + ' |')
    total = sums(results)
    lines.append('| {:30s} | {:7d} | '.format('sum', sum(next(iter(total.values()))['objects'].values())) + ' | '.join('{:>7s}'.format(
        '{} / {}'.format(total[row]['false'], sum(total[row]['missed'].values()))) for row in chosen) + ' |')
    return '\n'.join(lines)


@dataclass
class Target:
    met: bool
    text: str


def targets(results, row='E', against='A'):
    """The first three of the four targets, for ``row`` against the bare one and against our pipeline G."""
    total = sums(results)
    mine, plain, whole = total[row], total[against], total['G']
    worse = [g for g in mine['missed'] if mine['missed'][g] > plain['missed'][g]]
    far = [name for name in results if counted(name)
           and len(results[name][row]['false']) > max(FEW, SHARE_OF_ONE * len(results[name][against]['false']))]
    missed = {key: sum(each['missed'].values()) for key, each in (('mine', mine), ('whole', whole))}
    return [Target(not worse, 'missed {} against {} of {}'.format(mine['missed'], against, plain['missed'])),
            Target(mine['false'] <= SHARE * plain['false'] and not far, 'false {} of {}, too many on {}'.format(mine['false'], plain['false'], far or 'none')),
            Target(missed['mine'] <= missed['whole'] and mine['false'] <= whole['false'],
                   'against G: missed {} / {}, false {} / {}'.format(missed['mine'], missed['whole'], mine['false'], whole['false']))]
