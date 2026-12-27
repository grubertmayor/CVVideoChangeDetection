"""S16 B1: one click switches the detection off (and on), whatever frames were already on their way."""
import os
import unittest
from unittest.mock import Mock, patch

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402

ON, OFF, WARMING = 'Детекція активна', 'Увімкнути детекцію', 'Прогрів моделі'
DETECTING, LIVE = app.STATE_DETECTING, app.STATE_PREVIEW
WARMUP = app.STATE_WARMING_UP + ' 3/30'
EXPOSURE = 'Зміна експозиції · прогрівання 3/30'
FLICKER = app.STATE_DETECTING + ' · Мерехтіння освітлення · захист призупинено'


class OneClickTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.now = 100.0
        patcher = patch('ui.detection_state.time.monotonic', lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.window = app.MainWindow(None, None)
        self.addCleanup(self.window.close)
        self.worker = Mock()
        self.worker.isRunning.return_value = True
        self.worker.take_latest_frame.return_value = None
        self.window.worker = self.worker
        self.window.worker_source_type = 'rtsp'
        self.window._set_running_controls(True)
        self.addCleanup(setattr, self.window, 'worker', None)

    def frame(self, state, after=0.03):
        self.now += after
        self.window._apply_frame_info({'state': state, 'fps': 15.0, 'nblobs': 0, 'frame_index': 1,
                                       'total_frames': 0, 'artifact_suspicious': False, 'alert_confirmed': False})

    def shown(self):
        button = self.window.start_detection_button
        return button.text(), button.isEnabled()

    def commands(self):
        return [call.args[0] for call in self.worker.request.call_args_list]

    def test_two_late_frames_do_not_undo_the_click(self):
        self.frame(DETECTING)
        self.assertEqual(self.shown(), (ON, False))
        self.window.stop_detection_button.click()
        for state in (DETECTING, DETECTING, LIVE):
            self.frame(state)
            self.assertEqual(self.shown(), (OFF, True), state)
            self.assertEqual(self.window.status_chip.text(), app.S.CHIP_LIVE)
            self.assertNotEqual(self.window.live_status.text(), DETECTING)
        self.assertEqual(self.commands(), ['disable_detection'])

    def test_switching_on_ignores_the_old_live_frames(self):
        self.frame(LIVE)
        self.window.start_detection_button.click()
        for state in (LIVE, LIVE):
            self.frame(state)
            self.assertEqual(self.shown(), (ON, False))
        self.frame(WARMUP)
        self.assertEqual(self.shown(), (WARMING, False))
        self.frame(DETECTING)
        self.assertEqual(self.shown(), (ON, False))

    def test_the_workers_real_state_is_shown_after_two_seconds(self):
        self.frame(DETECTING)
        self.window._disable_detection()
        self.frame(DETECTING, after=1.9)
        self.assertEqual(self.shown(), (OFF, True))
        self.frame(DETECTING, after=0.2)                       # it never obeyed: say so
        self.assertEqual(self.shown(), (ON, False))
        self.frame(LIVE)                                       # and a detector that is off is shown as off
        self.assertEqual(self.shown(), (OFF, True))

    def test_every_state_of_a_running_detector_counts_as_running(self):
        for state in (EXPOSURE, FLICKER, DETECTING):
            with self.subTest(state=state):
                self.frame(LIVE)
                self.frame(state)
                self.assertNotEqual(self.shown()[0], OFF)
                self.window._disable_detection()
                self.frame(state)
                self.assertEqual(self.shown(), (OFF, True))
                self.frame(LIVE)

    def test_a_damaged_frame_says_nothing_about_the_detector(self):
        self.frame(DETECTING)
        self.frame('Битий кадр · пропущено')
        self.assertEqual(self.shown(), (ON, False))
        self.window._disable_detection()
        self.frame('Битий кадр · пропущено')
        self.frame(DETECTING)
        self.assertEqual(self.shown(), (OFF, True))

    def test_the_key_the_radio_button_and_the_macro_go_the_same_way(self):
        catalog = self.window.action_bindings.catalog
        run = lambda action: catalog.run(action, 'Клавіша F8')              # noqa: E731
        self.frame(DETECTING)
        run('detector.toggle')
        self.frame(DETECTING)                                  # late
        self.assertEqual(self.shown(), (OFF, True))
        run('detector.toggle')                                 # the second press switches on again
        self.frame(LIVE)
        self.assertEqual(self.shown(), (ON, False))
        self.assertEqual(self.commands(), ['disable_detection', 'start_detection'])
        run('detector.off')
        self.assertEqual(self.commands()[-1], 'disable_detection')


if __name__ == '__main__':
    unittest.main()
