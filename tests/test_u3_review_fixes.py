"""S10 U3 review fixes: camera URLs masked on screen (eye button: this screen only), no camera password or SRT
passphrase on a child process command line, an extra camera's repeated error journaled once per state change."""
import os
import sys
import unittest
from unittest.mock import Mock, patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from robot import privacy  # noqa: E402
from robot.cameras import Camera  # noqa: E402
from robot.secret_arg import ENV_PREFIX, from_env  # noqa: E402
from robot.srt_relay import SrtRelay  # noqa: E402
from ui.camera_list import CameraListEditor  # noqa: E402

SRT = 'srt://10.0.0.9:8890?streamid=read:cam&passphrase=0123456789ab'


class MaskTests(unittest.TestCase):
    def test_a_camera_host_name_in_a_url_is_masked(self):
        self.assertEqual(privacy.mask('rtsp://cam.local:8554/a'), 'rtsp://cam.*:****/a')
        self.assertNotIn('mycam', privacy.mask('rtsp://mycam/1'))

    def test_an_srt_passphrase_is_masked(self):
        text = privacy.mask(SRT)
        self.assertNotIn('0123456789ab', text)
        self.assertNotIn('10.0.0.9', text)

    def test_ip_urls_keep_their_mask(self):
        self.assertEqual(privacy.mask('rtsp://admin@10.0.0.5:554/101'), 'rtsp://***@10.0.*.*:****/101')


class CameraListMaskTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def make(self):
        editor = CameraListEditor()
        editor.set_cameras((Camera('front', 'rtsp://admin@10.0.0.5/101', sd_url='rtsp://admin@10.0.0.5/102'),))
        return editor

    def test_urls_are_masked_and_read_only_until_the_eye_is_pressed(self):
        editor = self.make()
        item = editor.table.item(0, 1)
        self.assertEqual(item.text(), 'rtsp://***@10.0.*.*/101')
        self.assertFalse(item.flags() & Qt.ItemFlag.ItemIsEditable)
        editor.show_button.setChecked(True)
        self.assertEqual(editor.table.item(0, 1).text(), 'rtsp://admin@10.0.0.5/101')
        self.assertTrue(editor.table.item(0, 1).flags() & Qt.ItemFlag.ItemIsEditable)
        editor.show_button.setChecked(False)
        self.assertEqual(editor.table.item(0, 2).text(), 'rtsp://***@10.0.*.*/102')

    def test_the_real_urls_are_saved_whatever_is_shown(self):
        editor = self.make()
        self.assertEqual(editor.cameras()[0].hd_url, 'rtsp://admin@10.0.0.5/101')
        editor.show_button.setChecked(True)
        editor.table.item(0, 1).setText('rtsp://admin@10.0.0.8/101')
        editor.show_button.setChecked(False)
        self.assertEqual(editor.cameras()[0].hd_url, 'rtsp://admin@10.0.0.8/101')

    def test_a_new_row_opens_the_addresses_to_type_into(self):
        editor = self.make()
        editor.add_button.click()
        self.assertTrue(editor.show_button.isChecked())

    def test_the_eye_is_off_after_a_new_list(self):
        editor = self.make()
        editor.show_button.setChecked(True)
        editor.set_cameras((Camera('rear', 'rtsp://10.0.0.6/1'),))
        self.assertFalse(editor.show_button.isChecked())
        self.assertEqual(editor.table.item(0, 1).text(), 'rtsp://10.0.*.*/1')


