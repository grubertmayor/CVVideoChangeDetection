"""S13 A1: the alarm sound is loaded once at program start; an alert never waits for a load or the sound device."""
import threading
import time
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

import alarm
from tests import WatchdogTestCase


class Status:
    def __init__(self, name):
        self.name = name


class SlowEffect:
    """A QSoundEffect that is Ready only ``load_s`` after setSource; its final status can be an error."""

    def __init__(self, log, load_s=0.0, final='Ready'):
        self.log, self.load_s, self.final = log, load_s, final
        self.loaded_at = None

    def setSource(self, _url):
        self.log.append('load')
        self.loaded_at = time.monotonic() + self.load_s

    def setLoopCount(self, _count):
        pass

    def setVolume(self, volume):
        self.log.append(('volume', volume))

    def status(self):
        return Status('Null' if self.loaded_at is None else
                      self.final if time.monotonic() >= self.loaded_at else 'Loading')

    def play(self):
        self.log.append('play')

    def stop(self):
        self.log.append('stop')


class Spare:
    name = 'spare'

    def __init__(self):
        self.log = []

    def start(self, _path, volume):
        self.log.append(('start', volume))

    def stop(self):
        self.log.append('stop')


class LoadOnceTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        alarm._last_logged.clear()

    def player(self, *effects):
        made = list(effects)
        self.qt = alarm.QtSoundBackend(factory=lambda: made.pop(0))
        self.spare = Spare()
        return alarm.AlarmPlayer([self.qt, self.spare])

    def test_twenty_alerts_load_once_and_each_restarts_the_sound(self):
        log = []
        player = self.player(SlowEffect(log))
        player.prepare()
        for _ in range(20):
            self.assertEqual(player.start(0.8), 'QSoundEffect')
        self.assertEqual(log.count('load'), 1)
        self.assertEqual(log.count('play'), 20)
        self.assertEqual([entry for entry in log if entry != 'load'][-3:], ['stop', ('volume', 0.8), 'play'])

    def test_an_alert_during_a_slow_load_does_not_wait_and_the_next_backend_sounds(self):
        log = []
        player = self.player(SlowEffect(log, load_s=0.4))
        started = time.perf_counter()
        player.prepare()
        self.assertEqual(player.start(1.0), 'spare')
        self.assertLess(time.perf_counter() - started, 0.010)
        time.sleep(0.45)
        self.assertEqual(player.start(1.0), 'QSoundEffect')          # loaded meanwhile: it is the one from now on
        self.assertEqual(self.spare.log, [('start', 1.0), 'stop'])
        self.assertEqual(log.count('load'), 1)

    def test_a_volume_change_does_not_load_again(self):
        log = []
        player = self.player(SlowEffect(log))
        player.prepare()
        for volume in (1.0, 0.5, 0.2):
            player.start(volume)
        self.assertEqual([entry[1] for entry in log if entry[0] == 'volume'], [1.0, 0.5, 0.2])
        self.assertEqual(log.count('load'), 1)

    def test_a_failed_load_reloads_in_the_background(self):
        bad, good = [], []
        player = self.player(SlowEffect(bad, final='Error'), SlowEffect(good))
        player.prepare()
        with self.assertLogs('alarm', 'WARNING') as logged:
            self.assertEqual(player.start(1.0), 'spare')
        self.assertIn('status Error', ' | '.join(logged.output))
        self.assertEqual(player.start(1.0), 'QSoundEffect')
        self.assertEqual(good.count('load'), 1)

    def test_another_output_device_reloads_and_a_sounding_alarm_goes_on_there(self):
        old, new = [], []
        player = self.player(SlowEffect(old), SlowEffect(new, load_s=0.05))
        player.prepare()
        player.start(0.6)
        self.qt.device_changed()
        self.assertEqual(old[-1], 'stop')
        self.assertNotIn('play', new)
        time.sleep(0.06)
        player.tick()
        self.assertEqual(new[-2:], [('volume', 0.6), 'play'])
        player.stop()
        self.assertEqual(new[-1], 'stop')

    def test_another_backend_sounds_until_the_new_device_is_loaded(self):
        old, new = [], []
        player = self.player(SlowEffect(old), SlowEffect(new, load_s=0.05))
        player.prepare()
        player.start(0.6)
        self.qt.device_changed()
        player.tick()
        self.assertEqual(player.active.name, 'spare')
        time.sleep(0.06)
        player.tick()
        self.assertEqual((player.active.name, new[-1]), ('QSoundEffect', 'play'))

    def test_a_device_that_does_not_load_leaves_the_other_backend_sounding(self):
        player = self.player(SlowEffect([]), SlowEffect([], final='Error'))
        player.prepare()
        player.start(1.0)
        self.qt.device_changed()
        for _ in range(3):
            player.tick()
        self.assertEqual(player.active.name, 'spare')

    def test_a_failure_on_a_thread_does_not_forget_the_backend_that_was_loading(self):
        qt = []
        player = self.player(SlowEffect(qt, load_s=0.05))
        failing, last = Mock(error='', restarts_in_place=False), Mock(error='')
        failing.name, last.name = 'winsound', 'beep'
        player.backends[1:] = [failing, last]
        player.prepare()
        self.assertEqual(player.start(1.0), 'winsound')
        failing.error = 'no device'
        player.tick()
        self.assertEqual(player.active.name, 'beep')
        time.sleep(0.06)
        self.assertEqual(player.start(1.0), 'QSoundEffect')

    def test_stop_while_the_new_device_loads_stays_silent(self):
        old, new = [], []
        player = self.player(SlowEffect(old), SlowEffect(new))
        player.prepare()
        player.start(1.0)
        self.qt.device_changed()
        player.stop()
        player.tick()
        self.assertNotIn('play', new)


