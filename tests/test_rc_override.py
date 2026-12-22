"""S6.7.2: robot.rc_override — RC_CHANNELS_OVERRIDE control: mapping, mixing, packet, plan, teleop."""
import tempfile
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_robot_link import wait_for


def config_for(params, readable=True):
    from robot import vehicle_config as vc
    return vc.VehicleConfig('sysid1-test', 'ArduRover 4.7.3', params, (), vc.classify(params, readable))


class MappingTest(WatchdogTestCase):
    def test_pwm_scaling_reverse_and_bad_numbers(self):
        from robot.rc_override import ChannelMap
        ch = ChannelMap(1, 'left', 1100, 1500, 1900)
        self.assertEqual([ch.pwm(v) for v in (-1, -0.5, 0, 0.5, 1, 2, -3)], [1100, 1300, 1500, 1700, 1900, 1900, 1100])
        self.assertEqual([ch.pwm(v) for v in (float('nan'), float('inf'), None, 'x')], [1500] * 4)
        asym = ChannelMap(3, 'right', 1000, 1400, 2000, reverse=True)
        self.assertEqual([asym.pwm(v) for v in (1, 0.5, 0, -0.5, -1)], [1000, 1200, 1400, 1700, 2000])

    def test_tank_and_direct_mixing(self):
        from robot.rc_override import ChannelMap, RcMapping, mix
        tank = RcMapping('tank', (ChannelMap(1, 'left'), ChannelMap(3, 'left', reverse=True),
                                  ChannelMap(5, 'right'), ChannelMap(6, 'right'))).validate()
        self.assertEqual(mix(tank, 0.5, 0.0), {1: 1750, 3: 1250, 5: 1750, 6: 1750})
        self.assertEqual(mix(tank, 0.0, 0.5), {1: 1750, 3: 1250, 5: 1250, 6: 1250})      # turn right in place
        self.assertEqual(mix(tank, 1.0, 1.0), {1: 2000, 3: 1000, 5: 1500, 6: 1500})      # clipped, not scaled
        self.assertEqual(mix(tank, -1.0, 0.0), {1: 1000, 3: 2000, 5: 1000, 6: 1000})
        direct = RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900),
                                      ChannelMap(1, 'steering', 1100, 1500, 1900, reverse=True))).validate()
        self.assertEqual(mix(direct, 0.25, 0.5), {3: 1600, 1: 1300})
        self.assertTrue(direct.yaw_flips_backing)
        self.assertFalse(tank.yaw_flips_backing)

    def test_validation(self):
        from robot.rc_override import ChannelMap, RcMapping
        bad = [RcMapping('tank', (ChannelMap(1, 'left'),)),                                   # no right
               RcMapping('tank', (ChannelMap(1, 'left'), ChannelMap(1, 'right'))),            # twice
               RcMapping('direct', (ChannelMap(1, 'left'), ChannelMap(3, 'steering'))),       # role
               RcMapping('tank', (ChannelMap(1, 'left', 1500, 1400, 1900), ChannelMap(3, 'right'))),
               RcMapping('tank', (ChannelMap(19, 'left'), ChannelMap(3, 'right'))),
               RcMapping('skid', (ChannelMap(1, 'left'), ChannelMap(3, 'right')))]
        for mapping in bad:
            with self.subTest(mapping):
                with self.assertRaises(ValueError):
                    mapping.validate()

    def test_packet_leaves_other_channels_untouched(self):
        from robot.rc_override import override_fields, override_message
        fields = override_fields({1: 1600, 3: 1400, 5: 1500, 6: 1500, 10: 1700})
        self.assertEqual(fields[:8], [1600, 65535, 1400, 65535, 1500, 1500, 65535, 65535])   # RC7 / RC8 untouched
        self.assertEqual(fields[8:], [0, 1700] + [0] * 8)
        self.assertNotIn(0, fields[:8])                 # 0 on 1-8 would release a channel
        self.assertNotIn(65534, fields)                 # nor UINT16_MAX-1 on 9-18
        msg = override_message(1, 1, {1: 1600})
        self.assertEqual((msg.chan1_raw, msg.chan2_raw, msg.chan7_raw, msg.chan9_raw, msg.chan18_raw),
                         (1600, 65535, 65535, 0, 0))
        with self.assertRaises(ValueError):
            override_fields({1: 0})

    def test_guess_from_each_kind_of_robot(self):
        from robot import vehicle_config as vc
        from robot.rc_override import guess_mapping
        robot1 = vc.load_param_file(sets.ROBOT1_PARAM)
        cases = {
            'robot1': (robot1, [(1, 'left'), (3, 'left'), (5, 'right'), (6, 'right')], (1100, 1500, 1900)),
            'pass-through 2': (sets.passthrough2(), [(1, 'left'), (3, 'right')], (1100, 1500, 1900)),
            'pass-through 4': (sets.passthrough4(**{'RC5_MIN': 1000, 'RC5_MAX': 2000}),
                               [(1, 'left'), (3, 'left'), (5, 'right'), (6, 'right')], None),
            'scaled': (sets.scaled2(), [(1, 'left'), (3, 'right')], None),
            'RCPassThru': (sets.rcpassthru(), [(1, 'left'), (3, 'right')], None),
            'odd': (sets.stock(SERVO1_FUNCTION=51, SERVO2_FUNCTION=52, SERVO3_FUNCTION=53),
                    [(1, 'left'), (2, 'left'), (3, 'right')], None),
        }
        for name, (params, expected, pwm) in cases.items():
            with self.subTest(name):
                mapping = guess_mapping(vc.classify(params), params)
                self.assertEqual(mapping.mixing, 'tank')
                self.assertFalse(mapping.verified)
                self.assertEqual([(c.rc, c.role) for c in mapping.channels], expected)
                if pwm:
                    self.assertEqual({(c.pwm_min, c.pwm_trim, c.pwm_max) for c in mapping.channels}, {pwm})
        no_rc = sets.passthrough2()
        del no_rc['RC3_MIN']
        mapping = guess_mapping(vc.classify(no_rc), no_rc)
        self.assertEqual((mapping.channels[1].pwm_min, mapping.channels[1].pwm_max), (1000, 2000))  # default
        self.assertIsNone(guess_mapping(vc.classify(sets.nothing()), sets.nothing()))

    def test_store_round_trip_and_bad_entry(self):
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        folder = tempfile.mkdtemp()
        store = RcMappingStore(folder)
        mapping = RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900, True),
                                       ChannelMap(1, 'steering')), verified=True, source='stand_test')
        store.save('sysid1-abc', mapping)
        self.assertEqual(store.load('sysid1-abc'), mapping)
        self.assertIsNone(store.load('other'))
        with open(store.path, 'w', encoding='utf-8') as f:
            f.write('{"sysid1-abc": {"mixing": "tank", "channels": []}}')
        self.assertIsNone(store.load('sysid1-abc'))         # invalid: ignored (logged), never half-used


