"""S6.8.2: stand test with a real amplitude, live input / output diagnostics, --check of a mapping."""
import json
import os
import tempfile
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_rc_override import config_for
from tests.test_robot_link import wait_for
from tests.test_stand_test import Script, ScriptedLink


def direct_mapping(reverse_throttle=False, reverse_steering=False):
    from robot.rc_override import ChannelMap, RcMapping
    return RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900, reverse=reverse_throttle),
                                ChannelMap(1, 'steering', 1100, 1500, 1900, reverse=reverse_steering)),
                     source='user')


def tank_mapping():
    from robot.rc_override import ChannelMap, RcMapping
    return RcMapping('tank', (ChannelMap(1, 'left', 1100, 1500, 1900), ChannelMap(3, 'left', 1100, 1500, 1900),
                              ChannelMap(5, 'right', 1100, 1500, 1900), ChannelMap(6, 'right', 1100, 1500, 1900)),
                     source='user')


def obs(forward, back, right, left):
    from robot.stand_wizard import parse_wheels
    return {k: parse_wheels(v) for k, v in (('forward', forward), ('back', back), ('right', right), ('left', left))}


class VerdictTest(WatchdogTestCase):
    def test_parse_wheels(self):
        from robot.stand_wizard import parse_wheels
        self.assertEqual(parse_wheels('вн'), ('f', 'b'))
        self.assertEqual(parse_wheels(' В, С '), ('f', 's'))
        self.assertEqual(parse_wheels('fb'), ('f', 'b'))
        self.assertEqual(parse_wheels('кп'), ('steer', 'right'))
        self.assertEqual(parse_wheels('кл'), ('steer', 'left'))
        for bad in ('', 'в', 'вxx', 'так', None):
            self.assertIsNone(parse_wheels(bad))

    def test_direct(self):
        from robot.stand_wizard import check_verdict
        m = direct_mapping()
        cases = {
            'right': (obs('вв', 'нн', 'вн', 'нв'), True, None),
            'car steering': (obs('вв', 'нн', 'кп', 'кл'), True, None),
            'throttle reversed': (obs('нн', 'вв', 'вн', 'нв'), False, '--reverse 3'),
            'steering reversed': (obs('вв', 'нн', 'нв', 'вн'), False, '--reverse 1'),
            'roles swapped': (obs('вн', 'нв', 'вв', 'нн'), False, 'поміняйте ролі: --throttle 1 --steering 3'),
            'roles swapped (steering said)': (obs('вв', 'нн', 'нн', 'вв'), False, 'поміняйте ролі'),
            'dead band': (obs('сс', 'сс', 'вн', 'нв'), False, 'мертвій зоні'),
            'no reverse on the ESC': (obs('вв', 'сс', 'вн', 'нв'), False, 'без реверсу'),
            'one side only': (obs('вс', 'нс', 'вн', 'нв'), False, 'одна сторона'),
        }
        for name, (observed, ok, text) in cases.items():
            with self.subTest(name):
                got_ok, advice = check_verdict(m, observed)
                self.assertEqual(got_ok, ok, advice)
                if text:
                    self.assertTrue(any(text in a for a in advice), advice)
                else:
                    self.assertEqual(advice, [])
        got_ok, advice = check_verdict(direct_mapping(reverse_throttle=True), obs('нн', 'вв', 'вн', 'нв'))
        self.assertTrue(any('зняти реверс з RC3' in a for a in advice), advice)

    def test_tank(self):
        from robot.stand_wizard import check_verdict
        m = tank_mapping()
        self.assertEqual(check_verdict(m, obs('вв', 'нн', 'вн', 'нв')), (True, []))
        ok, advice = check_verdict(m, obs('вв', 'нн', 'нв', 'вн'))
        self.assertFalse(ok)
        self.assertIn('сторони переплутані: поміняйте --left 5,6 --right 1,3', advice)
        ok, advice = check_verdict(m, obs('нв', 'вн', 'нн', 'вв'))
        self.assertTrue(any('ліві колеса крутяться назад: --reverse 1,3' in a for a in advice), advice)
        ok, advice = check_verdict(m, obs('вс', 'нс', 'вс', 'нс'))
        self.assertTrue(any('праві колеса стоять: канали RC5, RC6' in a for a in advice), advice)
        ok, advice = check_verdict(m, {'forward': ('f', 'f')})
        self.assertFalse(ok)


