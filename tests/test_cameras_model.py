"""S10 U3: cameras in the robot profile (HD / SD / transport / shown), passwords outside it (DPAPI), old files."""
import json
import os
import sys
import tempfile
import unittest

from tests import WatchdogTestCase

from robot import camera_secrets
from robot.cameras import Camera, CameraSetup, Layout, NoRobotCameras, cameras_from_json, migrate_weak_link
from robot.robot_profiles import ProfileStore, RobotProfile

URL_HD = 'rtsp://admin:s3cret@10.0.0.5:554/Streaming/Channels/101'
URL_SD = 'rtsp://admin:s3cret@10.0.0.5:554/Streaming/Channels/102'


class CameraModelTests(WatchdogTestCase):
    def test_default_shown_stream_is_sd_and_switching_flips_it(self):
        camera = Camera('front', hd_url='rtsp://h/101', sd_url='rtsp://h/102')
        self.assertEqual(camera.shown, 'sd')
        self.assertEqual(camera.url, 'rtsp://h/102')
        self.assertEqual(camera.switched().url, 'rtsp://h/101')
        self.assertEqual(camera.switched().switched(), camera)
        only_hd = Camera('rear', hd_url='rtsp://h/1')
        self.assertEqual(only_hd.url, 'rtsp://h/1')          # SD chosen but absent: the stream it has
        self.assertIs(only_hd.switched(), only_hd)

    def test_invalid_cameras_are_refused_in_words(self):
        for kwargs in ({'hd_url': 'rtsp://h/1', 'transport': 'http'},
                       {'hd_url': 'rtsp://h/1', 'role': 'sub'}, {'hd_url': 'rtsp://h/1', 'shown': 'xx'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Camera('c', **kwargs)

    def test_old_profile_cameras_migrate(self):
        old = [{'name': 'front', 'url': 'rtsp://h/101', 'role': 'main'},
               {'name': 'front-sub', 'url': 'rtsp://h/102', 'role': 'sub'},
               {'name': 'rear', 'url': 'rtsp://h/201', 'role': 'extra'}]
        cameras = cameras_from_json(old)
        self.assertEqual([c.name for c in cameras], ['front', 'rear'])
        self.assertEqual((cameras[0].hd_url, cameras[0].sd_url), ('rtsp://h/101', 'rtsp://h/102'))
        self.assertEqual(cameras[1].role, 'extra')
        self.assertEqual([c.shown for c in cameras], ['hd', 'hd'])     # watched in HD before S10: stays so

    def test_a_sub_stream_never_lands_on_another_camera(self):
        old = [{'name': 'front', 'url': 'rtsp://h/101', 'role': 'main'},
               {'name': 'front-sub', 'url': 'rtsp://h/102', 'role': 'sub'},
               {'name': 'front-sub2', 'url': 'rtsp://h/103', 'role': 'sub'},
               {'name': 'rear', 'url': 'rtsp://h/201', 'role': 'extra'},
               {'name': 'камера 4', 'url': 'rtsp://h/301', 'role': 'extra'}]
        cameras = cameras_from_json(old)
        self.assertEqual(cameras[1].sd_url, '')                       # rear keeps no SD stream
        self.assertEqual((cameras[-1].role, cameras[-1].sd_url), ('extra', 'rtsp://h/103'))
        self.assertEqual(len({c.name for c in cameras}), len(cameras))

    def test_malformed_camera_data_is_a_value_error(self):
        for items in (['rtsp://h/1'], 'rtsp://h/1', [{'name': 'a', 'url': 'u'}, {'name': 'a', 'url': 'v'}]):
            with self.subTest(items=items), self.assertRaises(ValueError):
                cameras_from_json(items)
        for layout in ({'rects': []}, {'rects': {'a': ['x', 1, 2, 3]}}, ['grid']):
            with self.subTest(layout=layout), self.assertRaises(ValueError):
                Layout.from_json(layout)
        self.assertEqual(Camera.from_json({'name': 'a', 'url': 'rtsp://h/1', 'transport': 'TCP'}).transport, 'tcp')

    def test_written_cameras_keep_url_for_older_programs(self):
        data = Camera('front', hd_url='rtsp://h/101', sd_url='rtsp://h/102').to_json()
        self.assertEqual(data['url'], 'rtsp://h/101')
        self.assertEqual(Camera.from_json(data), Camera('front', hd_url='rtsp://h/101', sd_url='rtsp://h/102'))

    def test_weak_link_migration(self):
        setup = CameraSetup((Camera('a', hd_url='rtsp://h/1', sd_url='rtsp://h/2', shown='hd'),
                             Camera('b', hd_url='rtsp://h/3', role='extra', shown='hd')))
        migrated = migrate_weak_link(setup, True)
        self.assertEqual([c.shown for c in migrated.cameras], ['sd', 'sd'])
        self.assertTrue(migrated.extra_paused)
        self.assertEqual([c.name for c in migrated.shown_cameras()], ['a'])
        self.assertIs(migrate_weak_link(setup, False), setup)

    def test_make_main_and_detector_default(self):
        setup = CameraSetup((Camera('a', hd_url='rtsp://h/1'), Camera('b', hd_url='rtsp://h/2', role='extra')))
        self.assertEqual(setup.detector().name, 'a')
        swapped = setup.make_main('b')
        self.assertEqual([(c.name, c.role) for c in swapped.cameras], [('b', 'main'), ('a', 'extra')])
        self.assertEqual(swapped.detector().name, 'b')

    def test_layout_round_trip(self):
        layout = Layout('custom', (('a', (0.0, 0.0, 0.5, 1.0)), ('b', (0.5, 0.0, 0.5, 0.5))))
        self.assertEqual(Layout.from_json(layout.to_json()), layout)
        with self.assertRaises(ValueError):
            Layout('diagonal')


class ProfileCamerasTests(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.mkdtemp()

    def test_profile_keeps_cameras_layout_and_detector(self):
        store = ProfileStore(self.directory)
        setup = CameraSetup((Camera('front', hd_url='rtsp://admin@h/101', sd_url='rtsp://admin@h/102'),
                             Camera('rear', hd_url='rtsp://h/201', role='extra', transport='udp')),
                            Layout('grid'), 'rear', True)
        store.add(RobotProfile('robot1', 'tcp_client', '127.0.0.1', 5760).with_camera_setup(setup))
        loaded = ProfileStore(self.directory).get('robot1').camera_setup
        self.assertEqual(loaded, setup)

    def test_old_profile_file_loads(self):
        path = os.path.join(self.directory, 'robot_profiles.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'profiles': {'robot1': {
                'transport': 'tcp_client', 'host': '127.0.0.1', 'port': 5760, 'sysid': 0, 'notes': '',
                'cameras': [{'name': 'cam', 'url': 'rtsp://h/1', 'role': 'main'},
                            {'name': 'cam-sub', 'url': 'rtsp://h/2', 'role': 'sub'}]}}}, f)
        profile = ProfileStore(self.directory).get('robot1')
        self.assertEqual([(c.name, c.hd_url, c.sd_url) for c in profile.camera_setup.cameras],
                         [('cam', 'rtsp://h/1', 'rtsp://h/2')])

    def test_export_without_addresses_has_no_camera_urls(self):
        from tools import robot_profile
        setup = CameraSetup((Camera('front', hd_url='rtsp://admin@10.9.8.7/101', sd_url='rtsp://10.9.8.7/102'),))
        ProfileStore(self.directory).add(RobotProfile('robotx', 'tcp_client', '127.0.0.1', 5760)
                                         .with_camera_setup(setup))
        path = os.path.join(self.directory, 'export.json')
        self.assertEqual(robot_profile.main(['--mapping-dir', self.directory, 'export', path, 'robotx'],
                                            say=lambda _t: None), 0)
        with open(path, encoding='utf-8') as f:
            text = f.read()
        self.assertNotIn('10.9.8.7', text)
        self.assertIn('"front"', text)

    def test_no_robot_migrates_once_without_losing_layout_or_password(self):
        secrets = camera_secrets.CameraSecrets(self.directory)
        legacy = NoRobotCameras(self.directory)
        camera = Camera('front', secrets.save_url(URL_HD), 'main', secrets.save_url(URL_SD), 'udp', 'hd')
        setup = CameraSetup((camera,), Layout('main_side'), 'front', True)
        legacy.save(setup)
        store = ProfileStore(self.directory)
        profile = store.get('')
        self.assertEqual(profile.camera_setup, setup)
        self.assertFalse(profile.transport)
        with self.assertRaises(ValueError):
            profile.settings()
        self.assertNotIn('', store.names())
        with open(store.path, encoding='utf-8') as stream:
            self.assertNotIn('s3cret', stream.read())
        if sys.platform == 'win32':
            self.assertEqual(camera_secrets.CameraSecrets(self.directory).full_url(profile.cameras[0].hd_url), URL_HD)
        store.add(profile.with_camera_setup(CameraSetup()), overwrite=True)
        self.assertEqual(ProfileStore(self.directory).get('').camera_setup, CameraSetup())
        self.assertEqual(legacy.load(), setup)

    def test_no_robot_cameras_are_saved(self):
        store = NoRobotCameras(self.directory)
        self.assertEqual(store.load(), CameraSetup())
        setup = CameraSetup((Camera('door', sd_url='rtsp://h/2'),), Layout('main_side'))
        store.save(setup)
        self.assertEqual(NoRobotCameras(self.directory).load(), setup)