class SecretArgTests(unittest.TestCase):
    def test_env_prefix_reads_the_environment(self):
        with patch.dict(os.environ, {'FG_TEST_URL': SRT}):
            self.assertEqual(from_env(ENV_PREFIX + 'FG_TEST_URL'), SRT)
        self.assertEqual(from_env('rtsp://x/1'), 'rtsp://x/1')

    def test_a_missing_variable_is_a_clear_error(self):
        with self.assertRaises(ValueError):
            from_env(ENV_PREFIX + 'FG_NO_SUCH_VARIABLE_HERE')

    def test_the_gateway_takes_its_source_from_the_environment(self):
        from tools.relay import srt_gateway
        with patch.dict(os.environ, {'FG_TEST_URL': SRT}):
            args = srt_gateway.parse_args([ENV_PREFIX + 'FG_TEST_URL'])
        self.assertEqual(args.source, SRT)

    def test_video_link_check_takes_its_url_from_the_environment(self):
        from tools import video_link_check
        seen = []
        with patch.dict(os.environ, {'FG_TEST_URL': 'rtsp://u:p@10.0.0.5/1'}), \
                patch.object(video_link_check, 'resolve_camera',
                             side_effect=lambda url, **k: seen.append(url) or (_ for _ in ()).throw(ValueError('x'))), \
                patch('tools.robot_deps.require_av'):
            video_link_check.main([ENV_PREFIX + 'FG_TEST_URL', '--seconds', '1'])
        self.assertEqual(seen, ['rtsp://u:p@10.0.0.5/1'])


class RelayArgvTests(unittest.TestCase):
    def test_the_passphrase_goes_by_the_environment_never_the_command_line(self):
        process = Mock()
        process.poll.return_value = None
        popen = Mock(return_value=process)
        SrtRelay(SRT, 8564, 'cam0', popen=popen).start(wait_s=0)
        command, kwargs = popen.call_args.args[0], popen.call_args.kwargs
        self.assertNotIn('0123456789ab', ' '.join(command))
        self.assertNotIn('10.0.0.9', ' '.join(command))
        variable = command[3][len(ENV_PREFIX):]
        self.assertEqual(kwargs['env'][variable], SRT)


class StreamCheckArgvTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_the_stream_check_never_puts_a_password_on_the_command_line(self):
        import app
        from app import MainWindow
        with patch.object(MainWindow, '_ensure_stopped', return_value=True):
            window = MainWindow(None, None)
        self.addCleanup(window.close)
        camera = Camera('cam', 'rtsp://admin@10.0.0.5/101')
        window._form_camera = lambda: camera
        window.cameras.secrets = Mock(full_url=lambda url: 'rtsp://admin:s3cret@10.0.0.5/101')
        started = []
        with patch.object(app.QProcess, 'start', lambda process, program, args: started.append((process, args))):
            window._camera_menu_check('cam')
        process, args = started[0]
        self.assertNotIn('s3cret', ' '.join(args))
        variable = args[2][len(ENV_PREFIX):]
        self.assertEqual(process.processEnvironment().value(variable), 'rtsp://admin:s3cret@10.0.0.5/101')


class FakeWorker:
    def __init__(self):
        self.handlers = []
        self.errorOccurred = Mock(connect=self.handlers.append)


class ExtraErrorDigestTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def make(self):
        from ui.extra_camera import ExtraCamera
        lines = []
        canvas = Mock()
        extra = ExtraCamera(Camera('rear', 'rtsp://10.0.0.6/1'), 'rtsp://10.0.0.6/1', 'tcp', None,
                            lambda: canvas, None, on_error=lines.append)
        return extra, lines

    def test_a_repeated_error_is_journaled_once_with_a_counter_on_the_change(self):
        extra, lines = self.make()
        for attempt in range(1, 6):
            extra._error('RTSP не відкрито (спроба {})'.format(attempt))
        self.assertEqual(len(lines), 1)
        extra._error('кадри не декодуються')
        self.assertEqual(len(lines), 3)
        self.assertIn('5', lines[1])
        self.assertIn('кадри не декодуються', lines[2])

    def test_the_recovery_closes_the_episode_with_its_count(self):
        extra, lines = self.make()
        for _ in range(3):
            extra._error('RTSP не відкрито')
        extra._recovered()
        self.assertEqual(len(lines), 2)
        self.assertIn('3', lines[1])
        extra._recovered()
        self.assertEqual(len(lines), 2)
        extra._error('RTSP не відкрито')
        self.assertEqual(len(lines), 3)


if __name__ == '__main__':
    unittest.main()
