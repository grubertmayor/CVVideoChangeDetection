"""The four CDnet categories this project had never used, from the Kaggle copy (maamri95/cdnet2014, saved by hand).

    python -m tools.comparator.fetch check extract     # datasets/downloads/archive.zip -> datasets/cdnet2014/<category>/<video>
    python -m tools.comparator.fetch clips places      # clips at 320 px like the other ones; empty scenes next to each other

Nothing from the archive is run. ``check``: every file of the four categories is read (CRC), and two videos we have from the
site itself must be equal byte for byte.
"""
import mkl_compat  # noqa: F401  (must precede numpy import)

import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import cv2
import numpy as np

from tools.comparator import videos
from tools.opt import build_datasets as build
from tools.opt import fetch_cdnet
from tools.opt.cdnet import LazyMasks, Video
from tools.opt.encode import write_h264
from tools.opt.fps_plan import duplicate_share, plan
from tools.opt.gt_events import analyze, estimate_fps

ARCHIVE = videos.ROOT / 'datasets' / 'downloads' / 'archive.zip'
KNOWN = ('baseline/highway', 'nightVideos/winterStreet')


def _inside(archive, video):
    """{path inside the video: name in the archive}; the copy keeps everything under one folder ``dataset``."""
    prefix = 'dataset/{}/'.format(video)
    return {name[len(prefix):]: name for name in archive.namelist() if name.startswith(prefix) and not name.endswith('/')}


def check():
    with zipfile.ZipFile(ARCHIVE) as archive:
        for video in KNOWN:
            ours, theirs = videos.CDNET / video, _inside(archive, video)
            mine = {path.relative_to(ours).as_posix() for path in ours.rglob('*') if path.is_file()}
            same = mine == set(theirs) and all((ours / name).read_bytes() == archive.read(theirs[name]) for name in mine)
            print(video, len(mine), 'files,', 'equal' if same else 'NOT EQUAL: do not use this copy', flush=True)
            if not same:
                return 1
        for video in videos.new_videos():
            for name in _inside(archive, video).values():
                with archive.open(name) as handle:
                    while handle.read(1 << 20):
                        pass
            print(video, 'whole', flush=True)
    return 0


def extract():
    """Only the 19 videos, with the path check of ``fetch_cdnet.extract_archive``."""
    with zipfile.ZipFile(ARCHIVE) as archive:
        for video in videos.new_videos():
            target = videos.CDNET / video
            if target.is_dir():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=videos.CDNET) as scratch:
                base = Path(scratch).resolve()
                for inner, name in _inside(archive, video).items():
                    out = (base / inner).resolve()
                    if not out.is_relative_to(base):
                        raise ValueError('unsafe path in archive: {}'.format(name))
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(name) as source, open(out, 'wb') as sink:
                        shutil.copyfileobj(source, sink)
                (base / 'whole').mkdir()
                for each in [path for path in base.iterdir() if path.name != 'whole']:
                    each.rename(base / 'whole' / each.name)
                shutil.move(str(base / 'whole'), str(target))
            print(video, 'extracted', flush=True)
    print(fetch_cdnet.verify(videos.CDNET, {k: list(v) for k, v in videos.NEW.items()}))
    return 0


def opened(name):
    """The video; cameraJitter/traffic has an ROI picture wider than its frames (all white): brought to their size."""
    video = Video(name, videos.CDNET)
    shape = video.gt(video.roi_first).shape
    if video.shape != shape:
        video.roi = cv2.resize(video.roi.astype(np.uint8), shape[::-1], interpolation=cv2.INTER_NEAREST) > 0
        video.shape = shape
    return video


def native(name):
    out = videos.OUT / 'cache' / (build.slug(name) + '.json')
    if not out.is_file():
        video = opened(name)
        masks = LazyMasks(video, 1)
        found = analyze(masks, fps=build.NATIVE_FPS, roi=video.roi, first_frame=video.roi_first, last_frame=video.roi_last,
                        with_dontcare=False)
        build.write_json(out, {'raw_fps_estimate': estimate_fps(found['events']),
                               'duplicate_share': duplicate_share(masks, video.roi_first, video.roi_last)})
    return build.read_json(out)


