"""P1.11: our own loud alarm WAV, backend fallback order, mute, restart on a new object."""

import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import alarm
import app
from params import PARAM_SPECS
from tests import WatchdogTestCase


class FakeBackend:
    def __init__(self, name, error=None, log=None):
        self.name, self.error, self.log = name, error, log if log is not None else []

    def start(self, path, volume):
        self.log.append(('start', self.name, volume))
        if self.error:
            raise alarm.BackendError(self.error)

    def stop(self):
        self.log.append(('stop', self.name))


class BackendOrderTests(WatchdogTestCase):
    def setUp(self):
        alarm._last_logged.clear()                      # rate-limited log: each test sees its own failures
    def test_the_first_backend_that_plays_is_used(self):
        log = []
        player = alarm.AlarmPlayer([FakeBackend('qt', 'no QtMultimedia', log), FakeBackend('winsound', log=log),
                                    FakeBackend('beep', log=log)], wav_path='alarm.wav')
        with self.assertLogs('alarm', 'INFO') as logged:
            self.assertEqual(player.start(0.8), 'winsound')
        self.assertEqual([entry for entry in log if entry[0] == 'start'],
                         [('start', 'qt', 0.8), ('start', 'winsound', 0.8)])
        text = '\n'.join(logged.output)
        self.assertIn('no QtMultimedia', text)          # every failure is logged
        self.assertIn('via winsound', text)             # and which backend plays

    def test_restart_and_volume_change_reuse_the_backend_even_after_log_cooldown(self):
        calls = []
        player = alarm.AlarmPlayer([FakeBackend('qt', 'missing DLL', calls), FakeBackend('winsound', log=calls)])
        with self.assertLogs('alarm', 'INFO') as messages:
            self.assertEqual(player.start(0.8), 'winsound')
            player.stop()
            with patch('alarm.time.monotonic', return_value=time.monotonic() + 60):
                self.assertEqual(player.start(0.5), 'winsound')
                self.assertEqual(player.start(0.1), 'winsound')
        self.assertEqual(calls, [('start', 'qt', 0.8), ('start', 'winsound', 0.8), ('stop', 'winsound'),
                                 ('start', 'winsound', 0.5), ('stop', 'winsound'), ('start', 'winsound', 0.1)])
        self.assertEqual(sum('missing DLL' in line for line in messages.output), 1)
        self.assertEqual(sum('via winsound' in line for line in messages.output), 1)

    def test_a_failed_selected_backend_falls_through_and_keeps_the_replacement(self):
        calls = []
        sound = FakeBackend('winsound', log=calls)
        player = alarm.AlarmPlayer([sound, FakeBackend('beep', log=calls)])
        self.assertEqual(player.start(), 'winsound')
        sound.error = 'device removed'
        with self.assertLogs('alarm', 'INFO') as messages:
            self.assertEqual(player.start(), 'beep')
            self.assertEqual(player.start(), 'beep')
        self.assertEqual(calls.count(('start', 'winsound', 1.0)), 2)
        self.assertEqual(sum('via beep' in line for line in messages.output), 1)

    def test_the_beep_is_the_last_resort(self):
        beeps = []
        player = alarm.AlarmPlayer([FakeBackend('qt', 'x'), FakeBackend('winsound', 'y'), FakeBackend('cmd', 'z'),
                                    alarm.BeepBackend(lambda: beeps.append(1))], wav_path='alarm.wav')
        with self.assertLogs('alarm', 'WARNING'):
            self.assertEqual(player.start(), 'beep')
        self.assertEqual(beeps, [1])

    def test_the_default_order(self):
        names = [type(backend).__name__ for backend in alarm.AlarmPlayer.default(beep=lambda: None, silent=False).backends]
        self.assertEqual(names, ['QtSoundBackend', 'WinsoundBackend', 'CommandLoopBackend', 'BeepBackend'])

    def test_winsound_plays_the_file_in_a_loop_never_a_system_alias(self):
        calls = []

        class Winsound:
            SND_FILENAME, SND_ASYNC, SND_LOOP, SND_NODEFAULT, SND_PURGE, SND_ALIAS = 0x20000, 1, 8, 2, 0x40, 0x10000

            @staticmethod
            def PlaySound(sound, flags):
                calls.append((sound, flags))
        backend = alarm.WinsoundBackend(Winsound)
        backend.start(alarm.ALARM_WAV, 1.0)
        backend.thread.flush()
        sound, flags = calls[0]
        self.assertEqual(Path(sound), alarm.ALARM_WAV)
        self.assertTrue(flags & Winsound.SND_FILENAME and flags & Winsound.SND_LOOP and flags & Winsound.SND_ASYNC)
        self.assertFalse(flags & Winsound.SND_ALIAS)

    def test_linux_and_macos_players(self):
        started, terminated = [], []

        class Process:
            returncode = 0

            def __init__(self):
                self.done = __import__('threading').Event()

            def wait(self):
                self.done.wait(5)

            def poll(self):
                return None if not self.done.is_set() else 0

            def terminate(self):
                terminated.append(1)
                self.done.set()
        backend = alarm.CommandLoopBackend('linux', which=lambda name: '/usr/bin/' + name if name == 'aplay' else None,
                                           popen=lambda command, **_k: started.append(command) or Process())
        backend.start(alarm.ALARM_WAV, 1.0)
        deadline = time.monotonic() + 3
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        backend.stop()
        while not terminated and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(started[0][0], '/usr/bin/aplay')
        self.assertEqual(backend.name, 'aplay')
        self.assertEqual(terminated, [1])
        self.assertEqual(len(started), 1)                 # stopped: no new round
        mac = alarm.CommandLoopBackend('darwin', which=lambda name: None)
        with self.assertRaises(alarm.BackendError):
            mac.start(alarm.ALARM_WAV, 1.0)

    def test_a_qsoundeffect_that_never_loads_falls_through_to_the_next_backend(self):
        class Effect:
            class _Status:
                def __init__(self, name):
                    self.name = name

            def __init__(self, final):
                self.final, self.played = final, False
                self.calls = 0

            def setSource(self, url):
                pass

            def setLoopCount(self, count):
                pass

            def setVolume(self, volume):
                pass

            def status(self):
                self.calls += 1
                return self._Status('Loading' if self.calls < 3 else self.final)

            def play(self):
                self.played = True

            def stop(self):
                pass
        QApplication.instance() or QApplication([])
        log = []
        bad = alarm.QtSoundBackend(factory=lambda: Effect('Error'))
        player = alarm.AlarmPlayer([bad, FakeBackend('winsound', log=log)], wav_path=alarm.ALARM_WAV)
        with self.assertLogs('alarm', 'WARNING') as logged:
            for _ in range(3):                             # loading, loading, Error: another backend sounds each time
                self.assertEqual(player.start(), 'winsound')
                alarm._last_logged.clear()
        self.assertIn('status Error', ' | '.join(logged.output))
        effect = Effect('Ready')
        good = alarm.QtSoundBackend(factory=lambda: effect)
        player = alarm.AlarmPlayer([good], wav_path=alarm.ALARM_WAV)
        player.prepare()                                   # at program start; Ready at the third look
        self.assertEqual([player.start() for _ in range(3)], ['', '', 'QSoundEffect'])
        self.assertTrue(effect.played)

    def test_a_missing_qtmultimedia_is_probed_once(self):
        backend = alarm.QtSoundBackend()
        backend._unavailable = 'QtMultimedia is not available: test'
        with patch('builtins.__import__', side_effect=AssertionError('imported again')):
            with self.assertRaises(alarm.BackendError):
                backend._make_effect()

    def test_an_unreadable_wav_is_a_backend_failure_not_a_crash(self):
        with tempfile.TemporaryDirectory() as folder:
            broken = Path(folder) / 'broken.wav'
            broken.write_bytes(b'not a wav')
            with self.assertRaises(alarm.BackendError):
                alarm.scaled_wav(broken, 0.5)


