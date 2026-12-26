"""S13 T5: a confirmed object keeps its id and its box through everything that interrupts its raw track."""

import unittest
from unittest.mock import Mock

import numpy as np

from motion_confirmer import body_size
from tests import WatchdogTestCase
from tests.tracking_helpers import ByHits, Raw, by_hits

from app import DEFAULT_SETTINGS
from frame_processor import BaseProcessor, FrameClock
from motion_confirmer import MotionConfirmer
from object_memory import ObjectMemory

FPS = 16.0
TRACKERS = ('simple', 'ocsort')


def person(x, y=90, w=16, h=40):
    return x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0


class MemoryCase(WatchdogTestCase):
    def setUp(self):
        self.memory = ObjectMemory(MotionConfirmer(frame_size=(320, 180)), memory_s=3.0)
        self.now, self.alerts = 0.0, []

    def frame(self, *states, step=1.0 / FPS):
        """``states``: (raw, box, confirmed)."""
        self.now += step
        self.memory.update([raw.state(self.now, box, confirmed) for raw, box, confirmed in states], self.now, FPS)
        self.alerts += [d['id'] for d in self.memory.alert_details if d['new'] and d['confirmed']]
        return self.memory.confirmed_tracks

    def walk(self, raw, start, frames, speed=2.0, confirmed=True):
        for index in range(frames):
            self.frame((raw, person(start + speed * index), confirmed))
        return start + speed * (frames - 1)

    def nothing(self, frames):
        for _ in range(frames):
            self.frame()


