"""tools.opt.event_groups: the GROUP miss rule next to the strict one."""

import unittest

from tests import WatchdogTestCase

from tools.opt.event_groups import box_gap, group_misses, groups


def event(oid, first, detected):
    return {'id': oid, 'tier': 'required', 'first': first, 'detected': detected}


BOXES = {
    'a': (10, 10, 20, 30), 'b': (34, 10, 44, 30),       # 14 px apart
    'c': (100, 10, 110, 30),                              # far from both
    'd': (21, 10, 25, 30),                                # 1 px from a
}


def boxes_at(oid, frame):
    return BOXES.get(oid)


class GroupRuleTests(WatchdogTestCase):
    def test_box_gap(self):
        self.assertEqual(box_gap((0, 0, 10, 10), (5, 5, 15, 15)), 0.0)      # overlap
        self.assertEqual(box_gap((0, 0, 10, 10), (13, 0, 20, 10)), 3.0)
        self.assertEqual(box_gap((0, 0, 10, 10), (13, 14, 20, 20)), 5.0)

    def test_near_objects_appearing_within_1_s_form_a_group(self):
        events = [event('a', 10, False), event('b', 20, True), event('c', 12, False), event('d', 40, False)]
        found = groups(events, boxes_at, fps=15, distance=16)
        self.assertEqual(sorted(sorted(g) for g in found), [['a', 'b'], ['c'], ['d']])   # d: 2 s after a
        strict, group = group_misses(events, found)
        self.assertEqual((strict, group), (3, 2))                     # a is caught through b

    def test_merge_distance_and_time_bound_the_group(self):
        events = [event('a', 10, True), event('b', 20, False)]
        self.assertEqual(len(groups(events, boxes_at, fps=15, distance=12)), 2)    # 14 px > 12
        self.assertEqual(len(groups(events, boxes_at, fps=5, distance=16)), 2)     # 2 s apart at 5 FPS
        self.assertEqual(group_misses(events, groups(events, boxes_at, fps=15, distance=16)), (1, 0))

    def test_only_required_events_are_grouped(self):
        events = [event('a', 10, True), dict(event('b', 12, False), tier='desired')]
        found = groups(events, boxes_at, fps=15, distance=16)
        self.assertEqual(found, [['a']])


if __name__ == '__main__':
    unittest.main()
