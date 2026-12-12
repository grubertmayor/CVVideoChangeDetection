"""S6.8.3: ESC dead band compensation per RC channel (rc_override): the first millimetres of stick turn wheels."""
import tempfile

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_rc_override import config_for
from tests.test_stand_test import Script, ScriptedLink


class DeadbandMathTest(WatchdogTestCase):
    def test_channel(self):
        from robot.rc_override import ChannelMap
        ch = ChannelMap(3, 'throttle', 1100, 1500, 1900, deadband=0.25)
        self.assertEqual([ch.pwm(v) for v in (0, 0.001, 0.1, 0.5, 1, -0.001, -0.5, -1)],
                         [1500, 1600, 1630, 1750, 1900, 1400, 1250, 1100])
        self.assertEqual([ch.pwm(v) for v in (float('nan'), None, 'x', -0.0)], [1500] * 4)     # still trim
        rev = ChannelMap(3, 'throttle', 1100, 1500, 1900, reverse=True, deadband=0.25)
        self.assertEqual([rev.pwm(v) for v in (0.5, -0.5, 0)], [1250, 1750, 1500])
        asym = ChannelMap(1, 'steering', 1000, 1400, 2000, deadband=0.5)
        self.assertEqual([asym.pwm(v) for v in (0.01, -0.01, 1, -1)], [1703, 1198, 2000, 1000])
        off = ChannelMap(3, 'throttle', 1100, 1500, 1900)
        self.assertEqual([off.pwm(v) for v in (0.001, 0.5)], [1500, 1700])                    # 0 = off as before

    def test_tank_applies_it_after_the_mix(self):
        from robot.rc_override import ChannelMap, RcMapping, mix
        tank = RcMapping('tank', (ChannelMap(1, 'left', 1100, 1500, 1900, deadband=0.2),
                                  ChannelMap(5, 'right', 1100, 1500, 1900, deadband=0.2))).validate()
        self.assertEqual(mix(tank, 0.5, 0.5), {1: 1900, 5: 1500})              # right = 0 -> trim exactly
        self.assertEqual(mix(tank, 0.1, 0.0), {1: 1612, 5: 1612})
        self.assertEqual(mix(tank, 0.0, 0.1), {1: 1612, 5: 1388})              # turning in place starts at once
        self.assertEqual(mix(tank, 0.0, 0.0), {1: 1500, 5: 1500})

    def test_validation_and_json(self):
        from robot.rc_override import ChannelMap, RcMapping
        for bad in (-0.1, 0.51, float('nan')):
            with self.subTest(bad), self.assertRaises(ValueError):
                RcMapping('direct', (ChannelMap(3, 'throttle', deadband=bad), ChannelMap(1, 'steering'))).validate()
        m = RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900, deadband=0.25),
                                 ChannelMap(1, 'steering', 1100, 1500, 1900)), source='user').validate()
        self.assertEqual(RcMapping.from_json(m.to_json()), m)
        old = m.to_json()
        for c in old['channels']:
            del c['deadband']                                           # a file saved before S6.8.3
        self.assertEqual({c.deadband for c in RcMapping.from_json(old).channels}, {0.0})
        self.assertEqual(m.deadband_text(), 'мертва зона RC3 25 %')
        self.assertIn('мертва зона 25 %', m.details()[0])

    def test_manual_mapping_deadband(self):
        from robot.rc_override import manual_mapping
        p = sets.passthrough4()
        m, _ = manual_mapping('direct', {'throttle': [3], 'steering': [1]}, deadband=0.25, params=p)
        self.assertEqual([c.deadband for c in m.channels], [0.25, 0.25])
        m, _ = manual_mapping('direct', {'throttle': [3], 'steering': [1]}, deadband={3: 0.3}, params=p)
        self.assertEqual([c.deadband for c in m.channels], [0.3, 0.0])
        for bad in ({5: 0.2}, 0.6, {3: -0.1}):
            with self.subTest(bad), self.assertRaises(ValueError):
                manual_mapping('direct', {'throttle': [3], 'steering': [1]}, deadband=bad, params=p)