class SameObjectTests(MemoryCase):
    def test_behind_a_pole_and_back(self):
        x = self.walk(Raw(1), 60, 20)
        self.nothing(16)                                        # 1 s: the raw track ended
        shown = self.frame((Raw(2), person(x + 2 * 17), False))
        self.assertEqual(sorted(shown), [1])                    # its box and id at once, without a proof
        self.assertEqual(self.alerts, [1])

    def test_a_slow_one_may_also_come_back_where_it_was_lost(self):
        x = self.walk(Raw(1), 60, 20, speed=1.0)
        self.nothing(16)
        self.assertEqual(sorted(self.frame((Raw(2), person(x), False))), [1])

    def test_after_the_memory_time_it_is_a_new_object(self):
        x = self.walk(Raw(1), 60, 20)
        self.nothing(int(3.3 * FPS))
        self.assertEqual(self.frame((Raw(2), person(x), False)), {})
        self.frame((Raw(3), person(x), True))
        self.assertEqual(len(self.alerts), 2)
        self.assertNotEqual(*self.alerts)

    def test_a_link_pause_does_not_age_it(self):
        x = self.walk(Raw(1), 60, 20, speed=0.5)
        self.assertEqual(sorted(self.frame((Raw(2), person(x + 10), False), step=5.0)), [1])

    def test_legs_and_body_are_one_box_and_one_id(self):
        body, legs = Raw(1), Raw(2)
        for i in range(20):
            x = 60 + 2 * i
            shown = self.frame((body, person(x), True), (legs, (x - 7, 104, x + 7, 116), i > 10))
        self.assertEqual(sorted(shown), [1])
        self.assertEqual((shown[1][1], shown[1][3]), (70.0, 116.0))
        self.assertEqual(self.alerts, [1])

    def stand_and_dissolve(self, body, x):
        """3 s on the spot, then the background learns the middle and only the upper part is left for 2 s."""
        for _ in range(int(3 * FPS)):
            self.frame((body, person(x), True))
        for step in range(int(2 * FPS)):
            self.frame((body, (x - 8, 70, x + 8, max(88, 110 - step)), True))

    def test_the_raw_track_may_jump_to_the_legs_of_a_standing_person(self):
        body, upper = Raw(1), Raw(2)
        x = self.walk(body, 60, 20)
        self.stand_and_dissolve(body, x)
        for _ in range(int(FPS)):
            shown = self.frame((body, (x - 7, 103, x + 7, 110), True), (upper, (x - 8, 70, x + 8, 88), True))
        self.assertEqual((sorted(shown), self.alerts), ([1], [1]))

    def test_somebody_else_at_the_place_of_a_standing_person_is_a_new_object(self):
        body, other = Raw(1), Raw(2)
        x = self.walk(body, 60, 20)
        self.stand_and_dissolve(body, x)
        for step in range(int(FPS)):                             # comes out from behind the person, 2 px per frame
            left = x - 6 + 2 * step
            self.frame((body, (x - 8, 70, x + 8, 88), True), (other, (left, 92, left + 10, 110), True))
        self.assertEqual(len(self.alerts), 2)

    def test_who_gets_out_of_a_car_and_walks_along_it_is_a_new_object_at_once(self):
        """S15 D3: the parts of an object that stands must never swallow somebody who comes later."""
        car, person_ = Raw(1), Raw(2)
        for step in range(20):
            self.frame((car, (20 + 2 * step, 60, 120 + 2 * step, 110), True))
        for _ in range(int(3 * FPS)):
            self.frame((car, (58, 60, 158, 110), True))
        for step in range(int(2 * FPS)):
            self.frame((car, (58, 60, max(88, 158 - 3 * step), 90), True))
        self.assertEqual(self.alerts, [1])
        for step in range(int(FPS)):                             # still beside the car, 25 px in this second
            left = 95 + step * 25 / FPS
            self.frame((car, (58, 60, 88, 90), True), (person_, (left, 80, left + 8, 100), step > FPS / 2))
        self.assertEqual(len(self.alerts), 2)

    def test_a_large_hand_that_stops_before_a_parked_car_alerts_at_once(self):
        """Large and new is an object of its own, wherever it stands (S14 H)."""
        car, hand = Raw(1), Raw(2)
        for step in range(20):
            self.frame((car, (20 + 2 * step, 60, 120 + 2 * step, 110), True))
        for step in range(int(5 * FPS)):                         # parked, and dissolves to a small rest
            self.frame((car, (58, 60, max(88, 158 - max(0, step - 48) * 3), 90 if step > 48 else 110), True))
        self.assertEqual(self.alerts, [1])
        for _ in range(4):
            self.now += 1.0 / FPS
            self.memory.update([car.state(self.now, (58, 60, 88, 90), True),
                                hand.state(self.now, (98, 60, 153, 110), len(hand.times) >= 2, reason='large')], self.now, FPS)
            self.alerts += [d['id'] for d in self.memory.alert_details if d['new'] and d['confirmed']]
        self.assertEqual(len(self.alerts), 2)

    def test_the_part_that_is_left_continues_the_object(self):
        head, legs = Raw(1), Raw(2)
        for i in range(20):
            self.frame((head, person(60 + 2 * i), True))
        for i in range(20, 30):                                  # half hidden: only the head, then also the legs
            x = 60 + 2 * i
            self.frame((head, (x - 5, 70, x + 5, 86), True), *([(legs, (x - 6, 98, x + 6, 110), False)] if i > 26 else []))
        self.assertEqual(sorted(self.frame((legs, person(120), False))), [1])          # the legs grew to the whole body
        self.assertEqual(self.alerts, [1])

    def test_a_raw_track_that_hops_to_a_leaf_does_not_take_the_id_along(self):
        raw = Raw(1)
        x = self.walk(raw, 60, 20)
        self.assertEqual(self.frame((raw, person(x + 150, w=8, h=14), True)), {})
        self.assertEqual(sorted(self.frame((Raw(2), person(x + 4), False))), [1])

    def test_the_raw_tracker_starts_over_after_an_exposure_change(self):
        x = self.walk(Raw(1), 60, 20)
        self.memory.forget_tracks()
        self.nothing(8)
        self.assertEqual(sorted(self.frame((Raw(1), person(x + 16), False))), [1])


