"""S3.1: robot.joystick: the JoystickSource backends (SDL2 via pysdl2, a scripted fake) and the poller."""
import threading
import time
import unittest
from unittest import mock

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for

TX12 = dict(name='Radiomaster TX12 Joystick', guid='0300437f09120000544f000000000000', axes=8, buttons=24, hats=0)
PAD = dict(name='Other Pad', guid='03000000aaaa0000bbbb000000000000', axes=4, buttons=10, hats=1)


class FakeSourceTest(WatchdogTestCase):
    def test_list_open_read_and_remove(self):
        from robot.joystick import FakeJoystickSource
        fake = FakeJoystickSource()
        fake.plug(**PAD)
        fake.plug(**TX12)
        self.assertEqual([(d.name, d.axes, d.buttons, d.hats) for d in fake.devices()],
                         [('Other Pad', 4, 10, 1), ('Radiomaster TX12 Joystick', 8, 24, 0)])
        self.assertEqual(fake.open('').name, 'Other Pad')                         # '' = the first
        self.assertEqual(fake.open('tx12').guid, TX12['guid'])                     # name, case-insensitive
        self.assertEqual(fake.open(TX12['guid']).name, TX12['name'])               # GUID
        self.assertIsNone(fake.open('nothing'))
        fake.open('tx12')
        fake.set_axis(TX12['guid'], 1, -0.5)
        fake.set_button(TX12['guid'], 3, True)
        state = fake.read()
        self.assertEqual((state.axes[1], state.buttons[3], len(state.axes), len(state.buttons)), (-0.5, True, 8, 24))
        fake.unplug(TX12['guid'])
        self.assertIsNone(fake.read())
        self.assertEqual([e[0] for e in fake.poll_events()], ['added', 'added', 'removed'])


class PollerTest(WatchdogTestCase):
    def poller(self, fake, **settings):
        from robot.joystick import JoystickPoller
        from robot.settings import JoystickSettings
        events = []
        lock = threading.Lock()
        poller = JoystickPoller(lambda: fake, JoystickSettings(**settings))

        def add(*args):
            with lock:
                events.append(args)
        poller.subscribe('connected', lambda info: add('connected', info.guid))
        poller.subscribe('disconnected', lambda info, reason: add('disconnected', reason))
        poller.start()
        self.addCleanup(poller.close)
        return poller, events

    def test_polls_at_the_set_rate_from_its_own_thread(self):
        from robot.joystick import FakeJoystickSource
        fake = FakeJoystickSource()
        fake.plug(**TX12)
        poller, events = self.poller(fake, joystick_poll_hz=50)
        self.assertTrue(wait_for(lambda: events, 1))
        fake.set_axis(TX12['guid'], 0, 0.25)
        self.assertTrue(wait_for(lambda: poller.state() and poller.state().axes[0] == 0.25, 0.5))
        reads = fake.reads
        time.sleep(1.0)
        self.assertAlmostEqual(fake.reads - reads, 50, delta=8)
        self.assertNotEqual(fake.thread_ids, {threading.get_ident()})
        self.assertEqual(len(fake.thread_ids), 1)                                  # one thread does all calls

    def test_removed_then_plugged_again(self):
        from robot.joystick import FakeJoystickSource
        fake = FakeJoystickSource()
        fake.plug(**TX12)
        poller, events = self.poller(fake, joystick_rescan_s=0.1)
        self.assertTrue(wait_for(lambda: events == [('connected', TX12['guid'])], 1), events)
        t0 = time.perf_counter()
        fake.unplug(TX12['guid'])
        self.assertTrue(wait_for(lambda: len(events) == 2, 1), events)
        self.assertLess(time.perf_counter() - t0, 0.1)
        self.assertEqual(events[1], ('disconnected', 'removed'))
        self.assertFalse(poller.connected)
        fake.plug(**TX12)
        self.assertTrue(wait_for(lambda: len(events) == 3, 1), events)
        self.assertEqual(events[2], ('connected', TX12['guid']))

    def test_stalled_reads_disconnect_after_the_timeout(self):
        from robot.joystick import FakeJoystickSource
        fake = FakeJoystickSource()
        fake.plug(**TX12)
        poller, events = self.poller(fake, joystick_disconnect_s=0.3)
        self.assertTrue(wait_for(lambda: events, 1))
        t0 = time.perf_counter()
        fake.fail_reads = True                       # no error, no removal: reads just stop succeeding
        self.assertTrue(wait_for(lambda: len(events) == 2, 1), events)
        self.assertAlmostEqual(time.perf_counter() - t0, 0.3, delta=0.1)
        self.assertEqual(events[1], ('disconnected', 'no data for 0.3 s'))
        fake.fail_reads = False
        self.assertTrue(wait_for(lambda: len(events) == 3, 1), events)

    def test_another_device_is_not_taken_for_the_chosen_one(self):
        from robot.joystick import FakeJoystickSource
        fake = FakeJoystickSource()
        fake.plug(**PAD)
        poller, events = self.poller(fake, joystick_device='TX12', joystick_rescan_s=0.1)
        time.sleep(0.4)
        self.assertEqual(events, [])
        fake.plug(**TX12)
        self.assertTrue(wait_for(lambda: events == [('connected', TX12['guid'])], 1), events)

    def test_source_errors_are_logged_and_retried(self):
        from robot.joystick import FakeJoystickSource
        fake = FakeJoystickSource()
        fake.plug(**TX12)
        fake.raise_on_read = RuntimeError('SDL error')
        with self.assertLogs('robot.joystick', 'WARNING') as logs:
            poller, events = self.poller(fake, joystick_disconnect_s=0.2)
            time.sleep(0.5)
        self.assertLessEqual(len(logs.output), 3)                                 # rate-limited
        self.assertFalse(poller.connected)


class SdlSourceTest(WatchdogTestCase):
    def test_background_events_hint_is_set_before_init_and_no_video(self):
        import sdl2
        from robot.joystick import SdlJoystickSource
        seen = {}
        real_init = sdl2.SDL_Init

        def init(flags):
            seen['hint'] = sdl2.SDL_GetHint(sdl2.SDL_HINT_JOYSTICK_ALLOW_BACKGROUND_EVENTS)
            seen['flags'] = flags
            return real_init(flags)
        with mock.patch.object(sdl2, 'SDL_Init', init):
            source = SdlJoystickSource()
        try:
            self.assertEqual(seen['hint'], b'1')
            self.assertFalse(seen['flags'] & sdl2.SDL_INIT_VIDEO)
            self.assertEqual(sdl2.SDL_WasInit(sdl2.SDL_INIT_VIDEO), 0)
            for device in source.devices():                       # a TX12 may be plugged in, or nothing
                self.assertEqual(len(device.guid), 32)
        finally:
            source.close()

    def test_missing_pysdl2_message(self):
        from tools import robot_deps
        with mock.patch.dict('sys.modules', {'sdl2': None}), mock.patch('sys.stderr') as err:
            with self.assertRaises(SystemExit) as stop:
                robot_deps.require_sdl2()
        self.assertEqual(stop.exception.code, 6)
        text = ''.join(str(c.args[0]) for c in err.write.call_args_list)
        self.assertIn('pixi run robot_deps', text)
        self.assertIn('pysdl2', text)


if __name__ == '__main__':
    unittest.main()
