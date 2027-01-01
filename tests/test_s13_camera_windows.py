"""S13 A2-A6: every camera inside its own tile on every route, the detector's camera list and its change at once, a
deleted camera stays deleted, «Почати» always works, the camera area keeps its size."""
import os
import random
import unittest
from unittest.mock import Mock, patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QObject, QPoint, Signal  # noqa: E402
from PySide6.QtGui import QContextMenuEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
from app import MainWindow  # noqa: E402
from robot.cameras import LAYOUTS, Camera, CameraSetup, Layout  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402

FRONT = Camera('front', hd_url='rtsp://10.0.0.5/101', sd_url='rtsp://10.0.0.5/102')
REAR = Camera('rear', hd_url='rtsp://10.0.0.6/1', sd_url='rtsp://10.0.0.6/2', role='extra')
SIDE = Camera('side', hd_url='rtsp://10.0.0.7/1', role='extra', transport='udp')


class FakeWorker(QObject):
    """CaptureWorker without a thread or a network: runs until «stop»."""
    statusChanged = Signal(str)
    boxGapEnded = Signal(str)
    errorOccurred = Signal(str)
    alertRaised = Signal(str)
    shadowsDropped = Signal(str)
    objectHeld = Signal(str)
    cameraTurned = Signal(str)
    sampleDone = Signal(str, int, str)
    finished = Signal()
    started = []                                  # (url, transport, display_only) of every start, in order

    def __init__(self, source_type, source, _output, settings, _fps, _writer, algorithm, transport='tcp', _roi=()):
        super().__init__()
        self.source_type, self.source, self.transport = source_type, source, transport
        self.settings, self.algorithm = settings, algorithm
        self.display_only, self.running, self.commands = False, False, []
        self.stream = 'hd'

    def start(self):
        self.running = True
        FakeWorker.started.append((self.source, self.transport, self.display_only))

    def isRunning(self):
        return self.running

    def request(self, command):
        self.commands.append(command)
        if command == 'stop' and self.running:
            self.running = False
            self.finished.emit()

    def wait(self, _ms=0):
        return not self.running

    def switch_stream(self, url, stream):
        self.source, self.stream = url, stream

    def switch_transport(self, transport):
        self.transport = transport

    def set_algorithm(self, algorithm, _settings=None):
        self.algorithm = algorithm

    def update_settings(self, *_args, **_kwargs):
        pass

    def set_roi_zones(self, _zones):
        pass

    def take_metrics(self):
        return {}

    def take_display_frame(self, *_args):
        return None

    def __getattr__(self, name):                  # hud_state(), video_kbps()...: nothing to tell
        if name.startswith('__'):
            raise AttributeError(name)
        return lambda *_a, **_k: None


class WindowCase(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.store = ProfileStore()
        self.addCleanup(lambda: 's13' in self.store.names() and self.store.remove('s13'))
        self.addCleanup(self.save, CameraSetup(), '')
        FakeWorker.started = []
        self.enterContext(patch.object(app, 'CaptureWorker', FakeWorker))
        self.enterContext(patch('ui.extra_camera.ExtraCamera.refresh', lambda _self: None))
        self.boxes = [self.enterContext(patch.object(app.QMessageBox, kind))
                      for kind in ('warning', 'information', 'critical')]
        self.save(CameraSetup((FRONT, REAR, SIDE)))

    def save(self, setup, profile='s13'):
        base = RobotProfile(profile, 'tcp_client', '127.0.0.1', 5760) if profile else RobotProfile('', '', '', 0)
        self.store.add(base.with_camera_setup(setup), overwrite=True)

    def open(self, profile='s13'):
        window = self.window = MainWindow(None, None)
        window.refresh_timer.stop()
        window.show()
        self.addCleanup(self.close)
        self.enter(profile)
        return window

    def close(self):
        self.window.detector_apply.cancel.click()     # else closing asks about what waits in the Детектор tab (S16 B5)
        self.window.close()
        QApplication.processEvents()

    def enter(self, profile=None):
        window = self.window
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
        window.choose_setup_button.click()
        if profile is not None:
            window._ip_profile_chosen(profile)
        self.settle()

    def settle(self):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 0)
        QApplication.processEvents()

    def journal(self):
        return '\n'.join(e.line() for e in self.window.journal.entries())


