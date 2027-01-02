"""S23: both algorithms on real videos only, from the first picture of an empty scene on; E+ learns until the first object comes."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mkl_compat  # noqa: F401
import numpy as np

from tests import WatchdogTestCase
from tools.acontrario import bare, clips, evaluate, real, store, truth

SIZE = (160, 120)


def made_clip(count=300, fps=15.0, objects=None, first=1):
    """Pictures that hold their own number."""
    truth = clips.truth_of_boxes('made', fps, count, SIZE, objects or {}, first)
    return clips.Clip('made', fps, False, SIZE, count, lambda: iter([np.full((1, 1), i) for i in range(count)]), truth)


class PieceOfAVideo(WatchdogTestCase):
    def setUp(self):
        objects = {'early': ('car', {f: (0, 0, 9, 9) for f in range(91, 120)}), 'late': ('person', {f: (20, 20, 40, 60) for f in range(201, 240)})}
        self.clip = made_clip(objects=objects, first=81)
        self.clip.truth.pixels = lambda index: index

    def test_begins_with_the_first_empty_picture(self):
        piece = real.piece(self.clip, 100)
        self.assertEqual((piece.count, [int(p[0, 0]) for p in piece.frames()][:2], piece.begin), (200, [100, 101], 100))
        self.assertEqual(piece.truth.pixels(5), 105)

    def test_objects_from_before_count_for_neither(self):
        truth = real.piece(self.clip, 100).truth
        self.assertEqual([(e['object_id'], e['first_object_frame'], e['last_frame']) for e in truth.row['events']], [('late', 101, 139)])
        self.assertEqual((truth.row['eval_first'], truth.row['eval_last']), (1, 200))
        self.assertEqual(truth.gt['objects']['101'], [[20.0, 20.0, 40.0, 60.0, 'late']])
        self.assertEqual(truth.gt['objects']['1'][0][4], 'early')                      # an alert on it is no false one
        self.assertNotIn('0', truth.gt['objects'])

    def test_the_marked_part_may_begin_later(self):
        self.assertEqual(real.piece(self.clip, 20).truth.row['eval_first'], 61)

    def test_the_video_itself_stays_as_it_was(self):
        real.piece(self.clip, 100)
        self.assertEqual(self.clip.truth.row['events'][1]['first_object_frame'], 201)


class Learning(WatchdogTestCase):
    """A scene whose cells look like 0; from second 20 on its noise looks like 12."""

    def recorded(self, count=900):
        rng = np.random.default_rng(0)
        cells = np.array([(r, c) for r in range(5) for c in range(5)], np.int16)
        table = np.array([(first + i, number, 0, 0, 20, 20) for number, first in enumerate(range(30, count - 20, 20)) for i in range(12)])
        begin = np.arange(len(table) + 1) * 25
        given = bare.Sights(table[:, 0], table[:, 1], table[:, 2:], np.full(len(table), 400), begin, np.tile(cells, (len(table), 1)), 15.0, (30, 40), count)
        looks = rng.normal(0, 2, (len(table) * 25, 3)) + np.repeat(np.where(table[:, 0] >= 300, 12, 0), 25)[:, None]
        return store.Recorded.of(made_clip(count), given, looks, lambda index: np.random.default_rng(index).normal(0, 2, (30, 40, 3)))

    def test_nothing_is_learned_from_the_first_object_on(self):
        recorded, setting = self.recorded(), evaluate.Setting()
        seen, factor, learned = real.scores(recorded, setting, until=300)
        going_on, _factor, whole = real.scores(recorded, setting)
        frame = recorded.sights.frame
        self.assertEqual((learned, whole), (19.533, 60.0))                            # the last picture before frame 300
        self.assertEqual((len(seen.x), len(factor)), (len(frame), len(frame)))
        before = frame < 295
        np.testing.assert_allclose(seen.x[before], going_on.x[before])                 # until then it is the same run
        self.assertEqual(len(set(seen.known[frame >= 300])), 1)
        self.assertEqual(len(set(factor[frame >= 300])), 1)
        self.assertGreater(len(set(going_on.known[frame >= 300])), 10)
        late = frame > 800
        self.assertGreater(np.median(seen.rank[late]), .95)                            # the new noise stays strange for it ...
        self.assertLess(np.median(going_on.rank[late]), .8)                            # ... and is known where learning goes on

    def test_never_longer_than_half_a_minute(self):
        self.assertEqual(real.learning_ends(first_object=2000, fps=15.0), 450)
        self.assertEqual(real.learning_ends(first_object=200, fps=15.0), 200)
        self.assertEqual(real.learning_ends(first_object=None, fps=15.0), 450)


class Events(WatchdogTestCase):
    def alert(self, frame, box, **more):
        return dict({'video': 'v', 'frame': frame, 'box': box, 'kind': 'false', 'fps': 15.0, 'who': 'E+'}, **more)

    def test_alerts_at_one_place_within_a_second_are_one(self):
        found = real.events([self.alert(10, [0, 0, 9, 9]), self.alert(20, [5, 5, 15, 15]), self.alert(40, [0, 0, 9, 9]), self.alert(41, [50, 50, 60, 60])])
        self.assertEqual([(e['frame'], len(e['alerts'])) for e in found], [(10, 2), (40, 1), (41, 1)])

    def test_the_eye_takes_shadows_and_real_things_out(self):
        marks = [{'video': 'v', 'frames': [5, 15], 'box': [0, 0, 20, 20], 'kind': 'reflection'}, {'video': 'v', 'frames': [30, 50], 'box': [0, 0, 20, 20], 'kind': 'false', 'cause': 'leaves'}]
        found = real.events([self.alert(10, [0, 0, 9, 9]), self.alert(40, [0, 0, 9, 9])], marks)
        self.assertEqual([(e['frame'], e['cause']) for e in found], [(40, 'leaves')])


class Judging(WatchdogTestCase):
    def alert(self, frame, track, box=(0, 0, 9, 9)):
        return {'video': 'v', 'frame': frame, 'track': track, 'box': list(box), 'kind': 'false', 'fps': 15.0}

    def found(self, mine, on, ours):
        return [{'runs': {'E+': {'false': mine}, 'E+ on': {'false': on}, 'G': {'false': ours}}}]

    def test_the_eye_gets_one_event_for_all_runs_and_never_whose_it_is(self):
        found = self.found([self.alert(10, 1)], [self.alert(12, 1)], [self.alert(15, 7), self.alert(300, 8)])
        got = real.unjudged(found, [{'video': 'v', 'frames': [290, 310], 'box': [0, 0, 20, 20], 'kind': 'false', 'cause': 'leaves'}])
        self.assertEqual([(e['frame'], len(e['alerts'])) for e in got], [(10, 3)])
        self.assertNotIn('E+', str(got))

    def test_does_the_other_run_alert_there_too(self):
        event = real.events([dict(self.alert(10, 1), who='E+')])[0]
        self.assertTrue(real.there_too(event, [self.alert(200, 1)]))                   # the same track, only later
        self.assertTrue(real.there_too(event, [self.alert(20, 5, (5, 5, 15, 15))]))    # another track at the place, within a second
        self.assertFalse(real.there_too(event, [self.alert(200, 5), self.alert(12, 6, (50, 50, 60, 60))]))
        self.assertFalse(real.there_too(event, [self.alert(200, 1)], own_tracks=True))  # G counts its tracks by itself
        self.assertTrue(real.there_too(event, [self.alert(20, 5)], own_tracks=True))


    def test_what_our_program_did_wrong_and_whether_the_other_one_did_it_too(self):
        about = {'kind': 'vehicle', 'size': [15, 8], 'first': 16, 'last': 30}
        found = {'video': 'v', 'fps': 15.0, 'objects': [dict(about, id='c1'), dict(about, id='c2'), dict(about, id='c3')],
                 'runs': {'E+': {'false': [self.alert(12, 3)], 'missed': ['c1']}, 'G': {'missed': ['c1', 'c2'], 'events': real.events(
                     [dict(self.alert(10, 3), who='G', cause='leaves'), dict(self.alert(400, 3), who='G', cause='snow')])}}}
        self.assertEqual(real.ours(found), [
            'G false v 0.6 s «leaves» | E+: alerts too', 'G false v 26.6 s «snow» | E+: no alert',
            'G missed v c1 vehicle 15x8 px 1.0-2.0 s | E+: misses it too', 'G missed v c2 vehicle 15x8 px 1.0-2.0 s | E+: shows it'])


class Shown(WatchdogTestCase):
    def test_what_a_set_of_alerts_did_in_the_numbers_of_the_video(self):
        """Frames and boxes of false alerts are those of the whole video, so that marks fit whatever second a run began with."""
        boxes = {f: (20, 20, 40, 60) for f in range(201, 240)}
        cut = real.piece(made_clip(objects={'c1': ('person', boxes), 'c2': ('person', {f: (100, 20, 120, 60) for f in range(201, 240)})}), 100)
        table = np.array([(109 + i, 1, 20, 20, 40, 60) for i in range(5)] + [(49 + i, 2, 60, 60, 80, 80) for i in range(5)])
        given = bare.Sights(table[:, 0], table[:, 1], table[:, 2:], np.full(10, 400), np.zeros(11, int), np.zeros((0, 2), int), 15.0, (30, 40), 200)
        got = real.shown(truth.judge(given, cut.truth), {1: 110, 2: 50}, cut)
        self.assertEqual(got['false'], [{'video': 'made', 'frame': 151, 'track': 2, 'box': [60.0, 60.0, 80.0, 80.0], 'kind': 'false', 'fps': 15.0}])
        self.assertEqual((got['missed'], got['shadow']), (['c2'], 0))


class Table(WatchdogTestCase):
    def test_sum_per_type_and_a_type_without_videos(self):
        def result(video, objects, mine, ours):
            return {'video': video, 'objects': [{'id': n} for n in objects], 'learned_s': 10.0,
                    'runs': {'E+': {'missed': mine[1], 'events': [0] * mine[0]}, 'G': {'missed': ours[1], 'events': [0] * ours[0]}}}
        found = [result('a/one', ['c1', 'c2'], (1, ['c1']), (0, [])), result('a/two', ['c1'], (2, []), (3, ['c1'])), result('b/three', [], (0, []), (1, []))]
        text = real.table(found, [('вода', ('a/one', 'a/two')), ('сніг', ('c/four',)), ('ніч', ('b/three',))])
        self.assertEqual(text.splitlines()[2:], [
            '| вода | 2 | 3 | 3 | 1 | 3 | 1 |',
            '| сніг | 0 | немає відео з 10 с порожньої сцени | | | | |',
            '| ніч | 1 | 0 | 0 | 0 | 1 | 0 |',
            '| **разом** | 3 | 3 | 3 | 1 | 4 | 1 |'])


class NothingIsMissedSilently(WatchdogTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        for name, value in (('WORK', self.work), ('chosen', lambda: {'a/one': {'begin': 5}, 'a/two': {'begin': 0}})):
            patch = mock.patch.object(real, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        run = {'false': [], 'missed': []}
        clips.write_json(self.work / 'results' / 'a_one.json', {
            'video': 'a/one', 'begin': 5, 'fps': 15.0, 'learned_s': 10.0, 'objects': [], 'runs': {'E+': run, 'E+ on': run, 'G': dict(run, false=[
                {'video': 'a/one', 'frame': 9, 'track': 1, 'box': [0, 0, 9, 9], 'kind': 'false', 'fps': 15.0}])}})

    def test_the_report_names_videos_without_a_result_and_alerts_nobody_judged(self):
        text = real.report()
        self.assertIn('NOT FINISHED: a/two', text)
        self.assertIn('NOT JUDGED BY EYE: 1', text)

    def test_a_result_from_another_beginning_is_refused(self):
        self.assertEqual(real.run('a/one')['begin'], 5)
        with mock.patch.object(real, 'chosen', lambda: {'a/one': {'begin': 7}}), self.assertRaisesRegex(ValueError, 'a_one'):
            real.run('a/one')

    def test_no_table_without_what_the_eye_said(self):
        with mock.patch.object(real, 'MARKS', self.work / 'none.json'), self.assertRaises(FileNotFoundError):
            real.report()

    def test_the_street_is_never_counted_without_its_objects(self):
        with mock.patch.object(real, 'own', lambda: {'own/street': {'fps': 15, 'count': 9}}), \
                mock.patch.object(clips, 'street_marks', dict), self.assertRaisesRegex(FileNotFoundError, 'street_marks'):
            real.street('own/street')


class Starts(WatchdogTestCase):
    def test_every_video_has_a_type_and_is_either_in_or_out(self):
        starts = real.starts()
        typed = [video for _name, videos in real.TYPES for video in videos]
        self.assertEqual(len(typed), len(set(typed)))
        cdnet = [video for video in typed if not video.startswith('own/')]
        self.assertEqual(len(cdnet), 40)
        self.assertEqual(set(cdnet), set(starts))
        for video, about in starts.items():
            self.assertTrue(('out' in about) != ('begin' in about), video)
            if 'begin' in about:
                self.assertGreaterEqual((about['first'] - about['begin']) / about['fps'], 10, video)


if __name__ == '__main__':
    unittest.main()