class PlanTest(WatchdogTestCase):
    def test_plan_for_each_kind_of_robot(self):
        from robot.rc_override import ChannelMap, RcMapping, choose_plan
        self.assertEqual(choose_plan('auto', None).method, 'wait')
        self.assertEqual(choose_plan('manual_control', None).method, 'manual_control')
        expect = {'classic skid': (sets.classic_skid(), 'manual_control'),
                  'classic steer': (sets.classic_steer(), 'manual_control'),
                  'mixed': (sets.mixed(), 'manual_control'),
                  'pass-through 2': (sets.passthrough2(), 'rc_override'),
                  'pass-through 4': (sets.passthrough4(), 'rc_override'),
                  'scaled': (sets.scaled2(mask=5), 'rc_override'),
                  'RCPassThru': (sets.rcpassthru(), 'rc_override'),
                  'needs arm': (sets.needs_arm(), 'rc_override'),
                  'nothing': (sets.nothing(), 'blocked')}
        for name, (params, method) in expect.items():
            with self.subTest(name):
                plan = choose_plan('auto', config_for(params))
                self.assertEqual(plan.method, method)
                if method == 'rc_override':
                    self.assertIn('потрібна перевірка на підставці', plan.note)
        generic = choose_plan('auto', config_for({}, readable=False))
        self.assertEqual(generic.method, 'manual_control')
        nothing = config_for(sets.nothing())
        self.assertIn('robot_setup', choose_plan('auto', nothing).why)
        verified = RcMapping('tank', (ChannelMap(2, 'left'), ChannelMap(4, 'right')), verified=True)
        self.assertEqual(choose_plan('auto', nothing, verified).mapping, verified)        # after the stand test
        unverified = RcMapping('tank', (ChannelMap(2, 'left'), ChannelMap(4, 'right')))     # source 'guess'
        self.assertEqual(choose_plan('auto', nothing, unverified).method, 'blocked')
        self.assertEqual(choose_plan('rc_override', nothing, unverified).mapping, unverified)
        self.assertEqual(choose_plan('rc_override', nothing).method, 'blocked')          # nothing to drive
        self.assertEqual(choose_plan('rc_override', config_for(sets.classic_skid())).method, 'blocked')
        self.assertEqual(choose_plan('manual_control', config_for(sets.passthrough2())).method, 'manual_control')


