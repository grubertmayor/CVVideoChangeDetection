"""S14 C3: «Налаштування → Перевірка відео» takes the cameras and the video settings that are already there."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import WatchdogTestCase
from tests.test_s13_interface import InterfaceCase, cameras

import app
import video_pairs
from robot.cameras import Camera, CameraSetup, Layout
from ui import video_check
from ui.tool_runner import ToolRunner

SHOTS = Path(__file__).resolve().parents[1] / 'screenshots' / 's14'
GOOD = {'finished': True, 'packets': {'fps_in': 25.0, 'delay_estimate_ms': 180}, 'logs': {'rtp_missed': 0},
        'link': {'kind': 'udp', 'lost': 0, 'received': 900, 'loss': 0.0, 'kbps': 512.0},
        'frames': {'frames': 250, 'fps_shown': 24.8, 'freezes': 0, 'frozen_s': 0.0}, 'warnings': []}
WEAK = {'finished': True, 'packets': {'fps_in': 25.0}, 'logs': {'rtp_missed': 412},
        'link': {'kind': 'udp', 'lost': 412, 'received': 588, 'loss': 0.412, 'kbps': 300.0},
        'frames': {'frames': 90, 'fps_shown': 9.0, 'freezes': 6, 'frozen_s': 7.5}, 'warnings': ['prefer_tcp']}
SECRET = 'rtsp://admin:Sekret42@10.0.0.6/1'


class SummaryRowTests(WatchdogTestCase):
    def test_plain_words(self):
        row = video_check.row_of('front', GOOD, 0)
        self.assertEqual(row[:5], ('front', 'так', '24,8', '512 кбіт/с', '0 %'))
        self.assertEqual(row[5], 'добре')
        row = video_check.row_of('rear', WEAK, 0)
        self.assertEqual(row[4], '41 %')
        for words in ('завмирання', 'втрати', 'TCP'):
            self.assertIn(words, row[5])

    def test_a_camera_that_did_not_open(self):
        for result, code in (({'error': 'timeout', 'open_failed': True, 'finished': True}, 2),
                             ({'frames': {'frames': 0}, 'finished': True}, 1)):
            with self.subTest(code=code):
                row = video_check.row_of('front', result, code)
                self.assertEqual(row[1], 'ні')
                self.assertIn('не', row[5])

    def test_the_quick_check(self):
        row = video_check.row_of('front', {'opened': True, 'frames': 100, 'measured_fps': 12.0, 'stream_fps': 25.0,
                                           'finished': True}, 0)
        self.assertEqual(row[1:3], ('так', '12,0'))
        self.assertIn('менше кадрів', row[5])

    def test_a_broken_stream_is_not_good(self):
        quick = {'opened': True, 'frames': 50, 'measured_fps': 25.0, 'stream_fps': 25.0, 'watched_s': 2.0, 'finished': True}
        full = {**GOOD, 'reopens': 0}
        cases = ((dict(quick, ended_early=True), 'обірвався'), (dict(full, reopens=2), 'перепідключ'))
        for result, words in cases:
            with self.subTest(words):
                self.assertIn(words, video_check.row_of('front', result, 0)[5])
        self.assertEqual(video_check.row_of('front', dict(quick, corrupted=0, ended_early=False), 0)[5], 'добре')


class PageTests(InterfaceCase):
    def setUp(self):
        super().setUp()
        self.runs = []

        def run(runner, tool, argv, env=None):
            self.runs.append((tool, list(argv), dict(env or {})))
            self.runner = runner
            return True
        patcher = patch.object(ToolRunner, 'run', run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def page_with(self, listed, backend='pyav'):
        self.save(CameraSetup(tuple(listed), Layout()))
        window = self.open()
        window._applied_video = dict(window._applied_video, capture_backend=backend)
        page = window.video_check_page
        page.refresh()
        self.addCleanup(page.shutdown)
        return page

    def end(self, result=None, code=0):
        """The running check ends as the tool would: its JSON, then its exit code."""
        _tool, argv, _env = self.runs[-1]
        if result is not None and '--json' in argv:
            Path(argv[argv.index('--json') + 1]).write_text(json.dumps(result), encoding='utf-8')
        self.runner.finished.emit(code)
        self.settle()

    def test_the_cameras_of_the_profile_with_check_marks_and_no_address(self):
        page = self.page_with(cameras(2))
        self.assertEqual(page.names(), ['cam1', 'cam2'])
        self.assertEqual(page.checked(), ['cam1', 'cam2'])
        page.check_all.setChecked(False)
        self.assertEqual(page.checked(), [])
        page.set_checked(['cam2'])
        self.assertEqual(page.checked(), ['cam2'])
        form = page.forms['video_link_check']
        self.assertTrue(form.address_box.isHidden())
        for dest in ('backend', 'transport', 'name', 'json'):
            self.assertNotIn(dest, form.options.controls)                  # known already: never asked again
        page.other_address.setChecked(True)
        self.assertFalse(form.address_box.isHidden())

    def test_backend_and_transport_come_from_the_video_settings(self):
        listed = (Camera('front', hd_url='rtsp://127.0.0.1:9000/1', transport='udp'),
                  Camera('rear', hd_url=SECRET, role='extra', transport='tcp'),
                  Camera('side', hd_url='srt://127.0.0.1:9002', role='extra', transport='srt'))
        page = self.page_with(listed, 'gstreamer')
        self.assertEqual(page.what.text(), 'Перевірка: GStreamer · front: UDP, rear: TCP, side: SRT')
        page.set_checked(['front'])
        self.assertEqual(page.what.text(), 'Перевірка: GStreamer · UDP')
        page.set_checked(['front', 'rear', 'side'])
        page.forms['video_link_check'].run()
        self.end(GOOD)
        self.end(GOOD)
        self.end(GOOD)
        transports = [argv[argv.index('--transport') + 1] if '--transport' in argv else None for _t, argv, _e in self.runs]
        self.assertEqual(transports, ['udp', 'tcp', None])
        for _tool, argv, env in self.runs:
            self.assertEqual(argv[argv.index('--backend') + 1], 'gstreamer')
            self.assertTrue(argv[0].startswith('env:'))
            self.assertNotIn('Sekret42', ' '.join(argv))
        self.assertEqual(list(self.runs[1][2].values()), [SECRET])

    def test_the_user_s_own_values_of_the_pair_go_with_it(self):
        page = self.page_with((Camera('front', hd_url='rtsp://127.0.0.1:9000/1', transport='udp'),))
        self.window._applied_video = video_pairs.set_own(self.window._applied_video, 'pyav', 'udp',
                                                         'rtsp_udp_max_delay_ms', 250)
        page.forms['video_link_check'].run()
        argv = self.runs[-1][1]
        self.assertIn('rtsp_udp_max_delay_ms=250', argv)
        from tools import video_link_check
        args = video_link_check.build_parser().parse_args(argv)
        settings = video_link_check.apply_overrides(app.DEFAULT_SETTINGS, args.set, args.backend, args.transport)
        self.assertEqual(video_pairs.values(settings, 'pyav', 'udp')['rtsp_udp_max_delay_ms'], 250)

    def test_the_other_applied_values_too_not_those_of_the_last_saved_profile(self):
        page = self.page_with((Camera('front', hd_url='rtsp://127.0.0.1:9000/1', transport='tcp'),), 'gstreamer')
        self.window._applied_video = dict(self.window._applied_video, rtsp_open_timeout_s=17.0, gst_decoder='software')
        page.forms['video_link_check'].run()
        with patch.object(app.QProcess, 'start') as start:
            self.window._camera_menu_check('front')
        for argv in (self.runs[-1][1], start.call_args.args[1]):
            self.assertIn('rtsp_open_timeout_s=17.0', argv)
            self.assertIn('gst_decoder=software', argv)
            self.assertFalse([word for word in argv if word.startswith(('capture_backend=', 'video_pairs=', 'pair:'))])

    def test_one_after_another_and_a_table_at_the_end(self):
        page = self.page_with(cameras(2))
        dialog = page.forms['video_link_check'].run()
        self.assertEqual(len(self.runs), 1)
        self.end(GOOD)
        self.assertEqual(len(self.runs), 2)
        self.assertTrue(dialog.table.isHidden())
        self.end(WEAK)
        self.assertEqual(len(self.runs), 2)
        self.assertFalse(dialog.table.isHidden())
        cells = [[dialog.table.item(r, c).text() for c in range(dialog.table.columnCount())] for r in range(2)]
        self.assertEqual([row[0] for row in cells], ['cam1', 'cam2'])
        self.assertEqual(cells[0][5], 'добре')
        self.assertIn('TCP', cells[1][5])
        SHOTS.mkdir(parents=True, exist_ok=True)
        dialog.grab().save(str(SHOTS / 'c3_table_two_cameras.png'))
        tab = self.window.ip_page.tabs
        tab.setCurrentIndex(3)
        page.resize(1000, 700)
        page.grab().save(str(SHOTS / 'c3_page_two_cameras.png'))

    def test_a_camera_that_fails_does_not_stop_the_others(self):
        page = self.page_with(cameras(2))
        dialog = page.forms['video_link_check'].run()
        self.end({'open_failed': True, 'finished': True}, 2)
        self.end(GOOD)
        self.assertEqual([dialog.table.item(r, 1).text() for r in range(2)], ['ні', 'так'])

    def test_the_stream_hd_or_sd(self):
        page = self.page_with(cameras(1))
        page.stream.setCurrentIndex(page.stream.findData('sd'))
        page.forms['video_link_check'].run()
        self.assertEqual(list(self.runs[-1][2].values()), ['rtsp://127.0.0.1:9000/2'])
        page.stream.setCurrentIndex(page.stream.findData('hd'))
        page.forms['video_link_check'].run()
        self.assertEqual(list(self.runs[-1][2].values()), ['rtsp://127.0.0.1:9000/1'])

    def test_the_quick_check_says_that_it_has_no_pyav(self):
        page = self.page_with(cameras(1), 'pyav')
        form = page.forms['rtsp_check']
        self.assertFalse(form.run_button.isEnabled())
        self.assertIn('PyAV', form.refusal.text())
        form.full_check.click()
        self.assertIs(page.tabs.currentWidget(), page.forms['video_link_check'])
        self.window._applied_video = dict(self.window._applied_video, capture_backend='ffmpeg')
        page.refresh()
        self.assertTrue(form.run_button.isEnabled())
        self.assertTrue(form.refusal.isHidden())

    def test_onvif_and_mtu_use_the_same_cameras(self):
        page = self.page_with(cameras(2))
        for tool in ('onvif_read', 'path_mtu_check'):
            with self.subTest(tool=tool):
                self.runs.clear()
                page.forms[tool].run()
                self.end()
                self.end()
                self.assertEqual([t for t, _a, _e in self.runs], [tool] * 2)
                self.assertEqual([list(e.values())[0] for _t, _a, e in self.runs],
                                 ['rtsp://127.0.0.1:9000/1', 'rtsp://127.0.0.1:9001/1'])
                self.assertNotIn('--backend', self.runs[0][1])

    def test_no_cameras_a_hint_where_to_choose(self):
        page = self.page_with(())
        self.assertFalse(page.no_cameras.isHidden())
        self.assertIn('профіль', page.no_cameras.text())
        self.assertFalse(page.forms['video_link_check'].run_button.isEnabled())
        page.other_address.setChecked(True)
        self.assertTrue(page.forms['video_link_check'].run_button.isEnabled())

    def test_another_address_uses_the_video_settings_too(self):
        page = self.page_with(cameras(1), 'ffmpeg')
        page.other_address.setChecked(True)
        form = page.forms['video_link_check']
        form.positional['url'].setText(SECRET)
        form.run()
        _tool, argv, env = self.runs[-1]
        self.assertEqual(argv[argv.index('--backend') + 1], 'ffmpeg')
        self.assertEqual(list(env.values()), [SECRET])

    def test_a_camera_that_is_shown_now_brings_a_warning_and_goes_on(self):
        page = self.page_with(cameras(1))
        with patch.object(app.MainWindow, 'ip_video_connected', return_value=True):
            page.refresh()
            self.assertIn('друга сесія', page.busy.text())
            self.assertFalse(page.busy.isHidden())
            page.forms['video_link_check'].run()
        self.assertEqual(len(self.runs), 1)

    def test_the_right_click_check_uses_the_chosen_backend(self):
        self.page_with(cameras(1), 'gstreamer')
        with patch.object(app.QProcess, 'start') as start:
            self.window._camera_menu_check('cam1')
        args = start.call_args.args[1]
        self.assertEqual(args[args.index('--backend') + 1], 'gstreamer')


if __name__ == '__main__':
    unittest.main()