class OwnTileTests(WindowCase):
    def check(self, names):
        """Every camera is inside its own tile and the right-click on its picture opens its own menu."""
        view = self.window.ip_page.cameras_view
        self.settle()
        self.assertEqual(sorted(view.tiles), sorted(names))
        pictures = {name: extra.canvas for name, extra in self.window.cameras.extras.items()}
        pictures[self.window._detector_camera().name] = self.window.canvas
        opened = []
        with patch.object(view, 'menu_for', lambda name: Mock(exec=lambda _pos: opened.append(name))):
            for name, tile in view.tiles.items():
                picture = pictures[name]
                self.assertTrue(tile.isAncestorOf(picture), '{} is outside its tile'.format(name))
                self.assertFalse(picture.isHidden())
                QApplication.sendEvent(picture, QContextMenuEvent(
                    QContextMenuEvent.Reason.Mouse, QPoint(5, 5), picture.mapToGlobal(QPoint(5, 5))))
                self.assertEqual(opened[-1:], [name], 'no menu on {}'.format(name))

    def back_and_again(self):
        self.window._show_selection_page()
        self.settle()
        self.enter()

    def test_first_entry_and_re_entry(self):
        self.open()
        self.check(['front', 'rear', 'side'])
        for _ in range(2):
            self.back_and_again()
            self.check(['front', 'rear', 'side'])

    def test_every_layout_after_a_re_entry(self):
        self.open()
        combo = self.window.ip_page.layout_combo
        for preset in LAYOUTS:
            with self.subTest(layout=preset):
                combo.setCurrentIndex(combo.findData(preset))
                self.check(['front', 'rear', 'side'])
                self.back_and_again()
                self.check(['front', 'rear', 'side'])

    def test_cameras_added_removed_renamed_and_moved(self):
        window = self.open()
        window._camera_list_saved([FRONT, REAR])
        self.check(['front', 'rear'])
        self.back_and_again()
        window._camera_list_saved([FRONT, REAR, SIDE])
        self.check(['front', 'rear', 'side'])
        import dataclasses
        window._camera_list_saved([dataclasses.replace(FRONT, name='nose'), REAR, SIDE])
        self.check(['nose', 'rear', 'side'])
        window._camera_menu_main('rear')
        self.check(['nose', 'rear', 'side'])
        self.back_and_again()
        self.check(['nose', 'rear', 'side'])
        window._detector_camera_chosen('side')
        self.check(['nose', 'rear', 'side'])
        window._camera_list_saved([REAR])
        self.check(['rear'])

    def test_the_classic_window_gets_its_picture_back(self):
        window = self.open()
        window._show_selection_page()
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('camera'))
        window.choose_setup_button.click()
        self.settle()
        self.assertTrue(window.configuration_page.isAncestorOf(window.canvas))
        window._show_selection_page()
        self.enter('s13')
        self.check(['front', 'rear', 'side'])


class DetectorCameraTests(WindowCase):
    def names(self):
        combo = self.window.detector_camera_choice.combo
        return [combo.itemData(i) for i in range(combo.count())]

    def choose(self, name):
        combo = self.window.detector_camera_choice.combo
        combo.setCurrentIndex(combo.findData(name))
        combo.activated.emit(combo.currentIndex())
        self.window.detector_apply.apply.click()
        self.settle()

    def test_the_list_follows_every_change_of_the_cameras(self):
        self.save(CameraSetup((FRONT,)))
        window = self.open()
        combo = window.detector_camera_choice.combo
        self.assertEqual((self.names(), combo.isEnabled()), (['front'], False))
        window._camera_list_saved([FRONT, REAR])
        self.assertEqual((self.names(), combo.isEnabled()), (['front', 'rear'], True))
        self.choose('rear')
        window._camera_list_saved([FRONT])
        self.assertEqual((self.names(), combo.currentData(), combo.isEnabled()), (['front'], 'front', False))

    def test_a_choice_while_the_video_runs_works_at_once(self):
        window = self.open()
        window._connect_cameras()
        window._start_detection()
        FakeWorker.started = []
        self.choose('rear')
        self.assertEqual(window._detector_camera().name, 'rear')
        self.assertEqual(window.worker.source, REAR.sd_url)
        self.assertTrue(window.worker.isRunning())
        self.assertIn('start_detection', window.worker.commands)              # it was on: it warms up there
        self.assertEqual(sorted(FakeWorker.started), sorted([
            (REAR.sd_url, 'tcp', False), (FRONT.sd_url, 'tcp', True)]))         # side keeps its connection
        self.assertEqual(sorted(window.cameras.extras), ['front', 'side'])
        self.assertEqual(self.store.get('s13').detector_camera, 'rear')

    def test_detection_that_was_off_stays_off(self):
        window = self.open()
        window._connect_cameras()
        self.choose('rear')
        self.assertNotIn('start_detection', window.worker.commands)