class TeleopRcTest(WatchdogTestCase):
    """Teleop with an rc_override plan: RC_CHANNELS_OVERRIDE instead of MANUAL_CONTROL."""

    def _teleop(self, mapping, **control):
        from robot import profiles
        from robot.rc_override import ControlPlan
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        control = StubControl(**control)
        journal = StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, control, TeleopSettings(control_rate_hz=25))
        teleop.set_plan(ControlPlan('rc_override', mapping, note='мапінг каналів RC: test'))
        teleop.start()
        self.addCleanup(teleop.close)
        return teleop, link, control, journal

    def _rc(self, link, since=0.0):
        return [m for m in link.manual(since) if m.get_type() == 'RC_CHANNELS_OVERRIDE']

    def test_sends_override_trim_until_arm_then_sticks(self):
        from robot.rc_override import ChannelMap, RcMapping
        mapping = RcMapping('tank', (ChannelMap(1, 'left', 1100, 1500, 1900), ChannelMap(3, 'right', 1100, 1500, 1900)))
        teleop, link, control, journal = self._teleop(mapping)
        self.assertTrue(wait_for(lambda: len(self._rc(link)) >= 3, 2))
        self.assertFalse([m for m in link.manual() if m.get_type() == 'MANUAL_CONTROL'])
        msg = self._rc(link)[-1]
        self.assertEqual((msg.chan1_raw, msg.chan3_raw, msg.chan2_raw, msg.chan7_raw, msg.chan8_raw),
                         (1500, 1500, 65535, 65535, 65535))
        self.assertIn('мапінг каналів RC: test', journal.texts())
        control.set(throttle=0.5, steering=0.25)
        time.sleep(0.2)
        msg = self._rc(link)[-1]
        self.assertEqual((msg.chan1_raw, msg.chan3_raw), (1800, 1600))     # left = t + s, right = t - s
        status = teleop.status()
        self.assertEqual(status.control_method, 'rc_override')
        self.assertEqual(status.last_rc, {1: 1800, 3: 1600})

    def test_reconnect_sends_trim_until_the_robot_is_confirmed(self):
        from robot.rc_override import ChannelMap, ControlPlan, RcMapping
        mapping = RcMapping('tank', (ChannelMap(1, 'left', 1100, 1500, 1900), ChannelMap(3, 'right', 1100, 1500, 1900)))
        teleop, link, control, journal = self._teleop(mapping)
        control.set(throttle=0.5, steering=0.0)
        self.assertTrue(wait_for(lambda: self._rc(link) and self._rc(link)[-1].chan1_raw == 1700, 1))
        teleop.reconfirm()                                # a new connection: maybe another robot
        self.assertTrue(wait_for(lambda: self._rc(link)[-1].chan1_raw == 1500, 1))
        t = time.perf_counter()
        time.sleep(0.2)
        self.assertTrue(all(m.chan1_raw == 1500 for m in self._rc(link, t)))
        self.assertEqual(teleop.status().not_sending or teleop.status().last_rc, {1: 1500, 3: 1500})
        control.request('arm')
        self.assertTrue(wait_for(lambda: any('читаю конфігурацію робота' in x for x in journal.texts()), 1))
        # the same robot, the same mapping: the sticks again, no new ARM needed
        teleop.set_plan(ControlPlan('rc_override', mapping, note='мапінг каналів RC: test'))
        self.assertTrue(wait_for(lambda: self._rc(link)[-1].chan1_raw == 1700, 1))
        # another mapping: trim until the next ARM
        teleop.reconfirm()
        other = RcMapping('tank', (ChannelMap(2, 'left'), ChannelMap(4, 'right')))
        teleop.set_plan(ControlPlan('rc_override', other))
        time.sleep(0.2)
        self.assertEqual((self._rc(link)[-1].chan2_raw, self._rc(link)[-1].chan4_raw), (1500, 1500))

    def test_neutral_after_disarm_reverse_and_close_trim(self):
        from robot.control_input import STOP
        from robot.rc_override import ChannelMap, RcMapping
        mapping = RcMapping('tank', (ChannelMap(1, 'left'), ChannelMap(3, 'right')))
        teleop, link, control, journal = self._teleop(mapping)
        control.set(throttle=0.5, steering=0.5, reverse=True)
        time.sleep(0.2)
        msg = self._rc(link)[-1]
        # reverse: throttle inverted, the tank yaw stays clockwise for steering right (camera rule)
        self.assertEqual((msg.chan1_raw, msg.chan3_raw), (1500, 1000))
        control.request(STOP)
        self.assertTrue(wait_for(lambda: (self._rc(link)[-1].chan1_raw, self._rc(link)[-1].chan3_raw) == (1500, 1500),
                                 1))
        t = time.perf_counter()
        time.sleep(0.2)
        self.assertTrue(all((m.chan1_raw, m.chan3_raw) == (1500, 1500) for m in self._rc(link, t)))  # trim held
        control.set(throttle=0.0, steering=0.0, reverse=False)
        t = time.perf_counter()
        teleop.close()
        burst = self._rc(link, t)
        self.assertGreaterEqual(len(burst), 3)
        self.assertTrue(all((m.chan1_raw, m.chan3_raw, m.chan2_raw) == (1500, 1500, 65535) for m in burst))

    def test_wait_and_blocked_plans_send_nothing_and_refuse_arm(self):
        from robot import profiles
        from robot.rc_override import ControlPlan
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        control, journal = StubControl(), StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, control, TeleopSettings())
        teleop.set_plan(ControlPlan('blocked', why='спосіб керування невідомий'))
        teleop.start()
        self.addCleanup(teleop.close)
        time.sleep(0.2)
        self.assertEqual(link.manual(), [])
        self.assertEqual(teleop.status().not_sending, 'спосіб керування невідомий')
        control.request('arm')
        self.assertTrue(wait_for(lambda: any('Арм відхилено: спосіб керування невідомий' in t
                                             for t in journal.texts()), 1))
        self.assertEqual(link.cmds(), [])
        teleop.close()
        self.assertEqual(link.manual(), [])                 # no neutral burst either: nothing was ever sent

    def test_link_drops_old_overrides(self):
        from robot.link import DROPPABLE
        self.assertIn('RC_CHANNELS_OVERRIDE', DROPPABLE)