class DeadbandCliTest(WatchdogTestCase):
    def test_parse(self):
        from tools import robot_setup
        base = ['udp_client', 'h', '1', '--manual', 'direct', '--throttle', '3', '--steering', '1']
        self.assertEqual(robot_setup.parse_args(base + ['--deadband', '0.25']).deadband_spec, 0.25)
        self.assertEqual(robot_setup.parse_args(base + ['--deadband', '3:0.25', '--deadband', '1:0.1']).deadband_spec,
                         {3: 0.25, 1: 0.1})
        self.assertEqual(robot_setup.parse_args(base).deadband_spec, None)
        for bad in (['--deadband', '0.6'], ['--deadband', 'x'], ['--deadband', '5:0.2'],
                    ['--deadband', '0.2', '--deadband', '3:0.1']):
            with self.subTest(bad):
                self.assertEqual(robot_setup.main(base + bad, ask=input, say=lambda t: None), robot_setup.EXIT_SETUP)
        self.assertEqual(robot_setup.main(['udp_client', 'h', '1', '--deadband', '0.2'], ask=input,
                                          say=lambda t: None), robot_setup.EXIT_SETUP)      # needs --manual


class DeadbandOfferTest(WatchdogTestCase):
    def test_after_the_check_the_measured_dead_band_is_offered(self):
        from robot.stand_wizard import StandTest
        from tests.test_stand_check import direct_mapping
        said = []
        ask = Script(['так', 'вв', 'нн', 'вн', 'нв', 'так'])
        mapping = StandTest(ScriptedLink(), config_for(sets.passthrough4()), ask, said.append, pulse_s=0.05,
                            mapping=direct_mapping(), offer_deadband=True).run()
        self.assertTrue(mapping.verified)
        self.assertEqual([(c.rc, c.deadband) for c in mapping.channels], [(3, 0.25), (1, 0.25)])
        self.assertTrue(any('25 %' in q for q in ask.asked), ask.asked)
        ask = Script(['так', 'вв', 'нн', 'вн', 'нв', 'ні'])
        mapping = StandTest(ScriptedLink(), config_for(sets.passthrough4()), ask, said.append, pulse_s=0.05,
                            mapping=direct_mapping(), offer_deadband=True).run()
        self.assertEqual({c.deadband for c in mapping.channels}, {0.0})


class TeleopDeadbandTest(WatchdogTestCase):
    def test_status_and_journal_show_it_and_the_pwm_is_compensated(self):
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        from tools import teleop
        from tests.test_robot_link import wait_for
        from tests.test_teleop_tool import ToolRig
        folder = tempfile.mkdtemp()
        config = config_for(sets.scaled2(mask=5))
        mapping = RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900, deadband=0.25),
                                       ChannelMap(1, 'steering', 1100, 1500, 1900)), verified=True, source='user')
        RcMappingStore(folder).save(config.key, mapping)
        rig = ToolRig(self)
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--mapping-dir', folder, '--no-tailscale')),
                                 write=rig.write, joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        tool._on_vehicle_config(config)
        self.assertTrue(wait_for(lambda: tool.teleop._plan_now().mapping == mapping, 2))
        self.assertIn('мертва зона RC3 25 %', tool.teleop._plan_now().note)
        self.assertTrue(any('мертва зона RC3 25 %' in line for line in tool.status_lines()), tool.status_lines())

    def test_offer_is_capped_at_the_maximum(self):
        from robot.stand_wizard import StandTest
        from tests.test_stand_check import direct_mapping
        ask = Script(['так', 'сс', 'так', 'сс', 'так', 'вв', 'нн', 'вн', 'нв', 'так'])
        mapping = StandTest(ScriptedLink(), config_for(sets.passthrough4()), ask, lambda t: None, pulse_s=0.05,
                            mapping=direct_mapping(), offer_deadband=True).run()
        self.assertEqual([(c.rc, c.moved_at, c.deadband) for c in mapping.channels], [(3, 0.6, 0.5), (1, 0.6, 0.5)])
        mapping.validate()
