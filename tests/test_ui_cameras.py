"""S10 U3: the cameras of the IP window: profile / «без робота» list, HD-SD per camera, extra cameras, layouts,
pause, SRT gateway, the old «слабкий зв'язок» migrated."""
import os
import sys
import unittest
from unittest.mock import Mock, patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

import app  # noqa: E402
from app import MainWindow  # noqa: E402
from robot.camera_secrets import CameraSecrets  # noqa: E402
from robot.cameras import Camera, CameraSetup, Layout  # noqa: E402
from robot.robot_profiles import ProfileStore, RobotProfile  # noqa: E402
from ui.camera_layout import CameraArea, preset_rects  # noqa: E402
from ui.extra_camera import ExtraCamera  # noqa: E402

FRONT = Camera('front', hd_url='rtsp://admin@10.0.0.5/101', sd_url='rtsp://admin@10.0.0.5/102')
REAR = Camera('rear', hd_url='rtsp://10.0.0.6/1', sd_url='rtsp://10.0.0.6/2', role='extra')
SIDE = Camera('side', hd_url='rtsp://10.0.0.7/1', role='extra', transport='udp')


class CameraWindowTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.store = ProfileStore()
        self.store.add(RobotProfile('cams1', 'tcp_client', '127.0.0.1', 5760).with_camera_setup(
            CameraSetup((FRONT, REAR, SIDE))), overwrite=True)
        self.addCleanup(lambda: self.store.remove('cams1'))
        if sys.platform == 'win32':
            CameraSecrets().put('rtsp://admin@10.0.0.5/102', 's3cret')
            self.addCleanup(lambda: CameraSecrets().put('rtsp://admin@10.0.0.5/102', ''))
        self.started = []
        self.extra_started = []
        starter = patch.object(MainWindow, '_start_worker', lambda w, *a, **k: self.started.append((a, k)))
        ensure = patch.object(MainWindow, '_ensure_stopped', return_value=True)
        extra = patch.object(ExtraCamera, 'start', lambda e: self.extra_started.append((e.name, e.url)))
        warning = patch.object(app.QMessageBox, 'warning')     # a modal box would hang the test, never fail it
        for item in (starter, ensure, extra, warning):
            item.start()
            self.addCleanup(item.stop)
        self.window = MainWindow(None, None)
        self.window.show()
        self.addCleanup(self.close)

    def close(self):
        self.window.close()
        QApplication.processEvents()

    def save_solo(self, setup):
        self.store.add(RobotProfile('', '', '', 0).with_camera_setup(setup), overwrite=True)

    def open_profile(self, profile='cams1'):
        window = self.window
        window._fill_start_choices()          # first: it restores the last choice of the start window
        window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
        window._confirm_selection()
        window._ip_profile_chosen(profile)
        QApplication.processEvents()
        self.assertIs(window.page_stack.currentWidget(), window.ip_page)
        self.assertEqual(window.cameras.profile, profile)

    def test_the_profile_cameras_become_tiles_and_the_list(self):
        self.open_profile()
        view = self.window.ip_page.cameras_view
        self.assertEqual(list(view.tiles), ['front', 'rear', 'side'])
        editor = self.window.ip_page.camera_editor
        self.assertEqual(editor.table.rowCount(), 3)
        self.assertEqual(editor.table.item(0, 2).text(), 'rtsp://***@10.0.*.*/102')     # masked (U3 review)
        editor.show_button.setChecked(True)
        self.assertEqual(editor.table.item(0, 2).text(), 'rtsp://admin@10.0.0.5/102')   # no password shown
        self.assertIn('SD', view.tiles['front'].title.text())

    def test_live_profile_changes_are_blocked_before_stream_toggle(self):
        self.open_profile()
        w = self.window
        page = w.robot_pages.profile_page
        w._connect_cameras()  # only extras running with our stubbed detector worker
        for action in ('url', 'rename', 'remove', 'import'):
            with self.subTest(action=action), patch.object(page.pages, 'say') as say, patch.object(
                    page, 'run') as run, patch(
                    'ui.robot_pages.QFileDialog.getOpenFileName', return_value=('profiles.json', '')):
                if action == 'remove':
                    next(b for b in page.findChildren(QPushButton) if b.text() == 'Видалити…').click()
                elif action == 'import':
                    page.import_()
                else:
                    def fill(form):
                        if action == 'url':
                            form.camera_editor.table.item(0, 1).setText('rtsp://changed/live')
                        else:
                            form.name.setText('changed')
                        form.save.click()
                        return form.result()
                    with patch('ui.robot_pages.ConnectionDialog.exec', fill):
                        page.edit()
                    if 'changed' in self.store.names():
                        self.store.rename('changed', 'cams1')
                        self.fail('Renamed an active video profile')
                    w._camera_menu_stream('front')
                    self.assertEqual(self.store.get('cams1').cameras[0], w.cameras.setup.get('front'))
                say.assert_called_once_with('Спершу натисніть „Відключити відео“')
                run.assert_not_called()

    def test_main_worker_alone_blocks_profile_edit(self):
        self.open_profile()
        page = self.window.robot_pages.profile_page
        with patch.object(self.window, 'worker', Mock()), patch.object(page, '_form') as form:
            page.edit()
            form.assert_not_called()
            self.assertEqual(page.live.text(), 'Спершу натисніть „Відключити відео“')

    def test_stale_camera_session_cannot_overwrite_replaced_profile(self):
        self.open_profile()
        profile = self.store.get('cams1')
        self.store.add(profile.with_camera_setup(CameraSetup((SIDE,))), overwrite=True)
        self.window.cameras.toggle('front')
        self.assertEqual(self.store.get('cams1').cameras, (SIDE,))

    def test_ip_empty_tiles(self):
        self.open_profile()
        for canvas in [self.window.canvas, *(e.canvas for e in self.window.cameras.extras.values())]:
            self.assertEqual(canvas._empty_label.text(), 'Відео не підключено')

    def test_every_camera_fits_its_tile(self):
        self.open_profile()
        view = self.window.ip_page.cameras_view
        view.resize(900, 500)
        QApplication.processEvents()
        for name, tile in view.tiles.items():
            with self.subTest(camera=name):
                canvas = tile.canvas
                self.assertLessEqual(canvas.width(), tile.width())
                self.assertLessEqual(canvas.height(), tile.height())

    def test_connect_opens_the_detector_camera_sd_and_the_extras(self):
        self.open_profile()
        self.window.ip_page.connect_video_button.click()
        args, kwargs = self.started[0]
        expected = 'rtsp://admin:s3cret@10.0.0.5/102' if sys.platform == 'win32' else 'rtsp://admin@10.0.0.5/102'
        self.assertEqual(args[:2], ('rtsp', expected))           # the password comes from DPAPI
        self.assertTrue(kwargs['weak_link'])                     # SD: processed at no more than 640 px
        self.assertEqual(self.extra_started, [('rear', 'rtsp://10.0.0.6/2'), ('side', 'rtsp://10.0.0.7/1')])

    def test_pause_of_extra_cameras_opens_none_and_is_saved(self):
        self.open_profile()
        self.window.ip_page.pause_extras_box.setChecked(True)
        self.window.ip_page.connect_video_button.click()
        self.assertEqual(self.extra_started, [])
        self.assertEqual(len(self.started), 1)
        self.assertTrue(ProfileStore().get('cams1').camera_setup.extra_paused)
        self.assertEqual(list(self.window.ip_page.cameras_view.tiles), ['front'])

    def test_hd_sd_from_the_menu_switches_the_running_worker_and_is_saved(self):
        self.open_profile()
        worker = Mock()
        worker.isRunning.return_value = True
        self.window.worker = worker
        self.window._camera_menu_stream('front')
        self.window.worker = None
        url, stream = worker.switch_stream.call_args.args
        self.assertEqual((url, stream), ('rtsp://admin@10.0.0.5/101', 'hd'))
        self.assertEqual(ProfileStore().get('cams1').camera_setup.get('front').shown, 'hd')
        self.assertIn('Екран: камера front → HD', '\n'.join(e.line() for e in self.window.journal.entries()))

    def test_the_menu_offers_the_other_transport_next_to_hd_sd(self):
        self.open_profile()
        menu = self.window.ip_page.cameras_view.menu_for('rear')
        texts = [action.text() for action in menu.actions()]
        self.assertEqual(texts, ['Зробити основною', 'Показати HD', 'Перейти на UDP (лише ця камера)',
                                 'Перевірити потік…', 'Перепідключити'])
        menu.actions()[0].trigger()
        self.assertEqual(ProfileStore().get('cams1').camera_setup.main().name, 'rear')

    def test_apply_video_options_only_reopens_affected_cameras_and_survives_reload(self):
        self.open_profile()
        w = self.window
        before = self.store.get('cams1')
        # Pin the backend and starting values even after a legacy FFmpeg session.
        w.capture_backend.setCurrentIndex(w.capture_backend.findData('pyav'))
        w.rtsp_open_timeout.setValue(10)
        w.rtsp_udp_buffer.setValue(4096)
        w.video_apply.click()
        rear, side = w.cameras.extras['rear'], w.cameras.extras['side']
        self.assertFalse(w.ip_page.settings_tab.isAncestorOf(w.rtsp_url))
        self.assertFalse(w.ip_page.settings_tab.isAncestorOf(w.rtsp_transport))
        self.assertFalse(w.ip_page.settings_tab.isAncestorOf(w.rtsp_sub_url))
        with patch.object(w, 'worker', Mock()) as front, patch.object(rear, 'worker', Mock()) as back, \
                patch.object(side, 'worker', Mock()) as other:
            workers = (front, back, other)
            for worker in workers:
                worker.isRunning.return_value = True
            w.video_transport.setCurrentIndex(w.video_transport.findData('udp'))
            front.switch_transport.assert_not_called()                 # only «Застосувати»
            w.video_apply.click()
            for worker in workers:                                     # S13 U6: every camera, one reopen each
                worker.switch_transport.assert_called_once_with('udp')
                worker.switch_stream.assert_not_called()
            w.rtsp_udp_buffer.setValue(8192)
            front.update_settings.reset_mock()
            w.video_apply.click()
            self.assertEqual([worker.switch_stream.call_count for worker in workers], [1, 1, 1])
            self.assertEqual(other.update_settings.call_args.args[0]['rtsp_udp_buffer_kb'], 8192)
            w.video_apply.click()
            self.assertEqual([worker.switch_stream.call_count for worker in workers], [1, 1, 1])
            w.rtsp_open_timeout.setValue(12.5)
            w.video_apply.click()
            self.assertEqual([worker.switch_stream.call_count for worker in workers], [2, 2, 2])
            self.assertEqual([worker.switch_transport.call_count for worker in workers], [1, 1, 1])
            for part in ('front', 'rear', 'side', 'HD', 'SD', '12.5'):
                self.assertIn(part, w.video_result.text())
        saved = self.store.get('cams1')
        self.assertEqual([c.transport for c in saved.camera_setup.cameras], ['udp', 'udp', 'udp'])
        self.assertEqual([(c.name, c.hd_url, c.sd_url, c.role) for c in saved.camera_setup.cameras],
                         [(c.name, c.hd_url, c.sd_url, c.role) for c in before.camera_setup.cameras])
        self.assertEqual(dict(saved.stream_options)['rtsp_open_timeout_s'], 12.5)
        from tools.rtsp_check import saved_settings
        self.assertEqual(saved_settings()['rtsp_open_timeout_s'], 12.5)
        w._ip_profile_chosen('')
        self.assertNotIn('rtsp_open_timeout_s', dict(self.store.get('').stream_options))
        w._ip_profile_chosen('cams1')
        self.assertEqual(w.rtsp_open_timeout.value(), 12.5)
        self.assertEqual(w.rtsp_udp_buffer.value(), 8192)

    def test_transport_is_saved_and_only_the_chosen_camera_reopens(self):
        self.open_profile()
        view = self.window.ip_page.cameras_view
        rear, side = (self.window.cameras.extras[name] for name in ('rear', 'side'))
        with patch.object(self.window, 'worker', Mock()) as front, patch.object(rear, 'worker', Mock()) as back, \
                patch.object(side, 'worker', Mock()) as other:
            self.assertEqual(view.menu_for('rear').actions()[2].text(), 'Перейти на UDP (лише ця камера)')
            view.menu_for('rear').actions()[2].trigger()
            back.switch_transport.assert_called_once_with('udp')
            front.switch_transport.assert_not_called()
            other.switch_transport.assert_not_called()
            self.assertEqual(rear.transport, 'udp')
            self.assertEqual(view.menu_for('rear').actions()[2].text(), 'Перейти на TCP (лише ця камера)')
            self.assertEqual(self.window.ip_page.camera_editor.cameras()[1].transport, 'udp')
            view.menu_for('front').actions()[2].trigger()
            front.switch_transport.assert_called_once_with('udp')
            back.switch_transport.assert_called_once_with('udp')
            other.switch_transport.assert_not_called()
            self.assertEqual(self.extra_started, [])
            cameras = self.store.get('cams1').camera_setup
            self.assertEqual([c.transport for c in cameras.cameras], ['udp', 'udp', 'udp'])
            self.assertEqual(cameras.get('rear').url_role, 'sd')
            view.menu_for('rear').actions()[2].trigger()
            self.assertEqual(self.store.get('cams1').camera_setup.get('rear'), REAR)

    def test_session_menu_tracks_changes_in_the_video_form(self):
        self.open_profile('')
        view = self.window.ip_page.cameras_view
        combo = self.window.rtsp_transport
        combo.setCurrentIndex(combo.findData('udp'))
        try:
            self.assertEqual(view.menu_for('камера').actions()[2].text(), 'Перейти на TCP (лише ця камера)')
            self.window.rtsp_url.setText('srt://camera.example/live')
            self.assertEqual(len(view.menu_for('камера').actions()), 4)
        finally:
            combo.setCurrentIndex(combo.findData('tcp'))
            self.window.rtsp_url.clear()

    def test_check_uses_the_shown_camera_stream_and_transport(self):
        self.open_profile()
        with patch.object(app.QProcess, 'start') as start:
            self.window._camera_menu_check('rear')
        args = start.call_args.args[1]
        self.assertEqual(args[-2:], ['--transport', 'tcp'])
        self.assertTrue(args[2].startswith('env:'))
        process = self.window.findChildren(app.QProcess)[-1]
        self.assertEqual(process.processEnvironment().value(args[2][4:]), REAR.sd_url)

    def test_a_custom_layout_is_saved_in_the_profile_and_reset(self):
        self.open_profile()
        page = self.window.ip_page
        page.layout_combo.setCurrentIndex(page.layout_combo.findData('custom'))
        page.cameras_view.resize(1000, 600)
        tile = page.cameras_view.tiles['rear']
        tile.setGeometry(10, 20, 300, 200)
        page.cameras_view._tile_edited('rear')
        page.save_layout_button.click()
        layout = ProfileStore().get('cams1').camera_setup.layout
        self.assertEqual(layout.preset, 'custom')
        self.assertEqual(tuple(round(v, 4) for v in layout.rect_of('rear')), (0.01, 0.0333, 0.3, 0.3333))
        page.reset_layout_button.click()
        self.assertEqual(ProfileStore().get('cams1').camera_setup.layout, Layout())

    def test_the_camera_list_keeps_passwords_out_of_the_profile(self):
        self.open_profile()
        editor = self.window.ip_page.camera_editor
        editor.show_button.setChecked(True)
        editor.table.item(1, 1).setText('rtsp://viewer:pa55@10.0.0.6/1')
        self.assertNotIn('pa55', editor.table.item(1, 1).text())
        editor.save_button.click()
        with open(ProfileStore().path, encoding='utf-8') as f:
            self.assertNotIn('pa55', f.read())
        self.assertEqual(CameraSecrets().full_url('rtsp://viewer@10.0.0.6/1'), 'rtsp://viewer:pa55@10.0.0.6/1')

    def test_srt_camera_runs_through_the_gateway(self):
        srt = Camera('cam', hd_url='srt://10.0.0.9:8890?streamid=read:cam', transport='srt', shown='hd')
        self.save_solo(CameraSetup((srt,)))
        self.addCleanup(self.save_solo, CameraSetup())
        process = Mock()
        process.poll.return_value = None
        with patch('robot.srt_relay.subprocess.Popen', return_value=process) as popen, \
                patch('robot.srt_relay.START_WAIT_S', 0.0):
            self.open_profile('')
            self.window.ip_page.connect_video_button.click()
        command = popen.call_args.args[0]
        self.assertFalse(any('TCP' in a.text() or 'UDP' in a.text()
                             for a in self.window.ip_page.cameras_view.menu_for('cam').actions()))
        self.assertEqual(command[1:4], ['-m', 'tools.relay.srt_gateway', 'env:FRAMEGUARD_SRT_SOURCE'])
        self.assertEqual(popen.call_args.kwargs['env']['FRAMEGUARD_SRT_SOURCE'], 'srt://10.0.0.9:8890?streamid=read:cam')
        args, _kwargs = self.started[0]
        self.assertEqual(args[1], 'rtsp://127.0.0.1:8564/cam0')
        self.assertEqual(args[4], 'tcp')
        process.poll.return_value = 1
        process.returncode = 1
        process.stdout = None
        self.window._update_top_bar()
        self.assertIn('SRT-шлюз камери cam0 зупинився', '\n'.join(e.line() for e in self.window.journal.entries()))

    def test_an_old_weak_link_setting_moves_into_the_cameras(self):
        self.save_solo(CameraSetup((FRONT, REAR)))
        self.addCleanup(self.save_solo, CameraSetup())
        self.window._setting_changed('weak_link_mode', True)
        self.open_profile('')
        setup = self.store.get('').camera_setup
        self.assertEqual([c.shown for c in setup.cameras], ['sd', 'sd'])
        self.assertTrue(setup.extra_paused)
        self.assertFalse(self.window.settings_values['weak_link_mode'])
        self.assertIsNone(self.window.findChild(app.QCheckBox, 'sourceWeakLink'))

    def test_kbps_on_the_video_can_be_hidden(self):
        worker = Mock()
        worker.hud_state.return_value = ('ok', '')
        worker.take_metrics.return_value = {'stream_lag_ms': 100.0}
        worker.video_kbps.return_value = 250.0
        worker.stream = 'hd'
        self.window.worker_source_type = 'rtsp'
        self.assertIn('250 кбіт/с', self.window._hud_text(worker, 1.0, 1.0, 2.0))
        self.window.hud_kbps.setChecked(False)
        self.assertNotIn('кбіт/с', self.window._hud_text(worker, 1.0, 1.0, 2.0))

    # -- review fixes ------------------------------------------------------------------------------------
    def test_make_main_keeps_the_detector_on_its_camera(self):
        self.open_profile()
        self.window._camera_menu_main('rear')
        setup = self.window.cameras.setup
        self.assertEqual((setup.main().name, setup.detector().name), ('rear', 'front'))
        view = self.window.ip_page.cameras_view
        self.assertEqual(sorted(view.tiles), ['front', 'rear', 'side'])
        self.assertIs(view.tiles['front'].canvas, self.window.canvas)
        self.assertEqual(view.main, 'rear')

    def test_unpausing_while_connected_reconnects_the_extra_cameras(self):
        self.open_profile()
        page = self.window.ip_page
        page.pause_extras_box.setChecked(True)
        page.connect_video_button.click()
        self.assertEqual(self.extra_started, [])
        page.pause_extras_box.setChecked(False)
        self.assertEqual([name for name, _url in self.extra_started], ['rear', 'side'])

    def test_leaving_the_ip_window_stops_the_extra_cameras(self):
        stopped = []
        with patch.object(ExtraCamera, 'stop', lambda e, timeout=5.0: stopped.append(e.name)):
            self.open_profile()
            self.window.ip_page.connect_video_button.click()
            self.window._show_selection_page()
        self.assertIn('rear', stopped)
        self.assertFalse(self.window.cameras.connected)

    def test_a_profile_chosen_while_running_loads_after_disconnect(self):
        self.save_solo(CameraSetup((Camera('solo', hd_url='rtsp://10.0.0.9/1', shown='hd'),)))
        self.addCleanup(self.save_solo, CameraSetup())
        self.open_profile()
        worker = Mock()
        worker.isRunning.return_value = True
        self.window.worker = worker
        self.window._ip_profile_chosen('')
        self.assertEqual(self.window.cameras.profile, 'cams1')
        self.assertFalse(self.window.ip_page.camera_editor.isEnabled())
        self.window.ip_page.disconnect_video_button.click()
        self.window.worker = None
        self.assertEqual(self.window.cameras.profile, '')
        self.assertTrue(self.window.ip_page.camera_editor.isEnabled())
        self.assertEqual(list(self.window.ip_page.cameras_view.tiles), ['solo'])

    def test_cli_camera_does_not_use_or_overwrite_the_saved_solo_list(self):
        self.save_solo(CameraSetup((FRONT, SIDE)))
        self.addCleanup(self.save_solo, CameraSetup())
        window = MainWindow(app.parse_arguments(['--rtsp', 'rtsp://camera.example/live']), None)
        self.addCleanup(window.close)
        QApplication.processEvents()
        self.assertEqual(window._detector_camera().url, 'rtsp://camera.example/live')
        self.assertFalse(window.cameras.extras)
        window._camera_pause_extras(True)
        self.assertEqual(self.store.get('').camera_setup, CameraSetup((FRONT, SIDE)))

    def test_a_camera_without_url_does_not_start(self):
        self.save_solo(CameraSetup((Camera('blank'),)))
        self.addCleanup(self.save_solo, CameraSetup())
        self.open_profile('')
        with patch.object(app.QMessageBox, 'warning') as warn:
            self.window.ip_page.connect_video_button.click()
        self.assertEqual(self.started, [])
        self.assertIn('Робот → Профіль', warn.call_args.args[2])

    def test_an_old_weak_link_without_a_list_opens_the_typed_camera_in_sd(self):
        self.window._setting_changed('weak_link_mode', True)          # saved by an S7 session
        self.addCleanup(self.window._setting_changed, 'weak_link_mode', False)
        with patch.object(MainWindow, '_start_rtsp') as start:
            window = MainWindow(None, None)
            self.addCleanup(window.close)
            window._fill_start_choices()
            window.source_type_combo.setCurrentIndex(window.source_type_combo.findData('rtsp'))
            window._confirm_selection()
            window.ip_page.connect_video_button.click()
        self.assertEqual(start.call_args.kwargs, {'stream': 'sd'})

    def test_the_srt_latency_is_read_when_a_gateway_starts(self):
        self.window._setting_changed('srt_latency_ms', 1500)
        self.window.cameras.setup = CameraSetup((Camera('cam', hd_url='srt://10.0.0.9:8890', transport='srt',
                                                        shown='hd'),))
        self.window.cameras.source(self.window.cameras.setup.cameras[0], start_relay=False)
        self.assertEqual(self.window.cameras.relays['cam'].latency_ms, 1500)


class LayoutTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_presets(self):
        rects = preset_rects('main_side', ['a', 'b', 'c'], 'a', 1000, 600, gap=0)
        self.assertEqual(rects['a'], (0, 75, 800, 450))                    # S13 U2: the shape of the video, 16:9
        self.assertEqual(rects['b'][0], 800)
        grid = preset_rects('grid', ['a', 'b', 'c', 'd'], 'a', 1000, 600, gap=0)
        self.assertEqual({(w, h) for _x, _y, w, h in grid.values()}, {(500, 281)})
        self.assertEqual({(x // 500, y // 300) for x, y, _w, _h in grid.values()}, {(0, 0), (0, 1), (1, 0), (1, 1)})
        self.assertEqual(list(preset_rects('windows', ['a', 'b'], 'a', 1000, 600)), ['a'])

    def test_separate_windows_put_the_extra_cameras_in_their_own_windows(self):
        area = CameraArea()
        area.resize(800, 500)
        canvases = [app.VideoCanvas(), app.VideoCanvas()]
        area.set_cameras([('a', canvases[0]), ('b', canvases[1])], 'a')
        area.set_layout(Layout('windows'))
        self.assertIn('b', area.windows)
        self.assertIs(area.tiles['a'].parentWidget(), area)
        area.set_layout(Layout('main_side'))
        self.assertEqual(area.windows, {})
        area.close_windows()

    def test_a_custom_layout_of_an_area_with_no_size_places_nothing(self):
        area = CameraArea()
        area.set_cameras([('a', app.VideoCanvas()), ('b', app.VideoCanvas())], 'a')
        area.set_layout(Layout('custom', (('a', (0.0, 0.0, 0.5, 0.5)),)))
        area.resize(0, 0)
        area.relayout()                                       # no KeyError for 'b'

    def test_double_click_on_an_extra_camera_does_not_edit_roi(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        canvas = app.VideoCanvas()
        canvas.roi_allowed = False
        canvas.resize(200, 120)
        canvas.show()
        QTest.mouseDClick(canvas, Qt.MouseButton.LeftButton)
        self.assertFalse(canvas.draw_mode)
        canvas.close()


if __name__ == '__main__':
    unittest.main()