class NoBlockingTests(WatchdogTestCase):
    def test_a_slow_winsound_never_blocks_the_caller(self):
        calls, release = [], threading.Event()

        class Winsound:
            SND_FILENAME, SND_ASYNC, SND_LOOP, SND_NODEFAULT, SND_PURGE = 0x20000, 1, 8, 2, 0x40

            @staticmethod
            def PlaySound(sound, _flags):
                release.wait(5)
                calls.append(sound)
        took = []
        for _ in range(5):                          # the best of five: another process may take the core for 15 ms
            calls.clear()
            release.clear()
            backend = alarm.WinsoundBackend(Winsound)
            player = alarm.AlarmPlayer([backend])
            started = time.perf_counter()
            player.start(1.0)
            player.start(1.0)                       # a new object: restarted in place, no stop between
            player.stop()
            took.append(time.perf_counter() - started)
            release.set()
            backend.thread.flush()
            self.assertEqual(calls, [str(alarm.ALARM_WAV)] * 2 + [None])
        self.assertLess(min(took), 0.010)

    def test_a_winsound_failure_on_its_thread_goes_on_to_the_next_backend(self):
        class Winsound:
            SND_FILENAME, SND_ASYNC, SND_LOOP, SND_NODEFAULT, SND_PURGE = 0x20000, 1, 8, 2, 0x40

            @staticmethod
            def PlaySound(_sound, _flags):
                raise RuntimeError('no device')
        backend, spare = alarm.WinsoundBackend(Winsound), Spare()
        player = alarm.AlarmPlayer([backend, spare])
        player.start(0.7)
        backend.thread.flush()
        player.tick()
        self.assertEqual(spare.log, [('start', 0.7)])
        self.assertIs(player.active, spare)
        player.start(0.7)                       # the working one is kept
        self.assertEqual(spare.log, [('start', 0.7), 'stop', ('start', 0.7)])

    def test_the_tests_never_sound_the_real_alarm(self):
        self.assertEqual([b.name for b in alarm.AlarmPlayer.default().backends], ['silent'])

    def test_qtmultimedia_is_imported_off_the_calling_thread(self):
        threads = []
        backend = alarm.QtSoundBackend()
        with patch.object(alarm.QtSoundBackend, '_import_qt',
                          lambda _self: threads.append(threading.current_thread())):
            backend.prepare(alarm.ALARM_WAV)
            backend._import.join(5)
        self.assertEqual(len(threads), 1)
        self.assertIsNot(threads[0], threading.current_thread())
