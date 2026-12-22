"""tools.opt.attribution: alert on object / 170 zone / empty area / fragment."""

import unittest

from tests import WatchdogTestCase

from tools.opt.attribution import FALSE_ALARM, IGNORED, OBJECT, classify_alert

EVENT_ID, FRAGMENT_ID = 1, 2
OBJECTS = [[10, 10, 30, 50, EVENT_ID], [100, 10, 110, 20, FRAGMENT_ID]]
DONTCARE = [[200, 100, 240, 140]]


class ClassifyTests(WatchdogTestCase):
    def test_alert_on_an_event_object(self):
        self.assertEqual(classify_alert((15, 20, 35, 60), OBJECTS, DONTCARE), (OBJECT, EVENT_ID))

    def test_alert_on_a_filtered_short_fragment_is_not_a_false_alarm(self):
        self.assertEqual(classify_alert((95, 5, 105, 15), OBJECTS, DONTCARE), (OBJECT, FRAGMENT_ID))

    def test_alert_only_on_unknown_zone_is_ignored(self):
        self.assertEqual(classify_alert((210, 110, 260, 160), OBJECTS, DONTCARE), (IGNORED, None))

    def test_alert_on_empty_area_is_a_false_alarm(self):
        self.assertEqual(classify_alert((50, 60, 70, 80), OBJECTS, DONTCARE), (FALSE_ALARM, None))

    def test_object_beats_unknown_and_largest_overlap_wins(self):
        objects = OBJECTS + [[180, 90, 205, 120, 3]]
        self.assertEqual(classify_alert((190, 95, 230, 130), objects, DONTCARE), (OBJECT, 3))
        self.assertEqual(classify_alert((25, 10, 105, 20), OBJECTS, []), (OBJECT, EVENT_ID))

    def test_touching_edges_do_not_overlap(self):
        self.assertEqual(classify_alert((30, 10, 40, 50), OBJECTS, []), (FALSE_ALARM, None))


if __name__ == '__main__':
    unittest.main()