class MonitorDiagnoseTest(WatchdogTestCase):
    def setUp(self):
        from robot import vehicle_config as vc
        self.params = dict(vc.load_param_file(sets.ROBOT1_PARAM))
        # robot1 after P: RCINnScaled, SERVO2_REVERSED 0
        self.params.update(SERVO1_FUNCTION=140, SERVO2_FUNCTION=142, SERVO3_FUNCTION=144, SERVO4_FUNCTION=145,
                           SERVO2_REVERSED=0)

    def test_why_1560_shows_as_1540(self):
        from robot import rc_monitor as m
        self.assertEqual(m.outputs_of(self.params, 1), [(1, 'scaled')])
        self.assertEqual(m.outputs_of(self.params, 3), [(2, 'scaled')])
        self.assertEqual(m.outputs_of(sets.passthrough2(), 3), [(3, 'raw')])
        self.assertEqual(m.outputs_of(sets.rcpassthru(), 1), [(1, 'raw')])
        # RC1 1100/1500/1900 with RC1_DZ 30 onto SERVO1 1000/1500/2000
        self.assertEqual([m.scaled_output(self.params, 1, 1, v) for v in (1500, 1530, 1560, 1600, 1700, 1900, 1440)],
                         [1500, 1500, 1540, 1594, 1729, 2000, 1460])
        self.assertEqual(m.scaled_output(self.params, 5, 3, 1560), 1575)          # RC5_DZ 0
        self.assertIsNone(m.scaled_output({}, 1, 1, 1560))

    def test_verdicts(self):
        from robot.rc_monitor import Snapshot, diagnose
        p = self.params
        cases = {
            'no telemetry': (Snapshot(), None, 'RC_CHANNELS не надходить'),
            'override lost': (Snapshot(rc_in={1: 1500}, servo={1: 1500}), None, 'вхід не змінився'),
            'dead zone RC1_DZ': (Snapshot(rc_in={1: 1520}, servo={1: 1500}), None, 'мертва зона RC1_DZ 30'),
            'ESC dead band': (Snapshot(rc_in={1: 1560}, servo={1: 1540}), False, 'мертва зона регулятора'),
            'moved': (Snapshot(rc_in={1: 1560}, servo={1: 1540}), True, 'вихід змінився'),
            'unexpected output': (Snapshot(rc_in={1: 1560}, servo={1: 1600}), None, 'замість очікуваних 1540'),
            'failsafe': (Snapshot(rc_in={1: 1700}, servo={1: 1500}), None, 'failsafe'),
        }
        for name, (snap, moved, text) in cases.items():
            with self.subTest(name):
                sent = (snap.rc_in or {}).get(1, 1560) if name not in ('override lost',) else 1560
                line, verdict = diagnose(1, sent, snap, p, moved=moved)
                self.assertIn(text, verdict)
                self.assertTrue(line.startswith('RC1 надіслано {}'.format(sent)), line)
        line, verdict = diagnose(7, 1600, Snapshot(rc_in={7: 1600}, servo={1: 1500}), p)
        self.assertIn('жоден вихід', verdict)
        line, _ = diagnose(1, 1560, Snapshot(rc_in={1: 1560}, servo={1: 1540}), p)
        self.assertEqual(line, 'RC1 надіслано 1560 → вхід 1560 → вихід 1 1540')

    def test_monitor_on_fake_robot(self):
        from robot import rc_monitor, rc_override
        from tests.test_fake_robot_outputs import OutputsTest
        rig = OutputsTest('test_passthrough_follows_disarmed_and_holds_after_loss')
        rig.addCleanup = self.addCleanup
        rig.assertTrue = self.assertTrue
        robot, link, config = rig.connect('--outputs', 'passthrough', '--param', 'SERVO1_FUNCTION=140',
                                          '--param', 'SERVO1_MIN=1000', '--param', 'SERVO1_MAX=2000')
        monitor = rc_monitor.RcMonitor(link)
        results = monitor.start()
        self.assertEqual(set(results.values()), {0})                  # MAV_RESULT_ACCEPTED
        for _ in range(10):
            link.send(rc_override.override_message(1, 1, {1: 1560, 3: 1620}))
            time.sleep(0.05)
        self.assertTrue(wait_for(lambda: (monitor.snapshot().servo or {}).get(1) == 1540, 2), monitor.snapshot())
        snap = monitor.snapshot()
        self.assertEqual((snap.rc_in[1], snap.rc_in[3], snap.servo[3]), (1560, 1620, 1620))   # output 3 raw
        self.assertEqual(rc_monitor.diagnose(1, 1560, snap, config.params, moved=False)[1],
                         'вихід змінився, колеса стоять: мабуть, мертва зона регулятора — спробувати більший сигнал')
        monitor.stop()
        self.assertIsNone(robot.intervals.get('RC_CHANNELS'))