def clips():
    """Frame rate as for the other videos: 30 fps assumed, every second frame, except for the outliers of fps_plan."""
    raw, same = {}, {}
    for name in build.all_videos():
        old = build.read_json(videos.ROOT / 'datasets' / 'cache' / (build.slug(name) + '.json'))
        raw[name], same[name] = old['raw_fps_estimate'], old['duplicate_share']
    for name in videos.new_videos():
        found = native(name)
        raw[name], same[name] = found['raw_fps_estimate'], found['duplicate_share']
    table = plan(raw, same)
    videos.NEW_CLIPS.mkdir(parents=True, exist_ok=True)
    for name in videos.new_videos():
        entry, video = table[name], opened(name)
        path = videos.NEW_CLIPS / (build.slug(name) + '.mp4')
        gt = path.with_suffix('.gt.json')
        natives, size = video.stepped(entry['step']), build.processing_size(video.shape)
        area = cv2.resize(video.roi.astype(np.uint8) * 255, size, interpolation=cv2.INTER_NEAREST)
        cv2.imwrite(str(path.with_suffix('.roi.png')), area)               # outside it an alert is neither right nor false
        if path.is_file() and gt.is_file():
            continue
        payload, _roi = build._gt_payload(video, natives, size, entry['fps'],
                                          {'video': name, 'step': entry['step'], 'fps': entry['fps']})
        write_h264(build._resized_frames(video, natives, size), path, entry['fps'])
        build.write_json(gt, payload)
        print(name, video.shape, 'native', video.count, 'step', entry['step'], 'fps', entry['fps'], entry['outlier'], 'frames',
              len(natives), 'eval', payload['eval_first'], payload['eval_last'], 'objects', len(payload['events']), flush=True)
    return 0


def empty_scene(name, count=60):
    """The median of frames spread over the video: the scene without what moves."""
    video = Video(name, videos.CDNET)
    picks = np.unique(np.linspace(1, video.count, count).astype(int))
    frames = [cv2.resize(video.frame(int(number)), (160, 120), interpolation=cv2.INTER_AREA) for number in picks]
    return np.median(np.stack(frames), axis=0).astype(np.uint8)


def places():
    """Every learning video beside the exam video it resembles most, for the eye: screenshots/s20/places.png."""
    def edges(picture):
        gray = cv2.GaussianBlur(cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32)
        size = cv2.magnitude(cv2.Sobel(gray, cv2.CV_32F, 1, 0), cv2.Sobel(gray, cv2.CV_32F, 0, 1)).ravel()
        size -= size.mean()
        return size / max(float(np.linalg.norm(size)), 1e-6)

    scenes = {name: empty_scene(name) for name in videos.learning_videos() + videos.exam_videos()}
    lines = {name: edges(picture) for name, picture in scenes.items()}
    tiles = []
    for name in videos.learning_videos():
        alike = sorted(((float(lines[name] @ lines[other]), other) for other in videos.exam_videos()), reverse=True)[:2]
        print('{:40s}'.format(name), ', '.join('{} {:.2f}'.format(other, value) for value, other in alike), flush=True)
        row = [scenes[name]] + [scenes[other] for _value, other in alike]
        tile = np.hstack(row)
        cv2.putText(tile, name.split('/')[1], (3, 12), cv2.FONT_HERSHEY_SIMPLEX, .4, (0, 255, 255), 1, cv2.LINE_AA)
        tiles.append(cv2.copyMakeBorder(tile, 0, 3, 0, 9, cv2.BORDER_CONSTANT))
    while len(tiles) % 3:
        tiles.append(np.zeros_like(tiles[0]))
    folder = videos.ROOT / 'screenshots' / 's20'
    folder.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(folder / 'places.png'), np.vstack([np.hstack(tiles[i:i + 3]) for i in range(0, len(tiles), 3)]))
    return 0


if __name__ == '__main__':
    for step in sys.argv[1:]:
        failed = {'check': check, 'extract': extract, 'clips': clips, 'places': places}[step]()
        if failed:
            sys.exit(failed)
