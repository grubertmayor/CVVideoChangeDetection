"""The sealed run: what belongs to it, what is counted in it, and that it happens once."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import WatchdogTestCase
from tools.acontrario import clips, final, long_video, work


class Sealed(WatchdogTestCase):
    def test_nothing_of_it_belongs_to_the_work_data(self):
        used = {*work.CDNET, work.STREET, *work.CLEAN, *work.WITH_OBJECTS, *work.DRAWN}
        self.assertFalse(used & set(final.NAMES))
        self.assertEqual(len(final.NAMES), 4 + 2 + 10)                      # check videos, two clean ends, five versions of both

    def test_which_minutes_count(self):
        """Versions 1-3 were open until minute 18, versions 4 and 5 never."""
        boxes = {str(frame): [10, 10, 30, 30] for frame in range(4000, 4100)}
        early = {str(frame): [10, 10, 30, 30] for frame in range(1000, 1100)}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(long_video, 'LONG', Path(folder)), mock.patch.object(clips, 'WORK', Path(folder)):
            for version in (1, 4):
                (Path(folder) / 'M_v{}_sealed.json'.format(version)).write_text(json.dumps(
                    [{'id': 'early', 'kind': 'car', 'boxes': early}, {'id': 'late', 'kind': 'car', 'boxes': boxes}]))
            for name, first, wanted in (('M_v1_sealed', 901 + 2700, ['late']), ('M_v4_sealed', 901, ['early', 'late'])):
                clip = clips.any_clip(name)
                self.assertEqual((clip.name, clip.count, clip.truth.row['eval_first']), (name, 5400, first))
                self.assertEqual([e['object_id'] for e in clip.truth.row['events'] if e['tier'] == 'required'], wanted)

    def test_groups(self):
        self.assertEqual([work.group(name) for name in ('M_v5_sealed', 'S_v1', 'badWeather/wetSnow', 'hand', 'M_clean_sealed', 'light')],
                         ['pasted', 'pasted', 'CDnet', 'hands', None, None])
        self.assertEqual([name for name in ('M_v5_sealed', 'S_clean', 'S', 'M_clean', 'S_clean_sealed', 'badWeather/wetSnow', 'light') if work.counted(name)],
                         ['S', 'M_clean', 'S_clean_sealed', 'badWeather/wetSnow'])

    def test_only_once(self):
        one = {'false': [], 'shadow': [], 'objects': [{'id': 'a', 'shown': True, 'tta_s': .2}]}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(clips, 'WORK', Path(folder)), mock.patch.object(final, 'NAMES', ('M_v4_sealed',)), \
                mock.patch.object(work, 'plain', lambda name, setting: one), \
                mock.patch.object(work, 'scored', lambda name, setting, chosen: {row: one for row in chosen}), mock.patch.object(work, 'ours', lambda name: one):
            got = final.run()
            self.assertEqual(list(got['M_v4_sealed']), ['A', 'E', 'E+', 'G'])
            with self.assertRaises(FileExistsError):
                final.run()
            self.assertEqual(final.stored(), got)


if __name__ == '__main__':
    unittest.main()
