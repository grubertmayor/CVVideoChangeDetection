"""tools/sim/failsafe_probe.py against fake_robot (S5.4): the measurement row of each kind of loss."""
from tests import WatchdogTestCase


def probe(scenario, **kw):
    from tools.sim import failsafe_probe
    args = failsafe_probe.parse_args(['--robot', 'fake', '--scenario', scenario, '--drive-s', '1.5',
                                      '--loss-s', str(kw.pop('loss_s', 2.0)), '--resume-s', '1.0'])
    return failsafe_probe.run(args, log=lambda text: None)


class FailsafeProbeTest(WatchdogTestCase):
    def check_stop_and_resume(self, row):
        self.assertAlmostEqual(row['speed_before_mps'], 3.0, delta=0.2, msg=row)
        self.assertEqual(row['states_during_loss'], ['ARMED MANUAL'], row)
        self.assertGreater(row['samples_during_loss'], 30, row)
        self.assertIn('Control timeout: motors neutral', [text for _t, text in row['texts']], row)
        self.assertLess(row['resume_outputs_s'], 0.1, row)            # obeys the held stick at once
        self.assertLess(row['resume_speed_above_0.1_s'], 0.2, row)

    def test_cut_stops_after_the_control_timeout(self):
        row = probe('cut')
        self.check_stop_and_resume(row)
        self.assertGreaterEqual(row['outputs_neutral_s'], 0.68, row)  # fake_robot --control-timeout 0.7
        self.assertLess(row['outputs_neutral_s'], 0.95, row)
        self.assertLess(row['speed_below_0.1_s'], 1.2, row)           # + 3 m/s at 8 m/s^2
        self.assertAlmostEqual(row['loss_s'], 2.0, delta=0.15, msg=row)

    def test_unplug_sends_neutral_first(self):
        row = probe('unplug')
        self.assertAlmostEqual(row['unplug_to_last_command_s'], 0.5, delta=0.12, msg=row)
        self.assertLess(row['outputs_neutral_from_unplug_s'], 0.2, row)            # 25 Hz sender, 50 Hz samples
        self.assertLess(row['speed_below_0.1_from_unplug_s'], 0.6, row)
        self.check_stop_and_resume(row)

    def test_killed_sender_process(self):
        row = probe('kill')
        self.check_stop_and_resume(row)
        self.assertGreaterEqual(row['outputs_neutral_s'], 0.68, row)
        self.assertLess(row['outputs_neutral_s'], 0.95, row)

    def test_a_robot_that_never_stops_is_not_reported_as_stopped(self):
        # review S5.4: no neutral sample / no slow sample = None, never 0
        import threading
        import types
        from tools.sim.failsafe_probe import analyse
        obs = types.SimpleNamespace(lock=threading.Lock(), texts=[],
                                    state=[(t / 10, True, 'MANUAL') for t in range(100)],
                                    out=[(t / 10, (0.75, 0.0), False) for t in range(100)],
                                    speed=[(t / 10, 3.0) for t in range(100)])
        relay = types.SimpleNamespace(manual_out=[t / 25 for t in range(100)] + [6.0 + t / 25 for t in range(50)])
        for marks in ({'loss': 3.0, 'resume': 6.0}, {'loss': 3.0, 'unplug': 3.0, 'resume': 6.0}):
            row = analyse(obs, relay, marks, 1.0)
            self.assertIsNone(row['outputs_neutral_s'], row)
            self.assertIsNone(row['speed_below_0.1_s'], row)
        with self.assertRaises(RuntimeError):            # nothing reached the robot before the resume
            analyse(obs, types.SimpleNamespace(manual_out=[7.0]), {'loss': 3.0, 'resume': 6.0}, 1.0)

    def test_fake_robot_takes_the_outage_option(self):
        from tools import fake_robot
        args = fake_robot.parse_args(['--outage', '10:2'])
        self.assertEqual(args.outage, [(10.0, 2.0)])