class WavTests(WatchdogTestCase):
    def test_the_committed_wav_is_loud_without_clipping(self):
        samples, rate = alarm.read_wav(alarm.ALARM_WAV)
        peak_dbfs = 20 * np.log10(np.abs(samples).max())
        self.assertAlmostEqual(peak_dbfs, -1.0, delta=0.1)
        self.assertLess(np.abs(samples).max(), 1.0)
        self.assertEqual(rate, 44100)

    def test_the_wav_is_a_short_seamless_loop(self):
        samples, rate = alarm.read_wav(alarm.ALARM_WAV)
        self.assertAlmostEqual(len(samples) / rate, 1.0, delta=0.01)
        self.assertLess(abs(samples[0]), 0.01)           # starts and ends at zero: no click at the seam
        self.assertLess(abs(samples[-1]), 0.01)

    def test_the_committed_wav_is_what_the_script_makes(self):
        samples, _rate = alarm.read_wav(alarm.ALARM_WAV)
        self.assertLess(np.abs(samples - alarm.alarm_samples()).max(), 2.0 / 32767)

    def test_it_sits_in_the_ears_most_sensitive_band(self):
        samples, rate = alarm.read_wav(alarm.ALARM_WAV)
        energy = np.abs(np.fft.rfft(samples)) ** 2
        freqs = np.fft.rfftfreq(len(samples), 1.0 / rate)
        band = energy[(freqs >= 1000) & (freqs <= 4000)].sum()
        self.assertGreater(band / energy.sum(), 0.75)           # the harmonics above carry the rest

    def test_a_lower_volume_plays_a_scaled_copy(self):
        quiet = alarm.scaled_wav(alarm.ALARM_WAV, 0.5)
        loud, _rate = alarm.read_wav(alarm.ALARM_WAV)
        half, _rate = alarm.read_wav(quiet)
        self.assertAlmostEqual(np.abs(half).max() / np.abs(loud).max(), 0.5, delta=0.01)
        self.assertEqual(alarm.scaled_wav(alarm.ALARM_WAV, 1.0), alarm.ALARM_WAV)


