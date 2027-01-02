"""S22, the trial of a contrario and CUSUM behind bare SuBSENSE (docs/s22_progress.md).

    python -m tools.acontrario long S            # datasets/long/S.mp4, 20 min; M: the mosaic
    python -m tools.acontrario long S 1          # the exam piece with the objects of version 1; 0: without objects
    python -m tools.acontrario masks S_v1 25     # SuBSENSE once over a clip with the colour threshold 25; «hand», «light»: all drawn clips
    python -m tools.acontrario ours S_v1         # the whole program on it
    python -m tools.acontrario table shadow/cubicle S hand --colour 15 --smallest 40

Every command is one process and keeps what it has done; run up to three side by side on different names.
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse

import cv2

from tools.acontrario import clips, evaluate, long_video, pipeline, rows, store, work


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m tools.acontrario', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    for name, wanted in (('long', ('video', 'version')), ('masks', ('name', 'colour')), ('ours', ('name',))):
        each = commands.add_parser(name)
        for argument in wanted:
            each.add_argument(argument, nargs='?' if argument in ('version', 'colour') else None)
    each = commands.add_parser('table')
    each.add_argument('names', nargs='*', default=list(work.CDNET))
    each.add_argument('--colour', default='25')
    each.add_argument('--smallest', type=int, default=80)
    args = parser.parse_args(argv)
    cv2.setNumThreads(1)
    if args.command == 'long':
        long_video.write_whole(args.video) if args.version is None else long_video.write_piece(args.video, int(args.version))
    elif args.command == 'masks':
        for clip in clips.drawn_clips(args.name) if args.name in work.DRAWN else [clips.any_clip(args.name)]:
            store.masks(clip, _colour(args.colour or '25'))
    elif args.command == 'ours':
        sights, alerts, about = pipeline.stored(clips.any_clip(args.name))
        print(args.name, len(alerts), 'alerts', about['ms_p95'], 'ms p95 without the model')
    else:
        setting = evaluate.Setting(colour=_colour(args.colour), smallest=args.smallest)
        print(work.table({name: work.scored(name, setting, (*rows.ROWS, 'F')) for name in args.names}))


def _colour(text):
    return text if text == 'author' else int(text)


main()