class AnotherObjectTests(MemoryCase):
    def test_the_next_car_on_the_same_road(self):
        car = lambda x: (x - 20, 80, x + 20, 100)
        first, second = Raw(1), Raw(2)
        for i in range(12):
            self.frame((first, car(60 + 10 * i), True))
        self.nothing(16)                                         # it drove on behind a house; the next one follows
        for i in range(12):
            shown = self.frame((second, car(150 + 10 * i), i > 6))
        self.assertEqual(len(set(self.alerts)), 2)
        self.assertEqual(sorted(shown), [self.alerts[1]])

    def test_what_drove_out_of_the_picture_is_forgotten(self):
        x = self.walk(Raw(1), 262, 12, speed=5.0)
        self.nothing(4)
        self.assertEqual(self.memory.objects, {})
        self.assertGreater(x, 300)

    def test_a_second_object_that_enters_where_the_first_was_lost(self):
        x = self.walk(Raw(1), 60, 20)
        self.nothing(8)
        other = Raw(2)
        for i in range(24):                                      # it comes from there, the opposite way
            self.frame((other, person(x - 2 * i), i > 12))
        self.assertEqual(self.alerts[0], 1)
        self.assertEqual(len(self.alerts), 2)
        self.assertNotEqual(self.alerts[1], 1)

    def test_far_away_or_of_another_size(self):
        for where in (person(260), person(100, w=60, h=150), person(100, w=4, h=9)):
            with self.subTest(box=where):
                self.setUp()
                self.walk(Raw(1), 60, 20)
                self.nothing(4)
                self.assertEqual(self.frame((Raw(2), where, False)), {})

    def test_a_blob_that_was_there_all_the_time_is_not_the_lost_object(self):
        raw, leaf = Raw(1), Raw(2)
        for i in range(20):
            self.frame((raw, person(60 + 2 * i), True), (leaf, person(126, y=80, w=10, h=14), False))
        for _ in range(4):
            self.assertEqual(self.frame((leaf, person(126, y=80, w=10, h=14), False)), {})

    def test_uncovered_background_that_stands_still_ends_the_object(self):
        x = self.walk(Raw(1), 60, 20)
        self.nothing(4)
        ghost = Raw(2)
        shown = [bool(self.frame((ghost, person(x), False))) for _ in range(int(4 * FPS))]
        self.assertTrue(shown[0])
        self.assertFalse(shown[-1])
        self.assertLessEqual(sum(shown) / FPS, 2.6)
        self.assertEqual(self.alerts, [1])

    def large(self, raw, box, reason='large'):
        """One frame of a track that its size has confirmed; the tracker never judges it again."""
        self.now += 1.0 / FPS
        self.memory.update([raw.state(self.now, box, len(raw.times) >= 2, reason=reason)], self.now, FPS)
        self.alerts += [d['id'] for d in self.memory.alert_details if d['new'] and d['confirmed']]

    def test_a_large_second_object_that_goes_the_other_way_alerts(self):
        x = 0
        first, second = Raw(1), Raw(2)
        for i in range(20):
            x = 60 + 4 * i
            self.large(first, person(x, w=60, h=50))
        self.nothing(8)
        for i in range(30):
            self.large(second, person(x - 5 * i, w=62, h=50))
        self.assertEqual(len(self.alerts), 2)

    def test_a_large_object_that_enters_there_and_stops_alerts(self):
        first, second = Raw(1), Raw(2)
        for i in range(20):
            self.large(first, person(160 + (i % 2), w=60, h=50))
        self.nothing(8)
        for _ in range(int(4 * FPS)):
            self.large(second, person(168, w=62, h=50))
        self.assertEqual(len(self.alerts), 2)

    def test_a_hand_that_came_in_through_the_edge_there_and_stops_alerts(self):
        """S16 E: its proof says no more about its way than the size does."""
        first, second = Raw(1), Raw(2)
        for i in range(20):
            self.large(first, person(14 + (i % 2), w=28, h=20), 'motion')
        self.nothing(8)
        for _ in range(int(4 * FPS)):
            self.large(second, person(15, w=30, h=20), 'entered')
        self.assertEqual(len(self.alerts), 2)

    def test_two_objects_that_cross_keep_two_ids(self):
        a, b = Raw(1), Raw(2)
        for i in range(40):
            shown = self.frame((a, person(60 + 4 * i), True), (b, person(220 - 4 * i), True))
        self.assertEqual(sorted(shown), sorted(set(self.alerts)))
        self.assertEqual(len(self.alerts), 2)


