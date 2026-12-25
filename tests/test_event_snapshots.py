"""P1.10: one set of event files per new track (best frame, annotated, crop, first detection)."""

import os
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import cv2
import numpy as np

import app
from event_snapshots import EventSnapshots, TrackEvent, best_score, crop_rect, event_file_names
from params import PARAM_SPECS
from tests import WatchdogTestCase


class FakeWriter:
    def __init__(self):
        self.events = []

    def enqueue_track_event(self, event):
        self.events.append(event)


def frame(value=0, width=320, height=240):
    return np.full((height, width, 3), value, np.uint8)


def run(snapshots, steps):
    """steps: (time_s, frame, {id: box}, new ids); returns the frames pushed."""
    frames = []
    for sequence, (t, image, boxes, new) in enumerate(steps, start=1):
        snapshots.push(image, sequence, t, boxes)
        snapshots.new_tracks(new)
        frames.append(image)
    return frames


class OneSetPerTrackTests(WatchdogTestCase):
    def test_two_new_tracks_at_once_get_two_sets(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=0)
        run(snapshots, [(0.0, frame(), {1: (10, 10, 50, 50), 2: (100, 100, 150, 150)}, [1, 2])])
        self.assertEqual(sorted(event.track_id for event in writer.events), [1, 2])

    def test_a_track_never_gets_a_second_set(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=100)
        box = {3: (10, 10, 50, 50)}
        run(snapshots, [(0.00, frame(), box, [3]), (0.05, frame(), box, [3]), (0.20, frame(), box, [3]),
                        (0.40, frame(), box, [3])])
        snapshots.flush()
        self.assertEqual([event.track_id for event in writer.events], [3])

    def test_every_new_track_gets_a_set_even_when_it_vanishes_at_once(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=300)
        run(snapshots, [(0.0, frame(), {4: (10, 10, 50, 50)}, [4]), (0.1, frame(), {}, [])])
        snapshots.flush()                               # stop / reconnect: pending events are written
        self.assertEqual([event.track_id for event in writer.events], [4])

    def test_an_id_reused_after_a_processor_reset_gets_a_new_set(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=0)
        snapshots.push(frame(), 1, 0.0, {1: (10, 10, 50, 50)}, generation=0)
        snapshots.new_tracks([1])
        # reconnect: reset_alerts() restarts the ids; the new object 1 is seen before it is confirmed
        for index in range(20):
            snapshots.push(frame(), 2 + index, 1.0 + index / 15, {1: (200, 100, 260, 160)}, generation=1)
            snapshots.new_tracks([])
        snapshots.push(frame(), 30, 3.0, {1: (200, 100, 260, 160)}, generation=1)
        snapshots.new_tracks([1])
        self.assertEqual([event.track_id for event in writer.events], [1, 1])

    def test_a_reset_writes_what_is_pending(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=1000)
        snapshots.push(frame(), 1, 0.0, {2: (10, 10, 50, 50)}, generation=0)
        snapshots.new_tracks([2])
        snapshots.push(frame(), 2, 0.1, {}, generation=1)
        self.assertEqual([event.track_id for event in writer.events], [2])

    def test_a_seek_back_in_a_file_writes_what_is_pending(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=1000)
        snapshots.push(frame(), 100, 10.0, {2: (10, 10, 50, 50)})
        snapshots.new_tracks([2])
        snapshots.push(frame(), 1, 0.0, {})
        self.assertEqual([event.track_id for event in writer.events], [2])

    def test_a_writer_that_is_shutting_down_does_not_stop_the_loop(self):
        class Closed:
            def enqueue_track_event(self, event):
                raise RuntimeError('Screenshot writer is already shutting down.')
        snapshots = EventSnapshots(Closed(), ring_frames=15, window_ms=1000)
        run(snapshots, [(0.0, frame(), {1: (10, 10, 50, 50), 2: (60, 60, 90, 90)}, [1, 2])])
        with self.assertLogs('event_snapshots', 'WARNING'):
            snapshots.flush()                              # both tried, nothing raised


