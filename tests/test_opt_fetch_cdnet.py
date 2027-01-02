"""tools.opt.fetch_cdnet: download plan, extraction layout, verification."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from tests import WatchdogTestCase

from tools.opt.fetch_cdnet import (
    CATEGORIES,
    download_plan,
    extract_archive,
    verify,
)


def _write_video(root, category, video, frames=3):
    folder = Path(root) / category / video
    (folder / 'input').mkdir(parents=True)
    (folder / 'groundtruth').mkdir()
    for number in range(1, frames + 1):
        (folder / 'input' / 'in{:06d}.jpg'.format(number)).write_bytes(b'j')
        (folder / 'groundtruth' / 'gt{:06d}.png'.format(number)).write_bytes(b'p')
    (folder / 'ROI.bmp').write_bytes(b'b')
    (folder / 'temporalROI.txt').write_text('2 {}\n'.format(frames))
    return folder


class PlanTests(WatchdogTestCase):
    def test_plan_covers_the_five_categories_over_https(self):
        plan = download_plan()
        self.assertEqual(set(CATEGORIES), {
            'dynamicBackground', 'baseline', 'shadow', 'badWeather', 'nightVideos',
        })
        for item in plan:
            self.assertTrue(item.url.startswith('https://changedetection.net/static/dataset/'))
        by_category = {}
        for item in plan:
            by_category.setdefault(item.category, []).append(item)
        # Whole-category archives exist for three categories; the other two
        # are only served per video (the category archive answers 404).
        self.assertEqual(len(by_category['baseline']), 1)
        self.assertEqual(len(by_category['badWeather']), 4)
        self.assertEqual(len(by_category['nightVideos']), 6)


class ExtractVerifyTests(WatchdogTestCase):
    def test_category_and_video_archives_land_in_the_same_layout(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'src'
            _write_video(source / 'pack', 'baseline', 'highway')
            _write_video(source / 'single', '', 'blizzard')
            category_zip = Path(folder) / 'baseline.zip'
            with zipfile.ZipFile(category_zip, 'w') as archive:
                for path in (source / 'pack').rglob('*'):
                    archive.write(path, path.relative_to(source / 'pack'))
            video_zip = Path(folder) / 'blizzard.zip'
            with zipfile.ZipFile(video_zip, 'w') as archive:
                for path in (source / 'single').rglob('*'):
                    archive.write(path, path.relative_to(source / 'single'))
            root = Path(folder) / 'cdnet2014'
            extract_archive(category_zip, root, 'baseline')
            extract_archive(video_zip, root, 'badWeather')
            self.assertTrue((root / 'baseline' / 'highway' / 'temporalROI.txt').is_file())
            self.assertTrue((root / 'badWeather' / 'blizzard' / 'temporalROI.txt').is_file())

    def test_verify_reports_missing_and_incomplete_videos(self):
        with tempfile.TemporaryDirectory() as root:
            _write_video(root, 'baseline', 'highway', frames=3)
            broken = _write_video(root, 'baseline', 'office', frames=3)
            (broken / 'groundtruth' / 'gt000002.png').unlink()
            report = verify(root, {'baseline': ['highway', 'office', 'pedestrians']})
        self.assertEqual(report['ok'], ['baseline/highway'])
        self.assertEqual(report['missing'], ['baseline/pedestrians'])
        self.assertEqual(report['incomplete'], ['baseline/office'])


class FetchRepairTests(WatchdogTestCase):
    def _zip_of(self, folder, category, video, name):
        source = Path(folder) / ('src_' + name)
        _write_video(source, category, video)
        archive = Path(folder) / name
        with zipfile.ZipFile(archive, 'w') as handle:
            for path in source.rglob('*'):
                handle.write(path, path.relative_to(source))
        return archive

    def test_incomplete_video_is_extracted_again_and_bad_archive_downloaded_again(self):
        from unittest import mock

        from tools.opt import fetch_cdnet

        categories = {'baseline': ['highway']}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'cdnet2014'
            downloads = Path(folder) / 'downloads'
            downloads.mkdir()
            good = self._zip_of(folder, 'baseline', 'highway', 'good.zip')
            (downloads / 'baseline.zip').write_bytes(b'not a zip')     # corrupt cache
            broken = _write_video(root, 'baseline', 'highway')
            (broken / 'groundtruth' / 'gt000001.png').unlink()       # incomplete

            def download(url, destination):
                destination.write_bytes(good.read_bytes())

            with mock.patch.object(fetch_cdnet, 'CATEGORIES', categories), \
                    mock.patch.object(fetch_cdnet, '_download', side_effect=download) as fetched:
                fetch_cdnet.fetch(root, downloads)
            self.assertEqual(fetched.call_count, 1)
            self.assertEqual(verify(root, categories)['ok'], ['baseline/highway'])

    def test_a_complete_video_is_never_touched_and_a_broken_one_is_kept_aside(self):
        """The folder holds the only copy of the videos."""
        with tempfile.TemporaryDirectory() as folder:
            root, archive = Path(folder) / 'dataset', Path(folder) / 'baseline.zip'
            for video in ('highway', 'office'):
                _write_video(Path(folder) / 'src', 'baseline', video)
                (_write_video(root, 'baseline', video) / 'mine.txt').write_text('mine')
            with zipfile.ZipFile(archive, 'w') as handle:
                for path in (Path(folder) / 'src').rglob('*'):
                    handle.write(path, path.relative_to(Path(folder) / 'src'))
            (root / 'baseline' / 'office' / 'groundtruth' / 'gt000001.png').unlink()
            extract_archive(archive, root, 'baseline')
            self.assertTrue((root / 'baseline' / 'highway' / 'mine.txt').is_file())
            self.assertFalse((root / 'baseline' / 'office' / 'mine.txt').exists())
            self.assertTrue((root / 'baseline' / 'office.incomplete' / 'mine.txt').is_file())
            self.assertEqual(verify(root, {'baseline': ['highway', 'office']})['ok'], ['baseline/highway', 'baseline/office'])

    def test_zip_check_uses_magic_bytes_and_unsafe_members_are_refused(self):
        from tools.opt.fetch_cdnet import is_zip

        with tempfile.TemporaryDirectory() as folder:
            archive = self._zip_of(folder, 'baseline', 'highway', 'a.zip')
            other = Path(folder) / 'b.zip'
            other.write_bytes(b'<!DOCTYPE html>')
            self.assertTrue(is_zip(archive))
            self.assertFalse(is_zip(other))
            evil = Path(folder) / 'evil.zip'
            with zipfile.ZipFile(evil, 'w') as handle:
                handle.writestr('../x/temporalROI.txt', '1 2')
            root = Path(folder) / 'root'
            root.mkdir()
            with self.assertRaises(ValueError):
                extract_archive(evil, root, 'baseline')


if __name__ == '__main__':
    unittest.main()