class SlowEndTests(WindowCase):
    """A capture on a bad link needs seconds to end: the window never waits, a camera never gets two sessions."""

    class Worker(FakeWorker):
        def request(self, command):
            if command != 'stop':
                super().request(command)
            else:
                self.commands.append(command)

        def end(self):
            super().request('stop')

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(app, 'CaptureWorker', self.Worker))

    def choose(self, name):
        self.window._detector_camera_chosen(name)
        self.settle()

    def test_the_detector_goes_there_when_the_tile_s_session_has_ended(self):
        window = self.open()
        window._connect_cameras()
        rear, front = window.cameras.extras['rear'].worker, window.worker
        FakeWorker.started = []
        rear.wait = Mock(side_effect=AssertionError('the window waited for a capture'))
        self.choose('rear')
        self.assertEqual((rear.commands[-1], FakeWorker.started, window.worker), ('stop', [], front))
        rear.end()
        self.settle()
        self.assertEqual(FakeWorker.started, [(REAR.sd_url, 'tcp', False)])       # front's old session is still open
        front.end()
        self.settle()
        self.assertEqual(FakeWorker.started[1:], [(FRONT.sd_url, 'tcp', True)])
        self.assertEqual(window._detector_camera().name, 'rear')
        self.end_all()

    def test_another_choice_meanwhile_brings_the_first_camera_back(self):
        window = self.open()
        window._connect_cameras()
        rear, side = window.cameras.extras['rear'].worker, window.cameras.extras['side'].worker
        self.choose('rear')
        self.choose('side')
        side.end()
        rear.end()
        self.settle()
        self.assertEqual(window._detector_camera().name, 'side')
        self.assertTrue(window.cameras.extras['rear'].worker.isRunning())
        self.end_all()

    def test_a_choice_right_after_disconnect_does_not_connect_again(self):
        window = self.open()
        window._connect_cameras()
        old = window.worker
        window._disconnect_cameras()
        self.assertTrue(old.isRunning())
        FakeWorker.started = []
        self.choose('rear')
        self.assertEqual(FakeWorker.started, [])
        self.assertEqual(self.store.get('s13').detector_camera, 'rear')
        self.end_all()

    def test_the_window_does_not_close_over_a_running_capture(self):
        window = self.open()
        window._connect_cameras()
        front = window.worker
        window.cameras.extras['rear'].worker.end()
        self.choose('rear')
        window.worker.end()
        self.assertTrue(front.isRunning())
        self.assertFalse(window.close())
        self.end_all()

    def end_all(self):
        for worker in self.window.findChildren(QObject) + list(self.window._retired_workers) + [self.window.worker]:
            if isinstance(worker, self.Worker) and worker.isRunning():
                worker.end()
        for extra in self.window.cameras.extras.values():
            if extra.worker is not None:
                extra.worker.end()
        self.settle()


