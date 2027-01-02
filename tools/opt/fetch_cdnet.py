"""Download (or verify a manual download of) the CDnet 2014 categories used
by the optimization harness into datasets/dataset/<category>/<video>/.

Source: https://changedetection.net (no licence text; the site asks to
acknowledge www.changedetection.net and cite Wang et al., "CDnet 2014: An
Expanded Change Detection Benchmark Dataset", CVPRW 2014).

  python -m tools.opt.fetch_cdnet            # download missing, verify
  python -m tools.opt.fetch_cdnet --verify   # only check a manual download

Plain HTTP redirects to the home page, so HTTPS is required.  badWeather and
nightVideos have no category archive (404) and are fetched per video.
"""

import argparse
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from collections import namedtuple
from pathlib import Path

BASE_URL = 'https://changedetection.net/static/dataset/'
DEFAULT_ROOT = Path('datasets') / 'dataset'

CATEGORIES = {
    'dynamicBackground': ['boats', 'canoe', 'fall', 'fountain01', 'fountain02', 'overpass'],
    'baseline': ['highway', 'office', 'pedestrians', 'PETS2006'],
    'shadow': ['backdoor', 'bungalows', 'busStation', 'copyMachine', 'cubicle', 'peopleInShade'],
    'badWeather': ['blizzard', 'skating', 'snowFall', 'wetSnow'],
    'nightVideos': ['bridgeEntry', 'busyBoulvard', 'fluidHighway', 'streetCornerAtNight',
                    'tramStation', 'winterStreet'],
}
PER_VIDEO_CATEGORIES = ('badWeather', 'nightVideos')

Download = namedtuple('Download', ('category', 'videos', 'url'))


def download_plan(categories=None):
    categories = CATEGORIES if categories is None else categories
    plan = []
    for category, videos in categories.items():
        if category in PER_VIDEO_CATEGORIES:
            for video in videos:
                plan.append(Download(category, (video,), '{}{}/{}.zip'.format(BASE_URL, category, video)))
        else:
            plan.append(Download(category, tuple(videos), '{}{}.zip'.format(BASE_URL, category)))
    return plan


def _video_folders(directory):
    """Folders that look like a CDnet video (they hold temporalROI.txt)."""
    return sorted(path.parent for path in Path(directory).rglob('temporalROI.txt'))


def extract_archive(archive_path, root, category):
    """Extract a category or a single-video archive to root/category/<video>.

    The folder may hold the only copy: a complete video stays as it is, a broken one is kept beside the new one.
    """
    target = Path(root) / category
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=Path(root)) as scratch:
        with zipfile.ZipFile(archive_path) as archive:
            base = Path(scratch).resolve()
            for member in archive.namelist():
                if not (base / member).resolve().is_relative_to(base):
                    raise ValueError('unsafe path in archive: {}'.format(member))
            archive.extractall(scratch)
        folders = _video_folders(scratch)
        if not folders:
            raise ValueError('no CDnet video found in {}'.format(archive_path))
        for folder in folders:
            destination = target / folder.name
            if destination.exists():
                if _complete(destination):
                    continue
                aside = destination.with_name(destination.name + '.incomplete')
                if aside.exists():
                    raise FileExistsError('{} is there already, look at it first'.format(aside))
                destination.rename(aside)
            shutil.move(str(folder), str(destination))


def _complete(folder):
    inputs = {path.stem[2:] for path in (folder / 'input').glob('in*.jpg')}
    truths = {path.stem[2:] for path in (folder / 'groundtruth').glob('gt*.png')}
    has_roi = any((folder / name).is_file() for name in ('ROI.bmp', 'ROI.jpg'))
    return bool(inputs) and inputs == truths and has_roi and (folder / 'temporalROI.txt').is_file()


def verify(root, categories=CATEGORIES):
    report = {'ok': [], 'missing': [], 'incomplete': []}
    for category, videos in categories.items():
        for video in videos:
            name = '{}/{}'.format(category, video)
            folder = Path(root) / category / video
            if not folder.is_dir():
                report['missing'].append(name)
            elif _complete(folder):
                report['ok'].append(name)
            else:
                report['incomplete'].append(name)
    return report


def is_zip(path):
    """True for a readable zip archive (checked by content, not by header)."""
    return Path(path).is_file() and zipfile.is_zipfile(path)


def _download(url, destination):
    partial = destination.with_suffix(destination.suffix + '.part')
    with urllib.request.urlopen(url, timeout=60) as response, open(partial, 'wb') as handle:
        shutil.copyfileobj(response, handle, length=1 << 20)
    if not is_zip(partial):
        partial.unlink()
        raise RuntimeError('{} did not return a zip archive'.format(url))
    partial.replace(destination)


def fetch(root=DEFAULT_ROOT, archives=None):
    root = Path(root)
    archives = Path(archives or root.parent / 'downloads')
    archives.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    for item in download_plan(CATEGORIES):
        report = verify(root, {item.category: list(item.videos)})
        if not report['missing'] and not report['incomplete']:
            continue
        archive = archives / Path(item.url).name
        if archive.is_file() and not is_zip(archive):
            print('cached archive is broken, downloading again:', archive.name, flush=True)
            archive.unlink()
        if not archive.is_file():
            print('downloading', item.url, flush=True)
            _download(item.url, archive)
        print('extracting', archive.name, flush=True)
        extract_archive(archive, root, item.category)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', default=str(DEFAULT_ROOT))
    parser.add_argument('--verify', action='store_true', help='only verify, never download')
    args = parser.parse_args(argv)
    if not args.verify:
        fetch(args.root)
    report = verify(args.root)
    for key in ('ok', 'missing', 'incomplete'):
        print('{}: {}'.format(key, len(report[key])), ' '.join(report[key]) if key != 'ok' else '')
    return 0 if not report['missing'] and not report['incomplete'] else 1


if __name__ == '__main__':
    sys.exit(main())