class StandRunTest(WatchdogTestCase):
    def test_step_up_when_nothing_moved(self):
        from robot import vehicle_config as vc
        from robot.stand_wizard import StandTest
        link = ScriptedLink()
        config = config_for(sets.passthrough2())
        said = []
        ask = Script(['так', 'н', 'н', 'так', 'л', 'в', 'п', 'в', 'так', 'так'])
        mapping = StandTest(link, config, ask, said.append, pulse_s=0.05).run()
        self.assertTrue(mapping.verified)
        self.assertEqual([(c.rc, c.moved_at) for c in mapping.channels], [(1, 0.45), (3, 0.45)])
        self.assertTrue(any('45 %' in q for q in ask.asked), ask.asked)
        rc = [v for _t, v in link.rc()]
        self.assertIn(1620, [v[1] for v in rc])                         # 30 % first
        self.assertIn(1680, [v[1] for v in rc])                         # then 45 %
        self.assertEqual(vc.RC_OVERRIDE, config.outputs.method)

    def test_check_mode(self):
        from robot.stand_wizard import StandTest
        link = ScriptedLink()
        config = config_for(sets.passthrough4())
        said = []
        ask = Script(['так', 'сс', 'так', 'вв', 'нн', 'вн', 'нв'])
        mapping = StandTest(link, config, ask, said.append, pulse_s=0.05, mapping=direct_mapping()).run()
        self.assertTrue(mapping.verified, said)
        self.assertEqual([(c.rc, c.moved_at) for c in mapping.channels], [(3, 0.45), (1, 0.45)])
        rc = [v for _t, v in link.rc()]
        self.assertIn({1: 1500, 2: 65535, 3: 1620, 4: 65535, 5: 65535, 6: 65535, 7: 65535, 8: 65535}, rc)
        self.assertIn({1: 1500, 2: 65535, 3: 1680, 4: 65535, 5: 65535, 6: 65535, 7: 65535, 8: 65535}, rc)
        self.assertIn({1: 1320, 2: 65535, 3: 1500, 4: 65535, 5: 65535, 6: 65535, 7: 65535, 8: 65535}, rc)  # left
        self.assertEqual(rc[-1][1], 1500)
        self.assertEqual(rc[-1][3], 1500)

    def test_check_mode_wrong_pattern_gives_advice(self):
        from robot.stand_wizard import StandTest
        link = ScriptedLink()
        said = []
        ask = Script(['так', 'нн', 'вв', 'вн', 'нв'])
        mapping = StandTest(link, config_for(sets.passthrough4()), ask, said.append, pulse_s=0.05,
                            mapping=direct_mapping()).run()
        self.assertIsNone(mapping)
        self.assertTrue(any(t.startswith('Порада:') and '--reverse 3' in t for t in said), said)

    def test_unclear_answer_is_asked_again(self):
        from robot.stand_wizard import StandTest
        ask = Script(['так', 'вперед', 'вв', 'нн', 'вн', 'нв'])
        said = []
        mapping = StandTest(ScriptedLink(), config_for(sets.passthrough4()), ask, said.append, pulse_s=0.05,
                            mapping=direct_mapping()).run()
        self.assertTrue(mapping.verified)
        self.assertTrue(any('Не зрозумів' in t for t in said))


