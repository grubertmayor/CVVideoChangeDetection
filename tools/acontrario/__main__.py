"""S22, the trial of a contrario and CUSUM behind bare SuBSENSE (docs/s22_progress.md).

    python -m tools.acontrario long S            # datasets/long/S.mp4, 20 min; M: the mosaic
    python -m tools.acontrario long S 1          # the exam piece with the objects of version 1; 0: without objects
    python -m tools.acontrario masks S_v1 25     # SuBSENSE once over a clip with the colour threshold 25; «hand», «light»: all drawn clips
    python -m tools.acontrario ours S_v1         # the whole program on it
    python -m tools.acontrario axes              # the axes of the network that ignore light, from the clips of the causes
    python -m tools.acontrario table shadow/cubicle S hand     # rows A-F with the final setting; --start: as the task starts
    python -m tools.acontrario why shadow/cubicle M_v1         # every false alert and every missed object, and the step that decided
    python -m tools.acontrario curve S           # the same exam after 5 s ... 15 min of learning
    python -m tools.acontrario live S_v1         # the exam piece while the scene goes on learning
    python -m tools.acontrario load M --alone    # ms per frame at real speed for 5 min; without --alone beside the learner
    python -m tools.acontrario sealed            # the sealed data, once; «sealed S_v4_sealed»: only makes the records of one name
    python -m tools.acontrario real run --part 1/3             # S23: E+ and G on the real videos with an empty scene, or only on those named
    python -m tools.acontrario real looks        # a picture per false alert that the eye has not judged, without a word about whose it is
    python -m tools.acontrario real table        # the tables of S23; «real why»: causes of false alerts and of missed objects; «real pictures»

Every command is one process and keeps what it has done; run up to three side by side on different names.
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import itertools

import cv2
import numpy as np

from tools import eval_events
from tools.acontrario import clips, curve, features, final, live, load, long_video, pipeline, real, rows, store, work

LOAD_FROM_S, LOAD_FOR_S = 300, 300


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m tools.acontrario', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    for name, wanted in (('long', ('video', 'version')), ('masks', ('name', 'colour')), ('ours', ('name',)), ('axes', ()), ('curve', ('video',)),
                         ('load', ('video',)), ('sealed', ('piece',))):
        each = commands.add_parser(name)
        for argument in wanted:
            each.add_argument(argument, nargs='?' if argument in ('version', 'colour', 'piece') else None)
        if name == 'load':
            each.add_argument('--alone', action='store_true')
    for name in ('table', 'why', 'live'):
        each = commands.add_parser(name)
        each.add_argument('names', nargs='*', default=list(work.WITH_OBJECTS if name == 'live' else work.CDNET))
        each.add_argument('--start', action='store_true')
    each = commands.add_parser('real')
    each.add_argument('what', choices=('run', 'looks', 'table', 'why', 'pictures'))
    each.add_argument('names', nargs='*')
    each.add_argument('--part', default='1/1')
    args = parser.parse_args(argv)
    cv2.setNumThreads(1)
    ACTIONS[args.command](args)


def _long(args):
    long_video.write_whole(args.video) if args.version is None else long_video.write_piece(args.video, int(args.version))


def _masks(args):
    colour = args.colour or '25'
    for clip in clips.drawn_clips(args.name) if args.name in work.DRAWN else [clips.any_clip(args.name)]:
        store.masks(clip, colour if colour == 'author' else int(colour))


def _ours(args):
    _sights, alerts, about = pipeline.stored(clips.any_clip(args.name))
    print(args.name, len(alerts), 'alerts', about['ms_p95'], 'ms p95 without the model')


def _axes(_args):
    pictures, hand = [], []
    for clip in clips.work_clips():
        for frame in itertools.islice(clip.frames(), 0, None, max(1, clip.count // 12)):
            pictures.append(frame)
            hand.append(features.hand_made(frame).reshape(-1, 6))
    features.light_axes(pictures, float(np.concatenate(hand).var(0).mean())).save(features.LIGHT_AXES)


def _setting(args):
    return work.START if args.start else work.BEST


def _table(args):
    print(work.table({name: work.scored(name, _setting(args), (*rows.ROWS, 'F')) for name in args.names}))


def _why(args):
    for name in args.names:
        print(name)
        for line in work.reasons(name, _setting(args)):
            print('  ', line)


def _curve(args):
    print(curve.text(curve.curve(args.video, work.BEST)))
    if args.video == 'M':
        print(curve.tiles_text(work.BEST))


def _live(args):
    setting = _setting(args)
    for name in args.names:
        found, seen, factor = live.going_on(name, setting)
        alerts = rows.decide(found.sights, seen, setting.rule, factor, ('E',))['E']
        print(name, 'missed', [o['id'] for o in found.score(alerts)['objects'] if not o['shown']])


def _load(args):
    first = LOAD_FROM_S * long_video.FPS
    frames = itertools.islice(eval_events.iter_frames(long_video.LONG / (args.video + '.mp4')), first, first + LOAD_FOR_S * long_video.FPS)
    print(load.text(load.run((frame[:long_video.HEIGHT] for frame in frames), float(long_video.FPS), work.BEST, beside=not args.alone)))


def _sealed(args):
    if args.piece:
        final.record(args.piece)
    else:
        found = final.run()
        print(work.table(found))
        for target in work.targets(found, 'E+'):
            print('met' if target.met else 'NOT met', target.text)


def _real(args):
    if args.what == 'run':
        number, parts = map(int, args.part.split('/'))
        for video in (args.names or list(real.chosen()))[number - 1::parts]:
            print(real.line(real.run(video)), flush=True)
    else:
        print({'looks': real.looks, 'table': real.report, 'why': real.why, 'pictures': real.keep_pictures}[args.what]())


ACTIONS = {'long': _long, 'masks': _masks, 'ours': _ours, 'axes': _axes, 'table': _table, 'why': _why, 'curve': _curve, 'live': _live, 'load': _load,
           'sealed': _sealed, 'real': _real}

if __name__ != '__mp_main__':                            # the learner of «load» is a process that imports this file again
    main()