class ArmRuleTest(WatchdogTestCase):
    """S6.7.3: pass-through outputs follow the override while DISARMED (SITL 4.7.3, ARMING_REQUIRE 1): the ARM is
    a software gate unless the safety switch can block the outputs while disarmed."""

    def test_rule_per_robot(self):
        from robot.rc_override import arm_rule, choose_plan
        cases = {'pass-through 2': (sets.passthrough2(), 'software'),
                 'pass-through 4': (sets.passthrough4(), 'software'),
                 'scaled': (sets.scaled2(mask=5), 'software'), 'RCPassThru': (sets.rcpassthru(), 'software'),
                 'needs arm': (sets.needs_arm(), 'autopilot'),
                 'safety at boot': (sets.passthrough2(BRD_SAFETY_DEFLT=1), 'autopilot'),
                 'classic': (sets.classic_skid(), 'autopilot'), 'mixed': (sets.mixed(), 'autopilot')}
        for name, (params, rule) in cases.items():
            with self.subTest(name):
                config = config_for(params)
                self.assertEqual(arm_rule(config)[0], rule)
                self.assertEqual(choose_plan('auto', config).arm, rule if choose_plan('auto', config).method ==
                                 'rc_override' else 'autopilot')
        self.assertEqual(arm_rule(config_for({}, readable=False))[0], 'autopilot')
        self.assertIn('safety', arm_rule(config_for(sets.needs_arm()))[1])


