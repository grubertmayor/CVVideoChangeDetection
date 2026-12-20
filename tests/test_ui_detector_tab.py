"""S10 U8: Детектор: stage table with p95 and the budget bar, «мін. рух» explained, events gallery, camera for
detection (saved in the profile), basic / advanced parameters (the classic window keeps all)."""
import os
import shutil
import tempfile
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
from params import PARAM_SPECS  # noqa: E402
from robot.cameras import Camera  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from ui.detector_panels import EventsGallery, StageTable, p95, recent_images  # noqa: E402


class StageTableTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_p95_per_stage_and_the_budget_of_the_algorithm(self):
        table = StageTable()
        for i in range(100):
            table.update_metrics({'фон': 20.0 + (i % 10), 'трекер': 5.0}, 'subsense')
        self.assertEqual(p95([float(x) for x in range(101)]), 95.0)
        cells = [[table.table.item(r, c).text() for c in range(3)] for r in range(table.table.rowCount())]
        self.assertEqual(cells[0], ['фон', '29.0', '29.0'])
        self.assertEqual(cells[-1][0], 'усього')
        self.assertEqual(cells[-1][2], '34.0')
        self.assertIn('p95 34.0 мс із 50 мс', table.budget.format())
        self.assertIn('у межах', table.budget.format())
        self.assertEqual(table.budget.value(), 68)
        table.reset()
        for _ in range(20):
            table.update_metrics({'фон': 35.0}, 'gsoc')
        self.assertIn('понад ціль', table.budget.format())               # GSOC: target 30, limit 40
        for _ in range(200):
            table.update_metrics({'фон': 45.0}, 'gsoc')
        self.assertIn('понад ліміт', table.budget.format())
        self.assertTrue(table.budget.property('over'))
        table.update_metrics({'фон': 10.0}, 'mog2')
        self.assertIn('не задано', table.budget.format())                # no budget for MOG2 in CLAUDE.md
        self.assertIn('мін. рух', table.min_move.text())


class GalleryTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_the_newest_snapshots_and_open(self):
        folder = tempfile.mkdtemp(prefix='events_')
        self.addCleanup(shutil.rmtree, folder, True)
        os.makedirs(os.path.join(folder, 'event_0002'))
        for i, name in enumerate(('a.jpg', 'b.png', os.path.join('event_0002', 'c.jpg'), 'notes.txt')):
            path = os.path.join(folder, name)
            if name.endswith('.txt'):
                open(path, 'w').close()
            else:
                image = QImage(64, 36, QImage.Format.Format_RGB32)
                image.fill(0xff0000 + i)
                image.save(path)
            os.utime(path, (1000 + i, 1000 + i))
        self.assertEqual([os.path.basename(p) for p in recent_images(folder)], ['c.jpg', 'b.png', 'a.jpg'])
        opened = []
        gallery = EventsGallery(folder, open_url=opened.append)
        self.addCleanup(gallery.shutdown)
        gallery.show()
        QApplication.processEvents()
        self.assertEqual(gallery.list.count(), 3)
        gallery.list.itemDoubleClicked.emit(gallery.list.item(0))
        self.assertTrue(opened[-1].endswith('c.jpg'))
        gallery.open_folder.click()
        self.assertEqual(opened[-1], folder)
        gallery.close()


class DetectorTabWindowTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        cameras = (Camera('front', hd_url='rtsp://10.0.0.5/hd', sd_url='rtsp://10.0.0.5/sd'),
                   Camera('rear', hd_url='rtsp://10.0.0.6/hd', sd_url='rtsp://10.0.0.6/sd'))
        ProfileStore().add(RobotProfile('det8', 'tcp_client', '127.0.0.1', 5760, cameras=cameras), overwrite=True)
        self.addCleanup(lambda: 'det8' in ProfileStore().names() and ProfileStore().remove('det8'))
        self.window = app.MainWindow(None, None)
        self.addCleanup(self.close)
        self.window.show()

    def close(self):
        self.window.close()
        QApplication.processEvents()

    def open(self, profile='det8'):
        window = self.window
        window._fill_start_choices()
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
        window.ip_profile_combo.setCurrentIndex(window.ip_profile_combo.findData(profile))
        window._confirm_selection()
        QApplication.processEvents()

    WHOLE = ('MOG2', 'OC-SORT')                  # algorithm subsections with no basic row: shown whole

    def advanced_rows_visible(self):
        rows = {key: label.parentWidget() for key, label in self.window._param_labels.items()}
        return [key for key, row in rows.items() if PARAM_SPECS[key].group == 'Advanced' and not row.isHidden()
                and PARAM_SPECS[key].subsection not in self.WHOLE]

    def test_advanced_parameters_behind_the_toggle_in_the_ip_window_only(self):
        self.open()
        self.assertEqual(self.advanced_rows_visible(), [])
        basic = [k for k, label in self.window._param_labels.items() if PARAM_SPECS[k].group == 'Basic']
        self.assertTrue(basic and not any(self.window._param_labels[k].parentWidget().isHidden() for k in basic))
        self.window.show_advanced_params.setChecked(True)
        self.assertGreater(len(self.advanced_rows_visible()), 10)
        self.window.show_advanced_params.setChecked(False)
        mog2 = [k for k, s in PARAM_SPECS.items() if s.subsection == 'MOG2' and k in self.window._param_labels]
        self.assertTrue(mog2 and not any(self.window._param_labels[k].parentWidget().isHidden() for k in mog2))
        self.window._show_selection_page()
        self.assertGreater(len(self.advanced_rows_visible()), 10)                # the classic window: all

    def test_the_camera_for_detection_is_chosen_and_saved(self):
        self.open()
        choice = self.window.detector_camera_choice
        self.assertEqual([choice.combo.itemData(i) for i in range(choice.combo.count())], ['front', 'rear'])
        self.assertEqual(choice.combo.currentData(), 'front')
        choice.combo.setCurrentIndex(1)
        choice.combo.activated.emit(1)
        self.assertEqual(ProfileStore().get('det8').detector_camera, 'rear')
        self.assertEqual(self.window._detector_camera().name, 'rear')
        self.assertEqual(sorted(self.window.cameras.extras), ['front'])         # rebuilt: never the detector twice
        self.assertIn('Екран: детектор на камері rear', '\n'.join(e.line() for e in self.window.journal.entries()))

    def test_metrics_reach_the_stage_table_once_per_result(self):
        timings = {'фон': 12.0, 'морфологія': 1.5}
        for _ in range(3):                                    # the same result shown on three frames
            self.window._set_latency_labels({'captured_at': 0.0}, {'stage_timings': timings})
        self.assertEqual(len(self.window.stage_table.total), 1)
        self.window._set_latency_labels({'captured_at': 0.0}, {'stage_timings': {'фон': 13.0, 'морфологія': 1.5}})
        self.assertEqual(len(self.window.stage_table.total), 2)

    def test_another_algorithm_starts_its_own_p95(self):
        window = self.window
        window.selected_algorithm = 'subsense'
        for value in (45.0, 46.0, 47.0):
            window._set_latency_labels({'captured_at': 0.0}, {'stage_timings': {'фон': value, 'subsense_prep': 1.0}})
        window.selected_algorithm = 'gsoc'
        window._set_latency_labels({'captured_at': 0.0}, {'stage_timings': {'фон': 20.0}})
        table = window.stage_table
        self.assertEqual(list(table.total), [20.0])
        self.assertEqual(list(table.samples), ['фон'])                      # no rows of the previous algorithm
        self.assertIn('у межах', table.budget.format())

    def test_a_choice_while_the_video_runs_waits_for_the_next_connect(self):
        self.open()
        window = self.window
        class Running:
            def isRunning(self):
                return True
        window.worker = Running()
        self.addCleanup(setattr, window, 'worker', None)
        window.detector_camera_choice.combo.setCurrentIndex(1)
        window.detector_camera_choice.combo.activated.emit(1)
        self.assertEqual(window._detector_camera().name, 'front')             # the running video stays
        self.assertEqual(ProfileStore().get('det8').detector_camera, '')
        window.worker = None
        window._apply_pending_detector()
        self.assertEqual(window._detector_camera().name, 'rear')
        self.assertEqual(sorted(window.cameras.extras), ['front'])             # the extras follow the detector


if __name__ == '__main__':
    unittest.main()