class ProcessorTests(WatchdogTestCase):
    """Both trackers behind the shared processor, blobs by hand."""

    def setUp(self):
        self.enterContext(by_hits())

    def processor(self, kind, **settings):
        processor = BaseProcessor(dict(DEFAULT_SETTINGS, tracker_type=kind, _capture_fps=FPS, **settings))
        processor.detection_enabled = True
        self.now, self.frames, self.alerts = 0.0, 0, []
        return processor

    def feed(self, processor, *boxes, step=1.0 / FPS):
        self.now += step
        self.frames += 1
        processor.blobs[:] = [Mock(minX=b[0], minY=b[1], maxX=b[2], maxY=b[3], area=500, fill=0.8) for b in boxes]
        timer = Mock(timings={})
        *_rest, shown, new = processor._update_tracking(np.zeros((180, 320, 3), np.uint8), self.frames, timer, self.now)
        self.alerts += new
        return processor._ids_for(shown)

    def test_the_id_survives_a_pole_a_pause_and_a_reconnect(self):
        for kind in TRACKERS:
            for name in ('pole', 'pause', 'reconnect'):
                with self.subTest(tracker=kind, what=name):
                    processor = self.processor(kind)
                    for i in range(16):
                        ids = self.feed(processor, person(60 + 2 * i))
                    if name == 'pole':
                        for _ in range(16):
                            self.feed(processor)
                    elif name == 'reconnect':
                        processor.video_resumed()
                    again = self.feed(processor, person(124), step=1.0 if name != 'pole' else 1.0 / FPS)
                    self.assertEqual((again, len(self.alerts)), (ids, 1))

    def test_stopping_the_detector_forgets_the_objects(self):
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                processor = self.processor(kind)
                for i in range(16):
                    self.feed(processor, person(60 + 2 * i))
                generation = processor.alert_generation if hasattr(processor, 'alert_generation') else 0
                processor.reset_alerts()
                self.assertEqual(processor.alert_generation, generation + 1)
                self.assertEqual(processor._object_memory().objects, {})

    def test_a_second_object_at_the_same_place_alerts(self):
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                processor = self.processor(kind)
                for i in range(16):
                    self.feed(processor, person(60 + 3 * i))
                for _ in range(8):
                    self.feed(processor)
                for i in range(30):                                # comes out where the first went, the other way
                    self.feed(processor, person(105 - 3 * i))
                self.assertEqual(len(set(self.alerts)), 2)

    def test_the_next_one_on_the_same_path_at_the_same_speed_alerts(self):
        body = body_size(person(0))
        step = 0.8 * body / FPS
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                processor = self.processor(kind)
                for i in range(16):
                    self.feed(processor, person(60 + step * i))
                for _ in range(int(0.8 * FPS)):
                    self.feed(processor)
                for i in range(30):                                # comes out where the first went, and follows it
                    self.feed(processor, person(60 + step * (16 + i)))
                self.assertEqual(len(set(self.alerts)), 2)

    def test_after_a_long_outage_nothing_is_the_old_object(self):
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                processor = self.processor(kind)
                for i in range(16):
                    self.feed(processor, person(60 + 2 * i))
                for _ in range(16):
                    self.feed(processor, person(92))
                self.feed(processor, person(92), step=300.0)
                for i in range(24):
                    self.feed(processor, person(92 + 2 * i))
                self.assertEqual(len(set(self.alerts)), 2)

    def test_an_object_that_never_came_back_is_reported_once(self):
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                processor = self.processor(kind)
                for i in range(16):
                    self.feed(processor, person(60 + 2 * i))
                processor._mask = np.zeros((180, 320), np.uint8)
                ended = []
                for _ in range(int(5 * FPS)):
                    self.feed(processor)
                    ended += processor.box_lost
                self.assertEqual([gap[2] for gap in ended], ['mask'])

    def test_why_the_box_was_away(self):
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                processor = self.processor(kind)
                for i in range(16):
                    self.feed(processor, person(60 + 2 * i))
                self.feed(processor, person(124), step=1.0)
                self.assertEqual([(reason, round(seconds, 1)) for _id, seconds, reason in processor.box_gaps],
                                 [('frames', 1.0)])
                processor._mask = np.zeros((180, 320), np.uint8)
                for _ in range(16):
                    self.feed(processor)
                self.feed(processor, person(150))
                self.assertEqual([gap[2] for gap in processor.box_gaps], ['mask'])
                processor._mask[80:86, 140:190] = 255               # something is left of it, too small for the filter
                for _ in range(16):
                    self.feed(processor)
                self.feed(processor, person(158))
                self.assertEqual([gap[2] for gap in processor.box_gaps], ['filtered'])


class ClockTests(WatchdogTestCase):
    def test_real_time_and_a_clock_that_jumps(self):
        clock = FrameClock()
        self.assertAlmostEqual(clock.tick(100.0, 10.0), 0.1)
        self.assertAlmostEqual(clock.tick(100.5, 10.0), 0.6)
        self.assertAlmostEqual(clock.tick(20.0, 10.0), 0.7)          # another stream: its clock starts anywhere
        self.assertAlmostEqual(clock.tick(20.2, 10.0), 0.9)
        self.assertAlmostEqual(clock.tick(20.2, 10.0), 1.0)          # the same stamp twice
        self.assertAlmostEqual(clock.tick(None, 10.0), 1.1)


class RealProofTests(WatchdogTestCase):
    """The same seam with the real motion proof: a blob that stands still is never an object of its own."""

    processor, feed = ProcessorTests.processor, ProcessorTests.feed

    def test_a_blob_older_than_the_track_history_is_not_the_lost_object(self):
        for kind in TRACKERS:
            with self.subTest(tracker=kind):
                processor = self.processor(kind)
                step = 25.0 / FPS                                       # px per frame, 25 px/s
                for i in range(int(3 * FPS)):
                    self.feed(processor, person(20 + step * i), person(20 + 25 * 5.1))
                self.assertEqual(len(self.alerts), 1)
                for _ in range(int(2.8 * FPS)):                         # its way leads to the blob that was always there
                    self.feed(processor, person(20 + 25 * 5.1))
                    self.assertEqual(processor._object_memory().confirmed_tracks, {})


if __name__ == '__main__':
    unittest.main()