class AlarmAndListTests(WindowCase):
    def test_an_unconfirmed_alarm_goes_on_when_the_detector_moves(self):
        window = self.open()
        window._connect_cameras()
        window._show_alert('новий об’єкт')
        self.assertTrue(window._alarm_active)
        text = window.alert_banner.text()
        window._detector_camera_chosen('rear')
        self.settle()
        self.assertTrue(window._alarm_active)
        self.assertEqual(window.alert_banner.text(), text)

    def test_a_refused_save_during_the_video_is_shown_and_stays_unsaved(self):
        window = self.open()
        window._connect_cameras()
        self.save(CameraSetup((FRONT,)))                       # the profile changed behind the window
        editor = window.ip_page.camera_editor
        editor.table.item(1, 0).setText('задня')
        editor.save_button.click()
        self.assertIn('Не збережено', editor.error_label.text())
        self.assertTrue(editor.dirty())

    def test_the_wheel_over_the_function_row_never_switches_a_function(self):
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        from ui.main_window import FixedRow
        from ui.robot_panel import FunctionsBar
        bar, sent = FunctionsBar(), []
        bar.changed.connect(lambda name, share: sent.append((name, share)))
        bar.set_rows([dict(name='світло {}'.format(i), kind='levels', output='B{}'.format(i), state='off',
                           verified=True, link_loss='') for i in range(8)])
        row = FixedRow(bar, 34)
        self.addCleanup(row.deleteLater)
        row.resize(300, 34)
        row.show()
        self.settle()
        self.assertEqual([a.isVisible() for a in row.arrows], [False, True])
        combo = bar.controls['світло 0']
        event = QWheelEvent(QPointF(5, 5), QPointF(combo.mapToGlobal(QPoint(5, 5))), QPoint(0, 0), QPoint(0, -120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(combo, event)
        self.settle()
        self.assertEqual((sent, combo.currentIndex()), ([], 0))
        row.arrows[1].click()
        self.assertTrue(row.arrows[0].isVisible())


class DeletedCameraTests(WindowCase):
    def connect(self):
        FakeWorker.started = []
        self.window._connect_cameras()
        self.settle()
        return sorted(url for url, _transport, _only in FakeWorker.started)

    def test_the_remaining_cameras_connect_after_each_deletion(self):
        for gone, left, saved in ((REAR, [FRONT, SIDE], True), (FRONT, [REAR, SIDE], True),
                                  (REAR, [FRONT, SIDE], False), (FRONT, [REAR, SIDE], False)):
            with self.subTest(deleted=gone.name, saved_by_hand=saved):
                self.save(CameraSetup((FRONT, REAR, SIDE), Layout('custom', (('rear', (0, 0, .3, .3)),)), 'front'))
                window = self.open()
                editor = window.ip_page.camera_editor
                editor.table.setCurrentCell([FRONT, REAR, SIDE].index(gone), 0)
                editor.remove_button.click()
                if saved:
                    editor.save_button.click()
                self.assertEqual(self.connect(), sorted(c.url for c in left))
                self.assertEqual([c.name for c in self.store.get('s13').cameras], [c.name for c in left])
                self.assertNotIn(gone.name, dict(self.store.get('s13').layout.rects))
                self.close()

    def test_a_camera_deleted_in_the_stored_profile_does_not_connect(self):
        """The profile changed behind the open window (the console, an import, «Редагувати профіль…»)."""
        self.open()
        self.save(CameraSetup((FRONT,)))
        self.assertEqual(self.connect(), [FRONT.sd_url])
        self.assertEqual(list(self.window.ip_page.cameras_view.tiles), ['front'])

    def test_a_camera_deleted_while_the_robot_is_connected(self):
        window = self.open()
        with patch.object(window.robot_ui.controller, 'client', Mock()):
            self.save(CameraSetup((FRONT,)))
            window._ip_profile_chosen('s13')               # «Редагувати профіль…» ends with this
            self.assertEqual(self.connect(), [FRONT.sd_url])

    def test_an_edit_of_an_outdated_list_shows_the_stored_one(self):
        """A stale session never overwrites newer cameras; the operator sees them and why nothing was saved."""
        window = self.open()
        self.save(CameraSetup((FRONT, REAR)))
        window._camera_list_saved([SIDE])
        self.assertEqual([c.name for c in self.store.get('s13').cameras], ['front', 'rear'])
        self.assertEqual(window.ip_page.camera_editor.table.rowCount(), 2)
        self.assertIn('повторіть зміну', window.ip_page.camera_editor.error_label.text())


class StartAlwaysWorksTests(WindowCase):
    STEPS = 200

    def walk(self, seed):
        rng = random.Random(seed)
        window = self.window
        page = window.ip_page
        lists = ([FRONT], [FRONT, REAR], [REAR, SIDE], [FRONT, REAR, SIDE])

        def tab():
            page.tabs.setCurrentIndex(rng.randrange(page.tabs.count()))

        def step():
            page.robot_steps.setCurrentRow(rng.randrange(page.robot_steps.count()))

        def settings():
            page.settings_tabs.setCurrentIndex(rng.randrange(page.settings_tabs.count()))

        def some_camera():
            return rng.choice([c.name for c in window.cameras.setup.cameras] or ['камера'])

        def cameras():
            if not window.ip_video_connected():
                window._camera_list_saved(rng.choice(lists))

        def layout():
            page.layout_combo.setCurrentIndex(rng.randrange(page.layout_combo.count()))

        def restart():
            window._disconnect_cameras()
            self.settle()
            window._show_selection_page()
            self.settle()
            window.source_type_combo.setCurrentIndex(window.source_type_combo.findData(
                rng.choice(('rtsp', 'rtsp', 'camera'))))
            window.choose_setup_button.click()
            self.settle()
            expected = page if window.selected_source_type == 'rtsp' else window.configuration_page
            self.assertIs(window.page_stack.currentWidget(), expected, '«Почати» did nothing')
            if expected is not page:
                window._show_selection_page()
                self.enter()
        actions = (
            tab, tab, step, settings, cameras, layout, restart,
            lambda: window._ip_profile_chosen(rng.choice(('s13', ''))),
            lambda: window._camera_menu_main(some_camera()),
            lambda: window._detector_camera_chosen(some_camera()),
            lambda: window._camera_menu_stream(some_camera()),
            lambda: window._camera_menu_transport(some_camera(), rng.choice(('tcp', 'udp'))),
            lambda: page.pause_extras_box.setChecked(rng.random() < 0.5),
            lambda: page.save_layout_button.click(),
            lambda: page.reset_layout_button.click(),
            lambda: window._connect_cameras(),
            lambda: window._disconnect_cameras(),
            lambda: window._apply_video_options(),
        )
        for number in range(self.STEPS):
            action = rng.choice(actions)
            try:
                action()
                self.settle()
            except Exception as error:
                raise AssertionError('seed {} step {}: {!r}'.format(seed, number, error)) from error
        restart()

    def test_any_walk_ends_with_a_working_start(self):
        for seed in (1, 2, 3):
            with self.subTest(seed=seed):
                self.save(CameraSetup((FRONT, REAR, SIDE)))
                self.save(CameraSetup((FRONT, REAR)), '')
                self.open()
                self.walk(seed)
                self.close()

    def test_an_error_on_the_way_is_shown_and_start_works_again(self):
        window = self.open()
        window._show_selection_page()
        with patch.object(MainWindow, '_load_cameras', side_effect=RuntimeError('broken 10.0.0.5')), \
                self.assertLogs(app.LOG, 'ERROR') as logged:
            window.choose_setup_button.click()
        self.assertNotIn('10.0.0.5', '\n'.join(logged.output))
        self.assertIs(window.page_stack.currentWidget(), window.selection_page)
        self.assertIn('broken', window.start_error_label.text())
        self.assertFalse(window.start_error_label.isHidden())
        self.assertNotIn('10.0.0.5', window.start_error_label.text())
        self.assertIn('broken', self.journal())
        self.enter()
        self.assertIs(window.page_stack.currentWidget(), window.ip_page)
        self.assertTrue(window.start_error_label.isHidden())


class SteadyAreaTests(WindowCase):
    """S13 A6: only the window's size and the layout change the camera area."""

    def test_nothing_else_moves_the_video(self):
        window = self.open()
        page = window.ip_page
        robot = window.robot_ui
        view = page.cameras_view
        self.settle()

        def places():
            self.settle()
            return (view.mapTo(window, QPoint(0, 0)), view.size(),
                    {name: tile.geometry().getRect() for name, tile in view.tiles.items()})
        before = places()
        rows = [dict(name='функція номер {}'.format(i), kind=kind, output='RC {}'.format(i), verified=True,
                     link_loss='', state='off') for i, kind in enumerate(('toggle', 'levels', 'analog') * 5)]
        steps = {
            'long journal lines': lambda: [window.journal.add('info', 'тест', 'довгий рядок ' * 60)
                                           for _ in range(4)],
            'video': window._connect_cameras,
            'alert': lambda: window._show_alert('Новий рухомий об’єкт ' * 20),
            'status': lambda: window._set_status('стан ' * 100),
            'video off': window._disconnect_cameras,
            'robot': lambda: robot._status(dict(aux_rows=rows, recording=True)),
            'readiness': lambda: robot._readiness({'lines': [('✗', 'link', 'довга причина ' * 20)] * 30}),
            'question': lambda: robot._question({'prompt': 'Питання? ' * 40, 'id': 1}),
            'recording': lambda: page.record_video_button.setText('Зупинити запис (00:00:12)'),
            'redetect': page.redetect_button.show,
            'muted alarm': lambda: window.alarm_muted_label.setVisible(window.alarm_muted_label.isHidden()),
            'robot off': lambda: robot._status(None),
        }
        for name, step in steps.items():
            with self.subTest(after=name):
                step()
                self.assertEqual(places(), before)
        self.assertIn('довгий рядок', page.last_lines.toolTip())
        window.resize(window.width() + 200, window.height())
        self.assertNotEqual(places()[1], before[1])


if __name__ == '__main__':
    unittest.main()