class SettingsTests(WatchdogTestCase):
    def test_volume_and_mute_are_registered(self):
        volume, muted = PARAM_SPECS['alarm_volume_pct'], PARAM_SPECS['alarm_muted']
        self.assertEqual((volume.default, volume.min, volume.max, volume.unit), (100, 0, 100, '%'))
        self.assertIs(muted.default, False)
        for spec in (volume, muted):
            self.assertTrue(spec.new)
            self.assertEqual(spec.section, 'Тривога та вивід')
        self.assertIn('мікшер', volume.tooltip)


class WindowAlarmTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        store = QSettings(str(Path(self.folder.name) / 's.ini'), QSettings.IniFormat)
        with patch.object(app.MainWindow, '_start_gstreamer_probe'), \
                patch.object(app, 'QSettings', return_value=store):
            self.window = app.MainWindow(None, None)
        self.log = []
        self.window._alarm = alarm.AlarmPlayer([FakeBackend('fake', log=self.log)], wav_path='alarm.wav')

    def tearDown(self):
        self.window.close()
        self.folder.cleanup()

    def starts(self):
        return [entry for entry in self.log if entry[0] == 'start']

    def test_an_alert_starts_the_alarm_at_the_set_volume(self):
        self.window._setting_changed('alarm_volume_pct', 40)
        self.window._show_alert('New moving object detected (#1)')
        self.assertEqual(self.starts(), [('start', 'fake', 0.4)])

    def test_a_new_object_restarts_the_pattern_and_counts_the_event(self):
        self.window._show_alert('New moving object detected (#1)')
        self.window._show_alert('New moving object detected (#2)')
        self.assertEqual(len(self.starts()), 2)
        self.assertIn(('stop', 'fake'), self.log[1:])               # stopped, then started from the beginning
        self.assertIn('#2', self.window.event_label.text())
        self.assertIn('2', self.window.event_count_label.text())

    def test_acknowledge_stops_and_the_next_object_starts_again(self):
        self.window._show_alert('New moving object detected (#1)')
        self.window._confirm_change()
        self.assertEqual(self.log[-1], ('stop', 'fake'))
        self.window._show_alert('New moving object detected (#2)')
        self.assertEqual(len(self.starts()), 2)

    def test_mute_suppresses_the_sound_but_not_the_alert(self):
        self.window._setting_changed('alarm_muted', True)
        self.window._show_alert('New moving object detected (#3)')
        self.assertEqual(self.starts(), [])
        self.assertIn('#3', self.window.event_label.text())
        self.assertFalse(self.window.alarm_muted_label.isHidden())
        self.assertIn('вимкнено', self.window.alarm_muted_label.text().lower())

    def test_muting_while_it_sounds_stops_it(self):
        self.window._show_alert('New moving object detected (#1)')
        self.window._setting_changed('alarm_muted', True)
        self.assertEqual(self.log[-1], ('stop', 'fake'))
        self.window._setting_changed('alarm_muted', False)
        self.assertTrue(self.window.alarm_muted_label.isHidden())

    def test_the_sound_test_button_plays_even_when_muted(self):
        self.window._setting_changed('alarm_muted', True)
        self.window.alarm_test_button.click()
        self.assertEqual(len(self.starts()), 1)
        self.window._end_alarm_test()
        self.assertEqual(self.log[-1], ('stop', 'fake'))

    def test_a_volume_change_while_it_sounds_applies_at_once(self):
        self.window._show_alert('New moving object detected (#1)')
        self.window._setting_changed('alarm_volume_pct', 30)
        self.assertEqual(self.starts()[-1], ('start', 'fake', 0.3))

    def test_a_second_test_click_restarts_the_two_seconds(self):
        self.window.alarm_test_button.click()
        self.window.alarm_test_button.click()
        self.assertTrue(self.window._alarm_test_timer.isActive())
        self.assertEqual(self.window._alarm_test_timer.interval(), 2000)

    def test_volume_zero_plays_silence_through_a_backend(self):
        samples, _rate = alarm.read_wav(alarm.scaled_wav(alarm.ALARM_WAV, 0.0))
        self.assertEqual(np.abs(samples).max(), 0.0)

    def test_the_alert_is_logged_not_printed(self):
        with patch('builtins.print') as printed, self.assertLogs('app', 'WARNING') as logged:
            self.window._show_alert('New moving object detected (#5)')
        printed.assert_not_called()
        self.assertIn('#5', '\n'.join(logged.output))
