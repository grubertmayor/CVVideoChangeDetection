"""S14 O: OC-SORT ties a blob that split, merged or grew to the right track, and never two objects to one."""

import unittest

from tests import WatchdogTestCase

import app
import params
from frame_processor import OCSortTracker

FPS = 16.0


def tracker(**settings):
    chosen = dict(app.DEFAULT_SETTINGS, _capture_fps=FPS, **settings)
    out = OCSortTracker(chosen)
    out.update_settings(chosen)
    out.set_frame_size(320, 240)
    out.set_capture_fps(FPS)
    return out


def run(boxes_per_frame, **settings):
    """[{track id: box seen in this frame}] and the tracker."""
    made, seen = tracker(**settings), []
    for index, boxes in enumerate(boxes_per_frame):
        made.update(list(boxes), index, 10.0 + index / FPS)
        seen.append({s['id']: tuple(int(v) for v in s['box']) for s in made.get_track_states() if not s['coasting']})
    return made, seen


def owner(seen, frame, box):
    return next(number for number, found in seen[frame].items() if found == tuple(box))


class SmallerShareTests(WatchdogTestCase):
    def test_a_person_whose_blob_is_only_the_legs_for_a_moment_keeps_the_track(self):
        # whole 20x60, for two frames only the legs 18x14: IoU 0.2, but the legs lie inside; another blob is nearer to it
        whole = [(100 + 3 * i, 80, 120 + 3 * i, 140) for i in range(14)]
        frames = [[box] for box in whole]
        for i in (8, 9):
            x = 100 + 3 * i
            frames[i] = [(x + 1, 126, x + 19, 140)]
        _made, seen = run(frames)
        self.assertEqual(len({number for found in seen for number in found}), 1)

    def test_the_whole_hand_goes_to_the_track_of_its_larger_part(self):
        # SuBSENSE, a hand from the left: two pieces, then the whole for four frames, then gone
        frames = [[(5, 115, 26, 126)], [(32, 81, 43, 91), (6, 115, 56, 129)], [(2, 73, 85, 139), (56, 84, 73, 92)],
                  [(2, 73, 112, 139)], [(2, 73, 117, 139)], [(2, 73, 90, 138)]]
        made, seen = run(frames[:5])
        big = [owner(seen, 2, (2, 73, 85, 139)), owner(seen, 3, (2, 73, 112, 139)), owner(seen, 4, (2, 73, 117, 139))]
        self.assertEqual(len(set(big)), 1)
        # confirmed by the fifth frame at the latest: by its size there, or by the edge rule (S16 R) one frame earlier
        confirmed = [s for s in made.get_track_states() if s['confirmed']]
        self.assertEqual([s['id'] for s in confirmed], big[:1])
        self.assertIn(confirmed[0]['metrics']['reason'], ('large', 'motion'))

    def test_a_real_overlap_wins_over_a_near_centre(self):
        # a wide car, a person in front of it: the person's blob is nearer to the car's centre than the car's own next blob
        frames = [[(100, 100, 180, 130)], [(104, 100, 184, 130)], [(108, 100, 188, 130)],
                  [(130, 100, 206, 130), (136, 60, 148, 98)]]
        _made, seen = run(frames)
        self.assertEqual(owner(seen, 3, (130, 100, 206, 130)), owner(seen, 2, (108, 100, 188, 130)))

    def test_the_setting(self):
        spec = params.PARAM_SPECS['ocsort_ioumin_threshold']
        self.assertTrue(spec.new and spec.ui)
        self.assertIn('[NEW]', spec.tooltip)
        self.assertEqual(spec.tracker_class, params.TRACKER_OCSORT)
        self.assertEqual(app.DEFAULT_SETTINGS['ocsort_ioumin_threshold'], spec.default)


class OtherMeasuresTests(WatchdogTestCase):
    def test_only_a_real_overlap_counts_as_one(self):
        # the car is not seen for a frame; a leaf blinks beside it, another one far away
        car = [[(40 + 4 * i, 100, 120 + 4 * i, 140)] for i in range(8)]
        for measure in ('giou', 'diou', 'ciou', 'ct_dist'):
            with self.subTest(measure):
                _made, seen = run(car + [[(172, 114, 184, 124), (300, 10, 312, 20)]], ocsort_asso_func=measure)
                self.assertNotIn(owner(seen, 7, car[7][0]), seen[8])


class TwoObjectsTests(WatchdogTestCase):
    def test_two_people_who_pass_each_other_keep_their_tracks(self):
        def person(x, y):
            return x, y, x + 16, y + 46
        frames = [[person(60 + 6 * i, 100), person(230 - 6 * i, 108)] for i in range(24)]
        _made, seen = run(frames)
        for index, x, y in ((0, 60, 100), (0, 230, 108)):
            way = 6 if x == 60 else -6
            self.assertEqual(owner(seen, 2, person(x + 2 * way, y)), owner(seen, 23, person(x + 23 * way, y)))

    def test_an_object_that_enters_where_the_first_one_left_is_another_one(self):
        # the first leaves to the right; 0.4 s later a second one comes in there and goes to the left
        first = [[(240 + 8 * i, 100, 258 + 8 * i, 146)] for i in range(7)]
        second = [[(302 - 8 * i, 104, 320 - 8 * i, 150)] for i in range(12)]
        _made, seen = run(first + [[]] * 6 + second)
        self.assertNotEqual(owner(seen, 4, first[4][0]), owner(seen, 20, second[7][0]))

    def test_a_blob_of_another_size_far_away_is_not_the_same_object(self):
        walker = [[(100 + 3 * i, 100, 118 + 3 * i, 146)] for i in range(10)]
        # the walker is hidden, a leaf of 8x8 px blinks one body away
        _made, seen = run(walker + [[(170, 120, 178, 128)]] * 4)
        self.assertNotEqual(owner(seen, 9, walker[9][0]), owner(seen, 12, (170, 120, 178, 128)))


if __name__ == '__main__':
    unittest.main()