@unittest.skipUnless(sys.platform == 'win32', 'DPAPI is Windows only')
class CameraPasswordTests(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.mkdtemp()

    def test_password_is_not_in_the_profile_and_comes_back_from_dpapi(self):
        secrets = camera_secrets.CameraSecrets(self.directory)
        saved = secrets.save_url(URL_HD)
        self.assertEqual(saved, 'rtsp://admin@10.0.0.5:554/Streaming/Channels/101')
        with open(secrets.path, encoding='utf-8') as f:
            self.assertNotIn('s3cret', f.read())
        self.assertEqual(camera_secrets.CameraSecrets(self.directory).full_url(saved), URL_HD)

    def test_the_same_camera_in_two_streams_shares_nothing_by_accident(self):
        secrets = camera_secrets.CameraSecrets(self.directory)
        hd = secrets.save_url(URL_HD)
        sd = secrets.save_url(URL_SD.replace('s3cret', 'other'))
        self.assertEqual(secrets.full_url(hd), URL_HD)
        self.assertEqual(secrets.full_url(sd), URL_SD.replace('s3cret', 'other'))

    def test_srt_passphrase_is_a_secret_too(self):
        url = 'srt://10.0.0.5:8890?streamid=read:cam&passphrase=0123456789ab'
        secrets = camera_secrets.CameraSecrets(self.directory)
        saved = secrets.save_url(url)
        self.assertNotIn('passphrase', saved)
        self.assertEqual(secrets.full_url(saved), url)

    def test_a_password_with_special_characters_never_reaches_the_profile(self):
        secrets = camera_secrets.CameraSecrets(self.directory)
        saved = secrets.save_url('rtsp://admin:pa#s?s@10.0.0.5/101')
        self.assertEqual(saved, 'rtsp://admin@10.0.0.5/101')
        self.assertEqual(secrets.full_url(saved), 'rtsp://admin:pa#s?s@10.0.0.5/101')
        with self.assertRaises(ValueError):                    # a '/' must be typed as %2F: never stored in clear
            secrets.save_url('rtsp://admin:a/b@10.0.0.5/101')

    def test_an_unreadable_passwords_file_is_set_aside_not_overwritten(self):
        secrets = camera_secrets.CameraSecrets(self.directory)
        with open(secrets.path, 'w', encoding='utf-8') as f:
            f.write('{"version": 2, "passwords": {"x": "y"}}')
        secrets.save_url(URL_HD)
        backups = [n for n in os.listdir(self.directory) if '.bad-' in n]
        self.assertEqual(len(backups), 1)
        self.assertEqual(secrets.full_url('rtsp://admin@10.0.0.5:554/Streaming/Channels/101'), URL_HD)

    def test_a_locked_passwords_file_is_never_rewritten(self):
        from unittest.mock import patch
        secrets = camera_secrets.CameraSecrets(self.directory)
        secrets.save_url(URL_HD)
        with open(secrets.path, encoding='utf-8') as f:
            before = f.read()
        with patch('builtins.open', side_effect=PermissionError('locked')):
            saved = secrets.save_url('rtsp://admin:other@10.0.0.6/101')
        self.assertEqual(saved, 'rtsp://admin@10.0.0.6/101')
        with open(secrets.path, encoding='utf-8') as f:
            self.assertEqual(f.read(), before)                     # the other passwords are all still there
        self.assertEqual([n for n in os.listdir(self.directory) if '.bad-' in n], [])
        self.assertEqual(secrets.full_url('rtsp://admin@10.0.0.6/101'), 'rtsp://admin:other@10.0.0.6/101')

    def test_a_url_without_password_is_kept_as_is(self):
        secrets = camera_secrets.CameraSecrets(self.directory)
        self.assertEqual(secrets.save_url('rtsp://10.0.0.5/live'), 'rtsp://10.0.0.5/live')
        self.assertEqual(secrets.full_url('rtsp://10.0.0.5/live'), 'rtsp://10.0.0.5/live')


if __name__ == '__main__':
    unittest.main()
