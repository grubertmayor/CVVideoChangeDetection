"""S6.10.7: --help shows the keys of normal use only; --help-advanced (or --help --all) the rest, in Ukrainian."""
import contextlib
import io
import os
import re
import tempfile
from unittest import mock

from tests import WatchdogTestCase

CONN = ['udp_client', '127.0.0.1', '14550']
TELEOP_ADVANCED = ('--arm', '--force-arm', '--control', '--expo-max', '--expo-levels', '--throttle-slew',
                   '--steering-slew', '--battery-hysteresis', '--battery-hold', '--tcp-stale-reconnect',
                   '--tcp-hold-silence', '--observe-after-quit', '--rate', '--sysid', '--no-tailscale',
                   '--show-addresses', '--gcs-heartbeat-hz', '--servo-rate-hz', '--dscp-ef')


def tools():
    from tools import joy_probe, mav_probe, robot_audit, robot_profile, robot_setup, teleop
    return {'teleop': teleop, 'mav_probe': mav_probe, 'joy_probe': joy_probe, 'robot_setup': robot_setup,
            'robot_audit': robot_audit, 'robot_profile': robot_profile}


class HelpTest(WatchdogTestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {'FRAMEGUARD_ROBOT_SETTINGS_DIR': tempfile.mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def help_of(self, module, *flags):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            module.parse_args(list(flags))
        self.assertEqual(caught.exception.code, 0)
        return out.getvalue()

    @staticmethod
    def options(text):
        return set(re.findall(r'^\s+(--[a-z][a-z-]*)', text, re.M))

    def test_short_help_hides_advanced_keys(self):
        advanced = {'teleop': TELEOP_ADVANCED + ('--mapping-dir',),
                    'mav_probe': ('--sysid', '--gcs-sysid', '--gcs-compid', '--show-addresses'),
                    'joy_probe': ('--with-deadman', '--mapping-dir', '--learn-seconds', '--rest-seconds',
                                  '--expo-levels'),
                    'robot_setup': ('--sysid', '--channels', '--mapping-dir', '--pulse', '--pwm', '--deadband',
                                    '--allow-special', '--amplitude', '--arm', '--with-identity', '--show-addresses'),
                    'robot_audit': ('--sysid', '--mapping-dir', '--show-addresses'),
                    'robot_profile': ('--mapping-dir', '--show-addresses')}
        for name, module in tools().items():
            with self.subTest(tool=name):
                short = self.help_of(module, '--help')
                full = self.help_of(module, '--help-advanced')
                self.assertEqual(self.help_of(module, '--help', '--all'), full)
                self.assertIn('--help-advanced', short)
                self.assertRegex(short, '[а-яіїєґ]')
                for flag in advanced[name]:
                    self.assertNotIn(flag, self.options(short), flag)
                    self.assertIn(flag, self.options(full), flag)
                self.assertIn('розширені параметри:', full)
                self.assertTrue(self.options(short) < self.options(full))
                self.assertEqual(module.parse_args.__module__, module.__name__)

    def test_teleop_advanced_list_and_descriptions(self):
        from tools import teleop
        full = self.help_of(teleop, '--help-advanced')
        section = full.split('розширені параметри:')[1]
        for flag in TELEOP_ADVANCED:
            self.assertIn(flag, self.options(section), flag)
            text = section.split(flag, 1)[1].split('\n  --')[0]
            self.assertRegex(text, '[а-яіїєґ]', flag)                   # a Ukrainian description

    def test_record_help_points_to_the_ride_report(self):
        # S7 C6: the short help says how to read a record afterwards
        from tools import teleop
        short = ' '.join(self.help_of(teleop, '--help').split())
        self.assertIn('pixi run ride_report', short)
        self.assertIn('docs/weak_link_video.md', short)

    def test_hidden_keys_keep_working(self):
        from tools import joy_probe, robot_audit, robot_setup, teleop
        args = teleop.parse_args(CONN + ['--arm', 'force', '--rate', '20', '--tcp-hold-silence', '0.5',
                                         '--no-tailscale', '--show-addresses', '--expo-levels', '0,0.3,0.6'])
        self.assertEqual((args.rc_arm, args.rate, args.tcp_hold_silence, args.tailscale, args.show_addresses),
                         ('force', 20.0, 0.5, False, True))
        self.assertTrue(joy_probe.parse_args(['--with-deadman']).with_deadman)
        hb = teleop.parse_args(CONN + ['--gcs-heartbeat-hz', '4'])                 # S7 C2
        self.assertEqual(hb.settings.gcs_heartbeat_hz, 4.0)
        self.assertEqual(teleop.parse_args(CONN).settings.gcs_heartbeat_hz, 2.0)
        self.assertEqual(robot_setup.parse_args(CONN + ['--pulse', '0.5', '--arm', 'software']).rc_arm, 'software')
        self.assertTrue(robot_audit.parse_args(CONN + ['--show-addresses']).show_addresses)

    def test_all_is_not_an_abbreviation(self):
        # review: outside --help, «--all» must not silently become robot_setup --allow-special
        from tools import robot_setup
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            robot_setup.parse_args(CONN + ['--manual', 'direct', '--throttle', '5', '--steering', '1', '--all'])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn('--all', err.getvalue())

    def test_help_into_an_ansi_code_page(self):
        from tools import mav_probe
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding='cp1252')
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            mav_probe.parse_args(['--help'])
        out.flush()
        self.assertEqual(caught.exception.code, 0)
        self.assertIn(b'--telemetry', raw.getvalue())

    def test_errors_in_ukrainian(self):
        from tools import teleop
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            teleop.parse_args(CONN + ['--rate', 'abc'])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn('використання: pixi run teleop', err.getvalue())
        self.assertIn('pixi run teleop: помилка:', err.getvalue())
