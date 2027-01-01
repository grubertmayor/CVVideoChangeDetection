"""S21: the catalogue of false alerts: what is no false alert, what is one event, which objects are lost."""
import unittest

import numpy as np

from tests import WatchdogTestCase
from tools import false_alerts as fa
from tools.comparator import alerts as stored_runs


def alert(model='subsense', tracker='simple', frame=100, box=(10, 10, 30, 30), video='a/b', kind='false', fps=25.0, **more):
    return dict({'video': video, 'model': model, 'tracker': tracker, 'frame': frame, 'box': list(box), 'kind': kind, 'fps': fps,
                 'reason': 'motion', 'pixels': {}}, **more)


class Shadow(WatchdogTestCase):
    def pixels(self, shadow, moving, size=100):
        truth = np.zeros((20, 20), np.uint8)
        mask = np.zeros((20, 20), np.uint8)
        mask[5:15, 5:15] = 255
        flat = truth[5:15, 5:15].reshape(-1)
        flat[:shadow], flat[shadow:shadow + moving] = 50, 255
        truth[5:15, 5:15] = flat.reshape(10, 10)
        truth[:3] = 50                                                # outside the mask: does not count
        return fa.truth_pixels(truth, mask, (4, 4, 16, 16))

    def test_half_of_the_mask_is_shadow(self):
        self.assertEqual(fa.kind_of('false_alarm', self.pixels(50, 0)), 'shadow')
        self.assertEqual(fa.kind_of('false_alarm', self.pixels(49, 0)), 'false')

    def test_shadow_and_its_object_together(self):
        self.assertEqual(fa.kind_of('false_alarm', self.pixels(20, 30)), 'shadow')
        self.assertEqual(fa.kind_of('false_alarm', self.pixels(0, 60)), 'false')     # no shadow in it: the rule says nothing

    def test_objects_and_unknown_places_stay_what_they_are(self):
        self.assertEqual(fa.kind_of('object', self.pixels(100, 0)), 'object')
        self.assertEqual(fa.kind_of('ignored', self.pixels(0, 0)), 'ignored')
        self.assertEqual(fa.kind_of('false_alarm', None), 'false')


class Events(WatchdogTestCase):
    def test_four_pairs_one_event(self):
        rows = [alert(model, tracker, 100 + 5 * number) for number, (model, tracker) in enumerate(fa.PAIRS)]
        events = fa.events(rows)
        self.assertEqual(len(events), 1)
        self.assertEqual(sorted(events[0]['pairs']), sorted(fa.PAIRS))

    def test_later_or_elsewhere_is_another_one(self):
        self.assertEqual(len(fa.events([alert(frame=100), alert('gsoc', frame=126)])), 2)
        self.assertEqual(len(fa.events([alert(frame=100), alert('gsoc', frame=125)])), 1)
        self.assertEqual(len(fa.events([alert(), alert('gsoc', box=(31, 10, 50, 30))])), 2)
        self.assertEqual(len(fa.events([alert(), alert('gsoc', video='a/c')])), 2)

    def test_only_false_ones_make_an_event(self):
        self.assertEqual(fa.events([alert(kind='shadow'), alert(kind='object')]), [])
        found = fa.events([alert(kind='shadow'), alert('gsoc', kind='false')])
        self.assertEqual(found[0]['pairs'], [('gsoc', 'simple')])


class Marks(WatchdogTestCase):
    MARKS = [{'video': 'a/b', 'frames': [90, 110], 'box': [8, 8, 40, 40], 'kind': 'reflection'},
             {'video': 'a/b', 'frames': [200, 300], 'box': [0, 0, 60, 60], 'kind': 'false', 'cause': 'water'}]

    def test_a_reflection_is_allowed(self):
        self.assertEqual(fa.judged(alert(), self.MARKS)['kind'], 'reflection')
        self.assertEqual(fa.judged(alert(frame=111), self.MARKS)['kind'], 'false')
        self.assertEqual(fa.judged(alert(box=(100, 100, 120, 120)), self.MARKS)['kind'], 'false')
        self.assertEqual(fa.judged(alert(video='a/c'), self.MARKS)['kind'], 'false')

    def test_a_cause_is_noted_and_objects_are_never_marked(self):
        marked = fa.judged(alert(frame=250), self.MARKS)
        self.assertEqual((marked['kind'], marked['cause']), ('false', 'water'))
        for kind in ('object', 'ignored', 'shadow'):
            self.assertEqual(fa.judged(alert(frame=250, kind=kind), self.MARKS)['kind'], kind)


class Lost(WatchdogTestCase):
    def run_of(self, **shown):
        return {'video': 'a/b', 'model': 'gsoc', 'tracker': 'simple', 'false': 0, 'alerts': [], 'objects': [
            {'id': name, 'first': 1, 'shown': value is not None, 'own': value is not None, 'tta_s': value} for name, value in shown.items()]}

    def test_one_won_does_not_pay_for_one_lost(self):
        found = fa.compared([self.run_of(c1=0.5, c2=None, c3=0.5)], [self.run_of(c1=None, c2=0.4, c3=1.6)])
        self.assertEqual(found['lost'], [('a/b', 'gsoc', 'simple', 'c1')])
        self.assertEqual(found['won'], [('a/b', 'gsoc', 'simple', 'c2')])
        self.assertEqual(found['later'], [('a/b', 'gsoc', 'simple', 'c3', 0.5, 1.6)])

    def test_a_missing_run_without_objects_is_an_error_too(self):
        """The street has no list of objects: a run that is not there must not look like a gain."""
        street = [{'video': fa.STREET, 'model': 'gsoc', 'tracker': t, 'objects': [], 'alerts': []} for t in ('simple', 'ocsort')]
        with self.assertRaises(ValueError):
            fa.compared(street, street[:1])
        with self.assertRaises(ValueError):
            fa.compared(street, [])

    def test_runs_without_a_partner_are_an_error(self):
        with self.assertRaises(ValueError):
            fa.compared([self.run_of(c1=0.5)], [])


class StoredModel(WatchdogTestCase):
    def test_the_scene_is_unpacked_only_when_it_is_asked_for(self):
        from tools.comparator.collect import ModelRun
        run = ModelRun()
        for level in (10, 20, 30):
            run.add(np.full((4, 4), 255 if level == 20 else 0, np.uint8), np.full((4, 4), level, np.uint8))
        stored = {'masks': run.masks, 'scenes': run.scenes, 'shape': run.shape}
        model = stored_runs.Stored(stored)
        self.assertEqual([int(model.apply(np.zeros((4, 4, 3), np.uint8)).max()) for _ in range(3)], [0, 255, 0])
        self.assertEqual(int(model.scene[0, 0]), 30)
        self.assertEqual(int(model.scene[0, 0]), 30)
        without = stored_runs.Stored({'masks': run.masks})
        self.assertEqual(int(without.apply(np.zeros((4, 4, 3), np.uint8)).max()), 0)


class Videos(WatchdogTestCase):
    def test_no_thermal_video_and_no_video_in_two_sets(self):
        work, check = fa.videos_of('work'), fa.videos_of('check')
        self.assertEqual((len(work), len(check)), (32, 8))
        self.assertFalse(set(work) & set(check))
        self.assertFalse([name for name in work + check if name.startswith('thermal/')])


if __name__ == '__main__':
    unittest.main()