class BestFrameTests(WatchdogTestCase):
    def test_the_largest_box_within_the_window_is_chosen(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=300)
        frames = run(snapshots, [
            (0.00, frame(1), {5: (10, 10, 30, 30)}, []),         # first detection, small
            (0.10, frame(2), {5: (10, 10, 40, 40)}, [5]),        # confirmation
            (0.20, frame(3), {5: (10, 10, 80, 80)}, []),         # the largest, in the window
            (0.35, frame(4), {5: (10, 10, 60, 60)}, []),
            (0.45, frame(5), {5: (10, 10, 200, 200)}, []),       # after the window
        ])
        event = writer.events[0]
        self.assertIs(event.best_frame, frames[2])
        self.assertEqual(event.best_box, (10, 10, 80, 80))
        self.assertIs(event.first_frame, frames[0])
        self.assertEqual(event.first_box, (10, 10, 30, 30))

    def test_a_box_fully_inside_the_image_beats_a_larger_cut_one(self):
        self.assertGreater(best_score((10, 10, 60, 60), 320, 240), best_score((0, 10, 200, 200), 320, 240))
        self.assertGreater(best_score((10, 10, 60, 60), 320, 240), best_score((100, 100, 320, 200), 320, 240))

    def test_the_first_frame_is_left_out_when_it_is_the_best_one(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=0)
        run(snapshots, [(0.0, frame(), {6: (10, 10, 90, 90)}, []), (0.1, frame(), {6: (10, 10, 50, 50)}, [6])])
        self.assertIsNone(writer.events[0].first_frame)

    def test_first_and_best_from_the_same_sequence_give_no_first_file(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=0)
        image = frame(7)
        # the same reader frame handed over twice (e.g. a re-analysed frame): one entry, one frame
        snapshots.push(image, 5, 0.0, {8: (10, 10, 40, 40)})
        snapshots.push(image.copy(), 5, 0.0, {8: (10, 10, 90, 90)})
        snapshots.new_tracks([8])
        event = writer.events[0]
        self.assertIsNone(event.first_frame)
        self.assertEqual(event.sequences, {'first': 5, 'best': 5})

    def test_one_reader_frame_enters_the_ring_once(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=15, window_ms=0)
        image = frame(3)
        snapshots.push(image, 1, 0.0, {1: (10, 10, 20, 20)})
        snapshots.push(image, 2, 0.1, {1: (10, 10, 20, 20)})      # same array under another number
        snapshots.push(frame(4), 3, 0.2, {1: (10, 10, 20, 20)})
        self.assertEqual([entry[1] for entry in snapshots._ring], [1, 3])

    def test_the_ring_keeps_only_the_last_frames(self):
        writer = FakeWriter()
        snapshots = EventSnapshots(writer, ring_frames=3, window_ms=0)
        frames = run(snapshots, [(0.1 * i, frame(i), {7: (10, 10, 20 + i, 20 + i)}, []) for i in range(6)])
        snapshots.new_tracks([7])
        self.assertIs(writer.events[0].first_frame, frames[3])     # the oldest one still buffered


class CropTests(WatchdogTestCase):
    def test_the_margin_is_added_around_the_box(self):
        self.assertEqual(crop_rect((100, 100, 200, 140), 640, 480, 0.15, 0), (85, 94, 215, 146))

    def test_a_tiny_box_gets_the_minimum_size(self):
        x1, y1, x2, y2 = crop_rect((300, 200, 304, 204), 640, 480, 0.15, 160)
        self.assertEqual((x2 - x1, y2 - y1), (160, 160))
        self.assertTrue(x1 <= 300 and x2 >= 304 and y1 <= 200 and y2 >= 204)

    def test_the_crop_is_clamped_to_the_image(self):
        self.assertEqual(crop_rect((0, 0, 10, 10), 640, 480, 0.15, 160), (0, 0, 160, 160))
        self.assertEqual(crop_rect((630, 470, 640, 480), 640, 480, 0.15, 160), (480, 320, 640, 480))
        self.assertEqual(crop_rect((10, 10, 20, 20), 100, 80, 0.15, 160), (0, 0, 100, 80))


class FileNameTests(WatchdogTestCase):
    def test_names_carry_the_time_and_the_track(self):
        names = event_file_names('20261205_101112_345', 7)
        self.assertEqual(names, {
            'full': '20261205_101112_345_track7_full.jpg',
            'annotated': '20261205_101112_345_track7_annotated.jpg',
            'crop': '20261205_101112_345_track7_crop.jpg',
            'first': '20261205_101112_345_track7_first.jpg',
        })


