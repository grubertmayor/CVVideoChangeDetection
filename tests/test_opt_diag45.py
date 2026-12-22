"""Stage 4-5 review: first pipeline stage where a missed event is lost."""

import unittest

from tests import WatchdogTestCase

from tools.opt.diag_stage45 import first_lost_stage


def frame(raw=0.0, pre=None, final=False, merged=False, track=None, confirmed=False, fails=()):
    return {'raw': raw, 'pre': pre, 'final': final, 'merged': merged, 'track': track,
            'confirmed': confirmed, 'fails': list(fails)}


class FirstLostStageTests(WatchdogTestCase):
    def test_never_covered_by_the_model(self):
        self.assertEqual(first_lost_stage([frame(raw=0.4), frame(raw=0.1)], 0.5, 80), ('model', ''))

    def test_covered_but_blob_below_min_area(self):
        frames = [frame(raw=0.9, pre=(50, 0.6)), frame(raw=0.8, pre=(70, 0.6))]
        self.assertEqual(first_lost_stage(frames, 0.5, 80), ('size', 'min_area'))

    def test_covered_but_removed_by_fill_ratio(self):
        self.assertEqual(first_lost_stage([frame(raw=0.9, pre=(200, 0.1))], 0.5, 80), ('size', 'fill/max_area'))

    def test_covered_but_no_blob_after_morphology(self):
        self.assertEqual(first_lost_stage([frame(raw=0.9)], 0.5, 80), ('size', 'morphology'))

    def test_every_final_blob_merged_with_another_object(self):
        frames = [frame(raw=0.9, pre=(200, 0.5), final=True, merged=True)]
        self.assertEqual(first_lost_stage(frames, 0.5, 80), ('merged', ''))

    def test_tracked_but_not_confirmed_reports_the_most_failed_test(self):
        frames = [frame(raw=0.9, pre=(200, 0.5), final=True, track=1, fails=['window']),
                  frame(raw=0.9, pre=(200, 0.5), final=True, track=1, fails=['displacement', 't_stat']),
                  frame(raw=0.9, pre=(200, 0.5), final=True, track=1, fails=['displacement'])]
        self.assertEqual(first_lost_stage(frames, 0.5, 80), ('not_confirmed', 'displacement'))

    def test_track_lost_when_the_object_changes_identity(self):
        frames = [frame(raw=0.9, pre=(200, 0.5), final=True, track=1, fails=['window']),
                  frame(raw=0.9, pre=(200, 0.5), final=True, track=2, fails=['window'])]
        self.assertEqual(first_lost_stage(frames, 0.5, 80), ('not_confirmed', 'track fragmented (new identity)'))

    def test_blob_but_no_track(self):
        frames = [frame(raw=0.9, pre=(200, 0.5), final=True)]
        self.assertEqual(first_lost_stage(frames, 0.5, 80), ('not_confirmed', 'not tracked'))

    def test_confirmed_only_after_the_window(self):
        frames = [frame(raw=0.9, pre=(200, 0.5), final=True, track=1, fails=['t_stat'])]
        self.assertEqual(first_lost_stage(frames, 0.5, 80, confirmed_after=True), ('late', ''))

    def test_confirmed_but_the_alert_went_elsewhere(self):
        frames = [frame(raw=0.9, pre=(200, 0.5), final=True, track=1, confirmed=True)]
        self.assertEqual(first_lost_stage(frames, 0.5, 80, alert_fate='ignored'), ('suppressed', 'ignored'))
        self.assertEqual(first_lost_stage(frames, 0.5, 80), ('other', ''))


if __name__ == '__main__':
    unittest.main()