class RobotSetupCheckTest(WatchdogTestCase):
    def test_manual_then_check_on_a_robot_with_an_esc_dead_band(self):
        """robot1-like: RCIN1Scaled / RCIN3Scaled to 1000..2000 outputs, ESCs start 100 us off 1500."""
        from tests.robot_helpers import start_robot
        from tools import robot_setup
        robot = start_robot('--outputs', 'passthrough', '--esc-deadband', '100',
                            '--param', 'SERVO1_FUNCTION=140', '--param', 'SERVO3_FUNCTION=142',
                            '--param', 'SERVO1_MIN=1000', '--param', 'SERVO1_MAX=2000',
                            '--param', 'SERVO3_MIN=1000', '--param', 'SERVO3_MAX=2000')
        self.addCleanup(robot.stop)
        folder = tempfile.mkdtemp()
        said = []
        answers = ['так', 'сс', 'так', 'вв', 'нн', 'вн', 'нв', 'ні']          # S6.8.3: no compensation
        base = ['udp_client', '127.0.0.1', str(robot.port), '--mapping-dir', folder, '--pulse', '0.3']
        code = robot_setup.main(base + ['--manual', 'direct', '--throttle', '3', '--steering', '1', '--check',
                                        '--amplitude', '15'], ask=lambda q: answers.pop(0), say=said.append)
        self.assertEqual(code, robot_setup.EXIT_OK, said)
        text = '\n'.join(said)
        self.assertIn('RC3 надіслано 1560 → вхід 1560 → вихід 3 1540', text)       # why robot1 showed 1540
        self.assertIn('мертва зона регулятора', text)
        self.assertIn('Перевірка пройдена', text)
        with open(os.path.join(folder, 'rc_mapping.json'), encoding='utf-8') as f:
            (entry,) = json.load(f).values()
        self.assertTrue(entry['verified'])
        self.assertEqual({c['rc']: c['moved_at'] for c in entry['channels']}, {3: 0.3, 1: 0.3})
        self.assertIsNone(robot.intervals.get('RC_CHANNELS'))                      # restored after
        said.clear()
        self.assertEqual(robot_setup.main(base + ['--show'], ask=input, say=said.append), robot_setup.EXIT_OK)
        self.assertTrue(any('колеса рушили при 30 %' in t for t in said), said)
        said.clear()
        answers = ['так', 'нн', 'вв', 'вн', 'нв']                                   # throttle backwards now
        self.assertEqual(robot_setup.main(base + ['--check'], ask=lambda q: answers.pop(0), say=said.append),
                         robot_setup.EXIT_NOT_DONE)
        self.assertTrue(any('--reverse 3' in t for t in said), said)

    def test_check_needs_a_mapping_and_amplitude_limits(self):
        from tests.robot_helpers import start_robot
        from tools import robot_setup
        robot = start_robot('--outputs', 'passthrough')
        self.addCleanup(robot.stop)
        said = []
        code = robot_setup.main(['udp_client', '127.0.0.1', str(robot.port), '--mapping-dir', tempfile.mkdtemp(),
                                 '--check'], ask=input, say=said.append)
        self.assertEqual(code, robot_setup.EXIT_NOT_DONE)
        self.assertTrue(any('--manual' in t for t in said), said)
        for amp in ('4', '61', 'x'):
            self.assertEqual(robot_setup.main(['udp_client', 'h', '1', '--amplitude', amp], ask=input,
                                              say=said.append), robot_setup.EXIT_SETUP)
        self.assertEqual(robot_setup.main(['udp_client', 'h', '1', '--check', '--show'], ask=input,
                                          say=said.append), robot_setup.EXIT_SETUP)


class TeleopCheckKeyTest(WatchdogTestCase):
    def test_s_key_checks_a_stored_mapping(self):
        from robot.rc_override import RcMappingStore
        from tools import teleop
        from tests.test_teleop_tool import ToolRig
        folder = tempfile.mkdtemp()
        config = config_for(sets.scaled2(mask=5))
        RcMappingStore(folder).save(config.key, direct_mapping())
        rig = ToolRig(self)
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--mapping-dir', folder, '--no-tailscale')),
                                 write=rig.write, joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        tool.link.send = lambda msg: True
        tool.stand_pulse_s = 0.05
        tool.stand_monitor = False                                    # no robot behind this link
        tool._on_vehicle_config(config)
        tool._stand_key()
        for answer in ('так', 'вв', 'нн', 'вн', 'нв', 'ні'):
            self.assertTrue(wait_for(lambda: tool._line is not None, 3), rig.text())
            for key in answer + '\r':
                tool._type(key)
            time.sleep(0.05)
        self.assertTrue(wait_for(lambda: tool._stand is None, 5), rig.text())
        self.assertTrue(tool.rc_store.load(config.key).verified)
        self.assertIn('Перевірка пройдена', rig.text())


class NoReceiverRcChannelsTest(WatchdogTestCase):
    def test_chancount_zero_still_gives_the_override_inputs(self):
        """S6.8.7: without a receiver (robot1) ArduPilot sends RC_CHANNELS with chancount 0 but the override values
        in the channels (SITL r1_fixed: chancount 0, chan1 1600, chan3 1500, chan2 0); 0 / 65535 = no value."""
        from robot import rc_monitor
        from tools.mavlink_v2 import mavlink

        class Link:
            def subscribe(self, event, fn):
                return lambda: None

            def target_ids(self):
                return 1, 1
        monitor = rc_monitor.RcMonitor(Link())
        chans = [1600, 0, 1500, 0, 1500, 1500, 65535] + [0] * 11
        msg = mavlink.MAVLink_rc_channels_message(0, 0, *chans, 255)
        msg._header = mavlink.MAVLink_header(msg.id, srcSystem=1, srcComponent=1)
        monitor._on_message(msg, 1.0)
        self.assertEqual(monitor.snapshot().rc_in, {1: 1600, 3: 1500, 5: 1500, 6: 1500})
        msg = mavlink.MAVLink_rc_channels_message(0, 2, 1400, 1450, *([0] * 16), 255)   # a receiver: chancount
        msg._header = mavlink.MAVLink_header(msg.id, srcSystem=1, srcComponent=1)
        monitor._on_message(msg, 2.0)
        self.assertEqual(monitor.snapshot().rc_in, {1: 1400, 2: 1450})