def _event(track_id=1, first=True):
    # a smooth picture: JPEG keeps it close, so 'clean' can be checked against the source
    ys, xs = np.mgrid[0:240, 0:320]
    best = np.dstack([(xs * 255 // 319), (ys * 255 // 239), np.full_like(xs, 40 * track_id % 255)]).astype(np.uint8)
    return TrackEvent(track_id=track_id, stamp='20261205_101112_345', best_frame=best,
                      best_box=(40, 50, 120, 150), first_frame=best[::-1].copy() if first else None,
                      first_box=(30, 40, 60, 80))


class WriterTests(WatchdogTestCase):
    def test_one_event_gives_four_jpeg_files_and_the_full_one_is_clean(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = app.ScreenshotWriter(folder)
            writer.start()
            event = _event()
            clean = event.best_frame.copy()
            writer.enqueue_track_event(event)
            self.assertTrue(writer.stop_saving())
            names = sorted(path.name for path in Path(folder).iterdir())
            self.assertEqual(names, sorted(event_file_names(event.stamp, 1).values()))
            full = cv2.imread(str(Path(folder) / event_file_names(event.stamp, 1)['full']))
            self.assertEqual(full.shape, (240, 320, 3))
            self.assertLess(np.abs(full.astype(int) - clean).mean(), 12)       # JPEG, no overlay
            self.assertTrue(np.array_equal(event.best_frame, clean))          # the source untouched
            annotated = cv2.imread(str(Path(folder) / event_file_names(event.stamp, 1)['annotated']))
            self.assertGreater(np.abs(annotated.astype(int) - full).max(), 100)  # box and text drawn
            crop = cv2.imread(str(Path(folder) / event_file_names(event.stamp, 1)['crop']))
            self.assertEqual(crop.shape[:2], (160, 160))

    def test_no_first_file_when_the_first_frame_is_the_best(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = app.ScreenshotWriter(folder)
            writer.start()
            writer.enqueue_track_event(_event(first=False))
            self.assertTrue(writer.stop_saving())
            self.assertEqual(len(list(Path(folder).glob('*_first.jpg'))), 0)
            self.assertEqual(len(list(Path(folder).glob('*.jpg'))), 3)

    def test_a_full_queue_drops_the_oldest_job_and_counts_it(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = app.ScreenshotWriter(folder, max_jobs=2)          # not started: nothing drains
            for track_id in (1, 2, 3, 4):
                writer.enqueue_track_event(_event(track_id))
            self.assertEqual(writer.dropped, 2)
            self.assertEqual([job.track_id for job in writer.pending_jobs()], [3, 4])

    def test_stop_waits_a_bounded_time(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = app.ScreenshotWriter(folder)
            writer.start()
            for track_id in range(10):
                writer.enqueue_track_event(_event(track_id))
            started = time.monotonic()
            self.assertTrue(writer.stop_saving(timeout=5000))
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertEqual(len(list(Path(folder).glob('*_full.jpg'))), 10)

    def test_the_jpeg_quality_is_a_setting(self):
        with tempfile.TemporaryDirectory() as folder:
            sizes = []
            for quality in (50, 95):
                writer = app.ScreenshotWriter(Path(folder) / str(quality))
                (Path(folder) / str(quality)).mkdir()
                writer.start()
                event = _event()
                event.jpeg_quality = quality
                writer.enqueue_track_event(event)
                self.assertTrue(writer.stop_saving())
                sizes.append(next((Path(folder) / str(quality)).glob('*_full.jpg')).stat().st_size)
            self.assertLess(sizes[0], sizes[1])


class SettingsTests(WatchdogTestCase):
    def test_the_event_settings_are_registered(self):
        expected = {'event_ring_frames': 15, 'event_best_window_ms': 300, 'event_jpeg_quality': 90,
                    'event_crop_margin': 0.15, 'event_crop_min_px': 160}
        for key, default in expected.items():
            spec = PARAM_SPECS[key]
            self.assertEqual(spec.default, default, key)
            self.assertTrue(spec.new, key)
            self.assertEqual(spec.section, 'Тривога та вивід', key)


class WorkerTests(WatchdogTestCase):
    """The loop hands frames over by reference: no full-res copy per processed frame."""

    def _worker(self, writer):
        return app.CaptureWorker('rtsp', 'rtsp://camera.example/live', None, dict(app.DEFAULT_SETTINGS),
                                 screenshot_writer=writer)

    def test_the_worker_pushes_the_reader_frame_itself_with_full_res_boxes(self):
        writer = FakeWriter()
        worker = self._worker(writer)
        self.assertIsInstance(worker._snapshots, EventSnapshots)
        image = np.zeros((480, 640, 3), np.uint8)
        processing = np.zeros((120, 160, 3), np.uint8)
        result = {'track_boxes': {9: (10, 20, 30, 40)}, 'new_tracks': [9]}
        worker._record_event_frame(result, image, processing, (0, 0), 5, 1.0)
        worker._snapshots.flush()
        event = writer.events[0]
        self.assertIs(event.best_frame, image)
        self.assertEqual(event.best_box, (40, 80, 120, 160))

    def test_no_full_res_copy_per_processed_frame(self):
        import tracemalloc
        writer = FakeWriter()
        worker = self._worker(writer)
        frames = [np.zeros((1080, 1920, 3), np.uint8) for _ in range(40)]     # 6.2 MB each
        processing = np.zeros((180, 320, 3), np.uint8)
        tracemalloc.start()
        try:
            base = tracemalloc.get_traced_memory()[0]
            for index, image in enumerate(frames):
                result = {'track_boxes': {1: (10, 10, 40, 40), 2: (100, 50, 150, 120)},
                          'new_tracks': [1, 2] if index == 0 else []}
                worker._record_event_frame(result, image, processing, (1, -1), index + 1, index / 15.0)
            grown = tracemalloc.get_traced_memory()[1] - base
        finally:
            tracemalloc.stop()
        self.assertLess(grown, 1_000_000)               # far below one 6.2 MB frame
        self.assertEqual(len(writer.events), 2)

    def test_a_new_track_missing_from_track_boxes_still_gets_a_set(self):
        writer = FakeWriter()
        worker = self._worker(writer)
        image = np.zeros((480, 640, 3), np.uint8)
        processing = np.zeros((120, 160, 3), np.uint8)
        result = {'track_boxes': {}, 'confirmed_boxes': [(10, 20, 30, 40)], 'confirmed_ids': [4], 'new_tracks': [4]}
        worker._record_event_frame(result, image, processing, (0, 0), 5, 1.0)
        worker._snapshots.flush()
        self.assertEqual([(event.track_id, event.best_box) for event in writer.events], [(4, (40, 80, 120, 160))])

    def test_a_video_file_worker_records_events_too(self):
        worker = app.CaptureWorker('file', 'clip.avi', None, dict(app.DEFAULT_SETTINGS),
                                   screenshot_writer=FakeWriter())
        self.assertIsInstance(worker._snapshots, EventSnapshots)


class SessionDirectoryTests(WatchdogTestCase):
    def test_session_directories_increment(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / 'screenshots'
            self.assertEqual(app.create_session_directory(root).name, 'session1')
            self.assertEqual(app.create_session_directory(root).name, 'session2')


class ProcessorTrackBoxesTests(WatchdogTestCase):
    def test_the_result_has_the_box_of_a_track_before_it_is_confirmed(self):
        from tests.tracking_helpers import by_hits
        self.enterContext(by_hits())                 # the proof itself: test_motion_confirmation
        from tests.test_alerts import AlertEventTests
        case = AlertEventTests('test_result_exposes_confirmed_boxes_and_new_tracks')
        processor = case._processor([case._mask((4, 8, 16, 20)), case._mask((6, 8, 18, 20))])
        image = np.zeros((48, 64, 3), np.uint8)                      # as large as the masks
        first = processor.process_frame(image, frame_idx=1)
        second = processor.process_frame(image, frame_idx=2)
        self.assertEqual(first['new_tracks'], [])
        self.assertEqual(list(first['track_boxes']), [1])             # seen, not confirmed yet
        self.assertEqual(second['new_tracks'], [1])
        self.assertIn(1, second['track_boxes'])


class DroppedCountUiTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.application = QApplication.instance() or QApplication([])

    def test_the_window_shows_how_many_events_were_dropped(self):
        from unittest.mock import patch
        from PySide6.QtCore import QSettings
        with tempfile.TemporaryDirectory() as folder:
            store = QSettings(str(Path(folder) / 's.ini'), QSettings.IniFormat)
            with patch.object(app.MainWindow, '_start_gstreamer_probe'), \
                    patch.object(app, 'QSettings', return_value=store):
                window = app.MainWindow(None, None)
            try:
                self.assertTrue(window.screenshot_dropped_label.isHidden())
                window._screenshots_dropped(3)
                self.assertFalse(window.screenshot_dropped_label.isHidden())
                self.assertIn('3', window.screenshot_dropped_label.text())
            finally:
                window.close()