class SoftwareArmTest(WatchdogTestCase):
    def _teleop(self, plan, settings=None):
        from robot import profiles
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        control, journal = StubControl(), StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, control, settings or TeleopSettings())
        teleop.set_plan(plan)
        teleop.start()
        self.addCleanup(teleop.close)
        return teleop, link, control, journal

    def _rc(self, link, since=0.0):
        return [m for m in link.manual(since) if m.get_type() == 'RC_CHANNELS_OVERRIDE']

    def test_software_gate(self):
        from robot.control_input import STOP
        from robot.rc_override import ChannelMap, ControlPlan, RcMapping
        mapping = RcMapping('tank', (ChannelMap(1, 'left'), ChannelMap(3, 'right')))
        teleop, link, control, journal = self._teleop(ControlPlan('rc_override', mapping, arm='software'))
        self.assertFalse(teleop.status().software_armed)          # S10 U10: connected is not armed
        control.request(STOP)                                    # start disarmed: trim only
        control.set(throttle=0.4)
        time.sleep(0.2)
        self.assertEqual({(m.chan1_raw, m.chan3_raw) for m in self._rc(link)[-3:]}, {(1500, 1500)})
        control.set(throttle=0.0)
        control.request('arm')
        self.assertTrue(wait_for(lambda: 'керування дозволено (програмний ARM)' in journal.texts(), 1), journal.texts())
        control.set(throttle=0.4)
        self.assertTrue(wait_for(
            lambda: (self._rc(link)[-1].chan1_raw, self._rc(link)[-1].chan3_raw) == (1700, 1700), 1))
        self.assertEqual(link.cmds(), [])                         # the autopilot is never armed nor set to MANUAL
        self.assertEqual(teleop.status().last_command, 'ARM (програмний)')
        self.assertTrue(teleop.status().software_armed)
        control.request('disarm')
        self.assertTrue(wait_for(lambda: (self._rc(link)[-1].chan1_raw, self._rc(link)[-1].chan3_raw) == (1500, 1500),
                                 0.5))
        self.assertTrue(wait_for(lambda: any('програмний DISARM' in t for t in journal.texts()), 1))
        self.assertFalse(teleop.status().software_armed)
        t = time.perf_counter()
        time.sleep(0.3)
        self.assertEqual({(m.chan1_raw, m.chan3_raw) for m in self._rc(link, t)}, {(1500, 1500)})   # trim held
        self.assertEqual(link.cmds(), [])

    def test_software_disarm_also_stops_an_armed_autopilot(self):
        # armed by someone else (Mission Planner): our DISARM is still the stop, sent with the force magic
        from robot.rc_override import ChannelMap, ControlPlan, RcMapping
        mapping = RcMapping('tank', (ChannelMap(1, 'left'), ChannelMap(3, 'right')))
        teleop, link, control, journal = self._teleop(ControlPlan('rc_override', mapping, arm='software'))
        link.armed = True
        control.request('disarm')
        self.assertTrue(wait_for(lambda: link.cmds(link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM), 1))
        self.assertEqual(link.cmds(link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM)[0][1][:2], (0, 21196))

    def test_force_arm_lists_the_bypassed_prearm_problems(self):
        from robot.rc_override import ControlPlan
        from robot.settings import TeleopSettings
        teleop, link, control, journal = self._teleop(ControlPlan('manual_control'), TeleopSettings(arm_force=True))
        for fn in link.listeners.get('statustext', []):
            fn(2, 'Arm: 3D Accel calibration needed', (1, 1))
            fn(2, 'PreArm: Battery 1 unhealthy', (1, 1))
            fn(6, 'EKF3 IMU0 is using GPS', (1, 1))
        control.request('arm')
        self.assertTrue(wait_for(lambda: link.cmds(link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM), 1))
        self.assertEqual(link.cmds(link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM)[0][1][:2], (1, 21196))
        warning = [t for t in journal.texts() if t.startswith('Примусовий ARM')]
        self.assertEqual(len(warning), 1)
        self.assertIn('3D Accel calibration needed', warning[0])
        self.assertIn('Battery 1 unhealthy', warning[0])
        self.assertNotIn('EKF3', warning[0])

    def test_force_arm_off_by_default(self):
        from robot.rc_override import ControlPlan
        from robot.settings import TeleopSettings
        self.assertFalse(TeleopSettings().arm_force)
        teleop, link, control, journal = self._teleop(ControlPlan('manual_control'))
        control.request('arm')
        self.assertTrue(wait_for(lambda: link.cmds(link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM), 1))
        self.assertEqual(link.cmds(link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM)[0][1], (1,))
