"""S8.4: user functions from teleop: robot.aux_functions.AuxSender and its place in Teleop's send loop."""
import dataclasses
import time

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for
from tests.test_teleop import Base, StubJournal, StubLink


def outputs(**extra):
    from robot.aux_outputs import parse_output
    out = {'лампа': parse_output('лампа', ['rc', '9', '1100', '1900']),
           'сирена': parse_output('сирена', ['relay', '0']),
           'прожектор': parse_output('прожектор', ['servo', '10', '1000', '2000'], kind='analog'),
           'захват': parse_output('захват', ['servo', '11', '1000', '2000'], stop_off=True)}
    out.update(extra)
    return out


def control(**values):
    import types
    kinds = {'лампа': 'toggle', 'сирена': 'hold', 'прожектор': 'analog', 'захват': 'toggle', 'режим': 'levels'}
    return types.SimpleNamespace(aux_values=values, aux_kinds={k: kinds.get(k, 'toggle') for k in values})


class SenderBase(WatchdogTestCase):
    def setUp(self):
        from robot.aux_functions import AuxSender
        self.link = StubLink()
        self.journal = StubJournal()
        self.aux = AuxSender(self.link, self.journal, robot='robot2').start()
        self.addCleanup(self.aux.close)

    def relay_cmds(self):
        from robot.aux_outputs import MAV_CMD_DO_SET_RELAY
        return [p[:2] for p in (p for _c, p in self.link.cmds(MAV_CMD_DO_SET_RELAY))]

    def servo_cmds(self, out=None):
        from robot.aux_outputs import MAV_CMD_DO_SET_SERVO
        return [p[:2] for _c, p in self.link.cmds(MAV_CMD_DO_SET_SERVO) if out is None or p[0] == out]

    def texts(self):
        return [text for _level, text, _source in self.journal.of('add')]


class SendTest(SenderBase):
    def test_nothing_until_a_control_moves_then_on_change_only(self):
        self.aux.set_robot('k1', outputs())
        self.assertEqual(self.aux.update(control(лампа=0.0, сирена=0.0), armed=False), {})
        time.sleep(0.2)
        self.assertEqual(self.link.cmds(), [])                          # connecting changes nothing on the robot
        self.assertEqual(self.aux.update(control(лампа=1.0, сирена=0.0), armed=False), {9: 1900})
        self.assertEqual(self.aux.update(control(лампа=1.0, сирена=0.0), armed=False), {9: 1900})   # every tick
        self.aux.update(control(лампа=1.0, сирена=1.0), armed=False)
        self.assertTrue(wait_for(lambda: self.relay_cmds() == [(0, 1)], 1))
        for _ in range(5):
            self.aux.update(control(лампа=1.0, сирена=1.0), armed=False)
        time.sleep(0.2)
        self.assertEqual(self.relay_cmds(), [(0, 1)])                    # on a change only
        self.aux.update(control(лампа=1.0, сирена=0.0), armed=False)
        self.assertTrue(wait_for(lambda: self.relay_cmds() == [(0, 1), (0, 0)], 1))
        self.assertTrue(wait_for(lambda: any('Функція сирена: relay 0 → 0: ACCEPTED' in t for t in self.texts()), 1))
        self.assertEqual(self.aux.status_text(), 'захват ? (не перевірено) · лампа ON (не перевірено) · '
                                                 'прожектор ? (не перевірено) · сирена off (не перевірено)')
        self.assertEqual(self.aux.summary(), (4, 4))

    def test_analog_is_rate_limited(self):
        self.aux.set_robot('k1', outputs())
        self.aux.update(control(прожектор=0.0), armed=True)
        t0 = time.perf_counter()
        n = 0
        while time.perf_counter() - t0 < 1.0:                             # a slider swept at 25 Hz for 1 s
            n += 1
            self.aux.update(control(прожектор=min(1.0, n / 25)), armed=True)
            time.sleep(0.04)
        self.aux.update(control(прожектор=1.0), armed=True)               # a busy PC does not get 25 turns into the second
        time.sleep(0.2)
        sent = self.servo_cmds(10)
        self.assertTrue(5 <= len(sent) <= 12, sent)                       # 10 Hz at most, not 25
        self.assertEqual(sent[-1][1], 2000)

    def test_failed_and_timeout_are_journaled_and_shown(self):
        from robot.aux_outputs import MAV_CMD_DO_SET_RELAY
        self.link.results[MAV_CMD_DO_SET_RELAY] = [self.link.mavlink.MAV_RESULT_FAILED, None]
        self.aux.set_robot('k1', outputs())
        self.aux.update(control(сирена=0.0), armed=True)
        self.aux.update(control(сирена=1.0), armed=True)
        self.assertTrue(wait_for(lambda: 'сирена on' in self.aux.status_text().lower()
                                 or '(FAILED)' in self.aux.status_text(), 1))
        self.assertTrue(wait_for(lambda: any('relay 0 → 1: FAILED — робот не підтвердив' in t for t in self.texts()),
                                 1))
        self.aux.update(control(сирена=0.0), armed=True)
        self.assertTrue(wait_for(lambda: '(TIMEOUT)' in self.aux.status_text(), 1))

    def test_when_disarmed_and_kind_mismatch(self):
        from robot.aux_outputs import parse_output
        self.aux.set_robot('k1', outputs(мотор=parse_output('мотор', ['rc', '10', '1100', '1900'],
                                                            when_disarmed=False)))
        self.aux.update(control(мотор=0.0), armed=False)
        self.assertEqual(self.aux.update(control(мотор=1.0), armed=False), {})
        self.assertEqual(self.aux.update(control(мотор=1.0), armed=True), {10: 1900})
        self.aux.update(control(сирена=0.0, прожектор=0.0), armed=True)
        import types
        c = types.SimpleNamespace(aux_values={'сирена': 0.5}, aux_kinds={'сирена': 'analog'})
        self.aux.update(c, armed=True)
        time.sleep(0.2)
        self.assertEqual(self.relay_cmds(), [])
        self.assertTrue(any('Функція сирена:' in t and 'не надсилаю' in t for t in self.texts()))

    def test_control_not_configured_on_this_robot_is_noted_once(self):
        self.aux.update(control(гудок=1.0), armed=True)             # this robot's functions not read yet: no note
        self.assertEqual(self.texts(), [])
        self.aux.set_robot('k1', {})
        for _ in range(3):
            self.aux.update(control(гудок=1.0), armed=True)
        notes = [t for t in self.texts() if 'гудок' in t]
        self.assertEqual(len(notes), 1)
        self.assertIn('не налаштовано на цьому роботі', notes[0])
        self.assertIn('pixi run robot_aux robot2 add гудок', notes[0])


class StopAndReconnectTest(SenderBase):
    def test_stop_keeps_states_except_stop_off(self):
        self.aux.set_robot('k1', outputs())
        self.aux.update(control(лампа=0.0, захват=0.0), armed=True)
        self.aux.update(control(лампа=1.0, захват=1.0), armed=True)
        self.assertTrue(wait_for(lambda: self.servo_cmds(11) == [(11, 2000)], 1))
        self.aux.stop()
        self.assertEqual(self.aux.update(control(лампа=1.0, захват=1.0), armed=False), {9: 1900})   # lamp kept
        self.assertTrue(wait_for(lambda: self.servo_cmds(11) == [(11, 2000), (11, 1000)], 1))
        for _ in range(3):
            self.aux.update(control(лампа=1.0, захват=1.0), armed=True)
        time.sleep(0.2)
        self.assertEqual(self.servo_cmds(11), [(11, 2000), (11, 1000)])   # off until its control moves
        self.aux.update(control(лампа=1.0, захват=0.0), armed=True)
        self.aux.update(control(лампа=1.0, захват=1.0), armed=True)
        self.assertTrue(wait_for(lambda: self.servo_cmds(11)[-1] == (11, 2000), 1))
        self.assertTrue(any('СТОП / DISARM: вимкнено захват' in t for t in self.texts()))

    def test_reconnect_resends_for_the_same_robot_only(self):
        self.aux.set_robot('k1', outputs())
        self.aux.update(control(сирена=0.0), armed=True)
        self.aux.update(control(сирена=1.0), armed=True)
        self.assertTrue(wait_for(lambda: self.relay_cmds() == [(0, 1)], 1))
        self.aux.set_robot('k1', outputs())                              # the same robot after a reconnect
        self.aux.update(control(сирена=1.0), armed=True)
        self.assertTrue(wait_for(lambda: self.relay_cmds() == [(0, 1), (0, 1)], 1))
        self.assertTrue(any('стани функцій надіслано знову (сирена)' in t for t in self.texts()))
        self.aux.set_robot('k2', outputs())                              # another robot: nothing until a change
        self.aux.update(control(сирена=1.0), armed=True)
        time.sleep(0.2)
        self.assertEqual(len(self.relay_cmds()), 2)
        self.assertEqual(self.aux.update(control(лампа=1.0, сирена=1.0), armed=True), {})

    def test_joystick_lost_keeps_the_last_state_and_startup(self):
        from robot.aux_outputs import parse_output
        self.aux.set_robot('k1', outputs(фара=parse_output('фара', ['rc', '11', '1100', '1900'], startup=1.0)))
        self.assertEqual(self.aux.update(control(лампа=0.0), armed=False), {11: 1900})    # startup: sent at once
        self.aux.update(control(лампа=1.0), armed=False)
        self.assertEqual(self.aux.update(control(), armed=False), {9: 1900, 11: 1900})     # joystick gone
        self.aux.set('фара', 0.0, 'Екран')
        self.assertEqual(self.aux.update(control(лампа=1.0), armed=False), {9: 1900, 11: 1100})
        self.assertTrue(any('Екран → фара off' in t for t in self.texts()))


class TeleopAuxTest(Base):
    def test_manual_control_robot_gets_an_override_of_the_aux_channels_only(self):
        from robot import profiles
        from robot.rc_override import override_fields
        from tests.test_teleop import StubControl
        ctl = StubControl(aux_values={'лампа': 0.0}, aux_kinds={'лампа': 'toggle'})
        self.rig(profiles.ARDUPILOT_ROVER, control=ctl)
        self.teleop.aux.set_robot('k1', outputs())
        time.sleep(0.15)                                  # a tick reads the control first
        ctl.set(aux_values={'лампа': 1.0})

        def overrides():
            return [m for _t, m in self.link.sent if m.get_type() == 'RC_CHANNELS_OVERRIDE']
        self.assertTrue(wait_for(lambda: overrides(), 1))
        msg = overrides()[-1]
        self.assertEqual([getattr(msg, 'chan{}_raw'.format(i)) for i in range(1, 19)], override_fields({9: 1900}))
        self.assertTrue(any(m.get_type() == 'MANUAL_CONTROL' for _t, m in self.link.sent))
        self.assertIn('лампа ON', self.teleop.status().aux)

    def test_rc_override_robot_sends_aux_with_the_drive_channels_also_disarmed(self):
        from robot.rc_override import ChannelMap, ControlPlan, RcMapping, TANK
        from tests.test_teleop import StubControl
        ctl = StubControl(aux_values={'лампа': 0.0}, aux_kinds={'лампа': 'toggle'})
        self.rig(control=ctl)
        mapping = RcMapping(TANK, (ChannelMap(1, 'left'), ChannelMap(3, 'right')), source='manual')
        self.teleop.set_plan(ControlPlan('rc_override', mapping, arm='software'))
        self.teleop.aux.set_robot('k1', outputs())
        time.sleep(0.15)                                  # a tick reads the control first
        ctl.set(aux_values={'лампа': 1.0})
        def rc9():
            msgs = [m for _t, m in self.link.sent if m.get_type() == 'RC_CHANNELS_OVERRIDE']
            return msgs[-1].chan9_raw if msgs else None
        self.assertTrue(wait_for(lambda: rc9() == 1900, 1))
        self.assertEqual(sorted(self.teleop.status().last_rc), [1, 3])    # review: last_rc = the drive channels only
        ctl.request('stop')
        time.sleep(0.2)
        self.assertEqual(rc9(), 1900)                                       # STOP keeps the lamp

    def test_aux_channel_on_a_drive_channel_is_dropped(self):
        from robot.aux_outputs import parse_output
        from robot.rc_override import ChannelMap, ControlPlan, RcMapping, TANK
        from tests.test_teleop import StubControl
        ctl = StubControl(aux_values={'x': 0.0}, aux_kinds={'x': 'toggle'})
        self.rig(control=ctl)
        mapping = RcMapping(TANK, (ChannelMap(1, 'left'), ChannelMap(3, 'right')), source='manual')
        self.teleop.set_plan(ControlPlan('rc_override', mapping, arm='software'))
        self.teleop.aux.set_robot('k1', {'x': parse_output('x', ['rc', '3', '1100', '1900'])})
        time.sleep(0.15)
        ctl.set(aux_values={'x': 1.0})
        time.sleep(0.3)
        self.assertEqual(self.teleop.status().last_rc.get(3), 1500)
        self.assertTrue(any('RC3' in c[1] and 'керування' in c[1] for c in self.journal.of('add')))


class GuessExcludesAuxTest(WatchdogTestCase):
    def test_guess_leaves_out_aux_channels(self):
        from robot import vehicle_config as vc
        from robot.rc_override import choose_plan
        from robot.rc_override import guess_mapping
        params = {'SERVO1_FUNCTION': 51, 'SERVO3_FUNCTION': 53, 'SERVO9_FUNCTION': 59}
        config = vc.VehicleConfig('k', 'ArduPilot', params, (), vc.classify(params))
        # the outputs-only guess (no parameters candidate)
        self.assertEqual([c.rc for c in guess_mapping(config.outputs, params).channels], [1, 3, 9])
        self.assertEqual([c.rc for c in guess_mapping(config.outputs, params, {9}).channels], [1, 3])
        # S9.3: the guess is the parameters' best candidate; an aux channel never drives a wheel there either
        params = {'SERVO1_FUNCTION': 51, 'SERVO3_FUNCTION': 59, 'SERVO9_FUNCTION': 53, 'RCMAP_THROTTLE': 9}
        config = vc.VehicleConfig('k', 'ArduPilot', params, (), vc.classify(params))
        self.assertEqual([c.rc for c in choose_plan('auto', config).mapping.channels], [9, 1])
        plan = choose_plan('auto', config, aux_rc={9})
        self.assertNotIn(9, [c.rc for c in plan.mapping.channels])


class ToolAuxTest(WatchdogTestCase):
    def test_status_readiness_and_journal_of_the_functions(self):
        import shutil
        import tempfile
        from robot.aux_outputs import AuxOutputStore
        from robot.rc_override import RcMappingStore
        from tests import robot_param_sets as sets
        from tests.test_unverified_arm import ToolTest, config_for, direct
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        config = config_for(sets.scaled2(mask=5))
        RcMappingStore(folder).save(config.key, direct())
        store = AuxOutputStore(folder)
        for name, output in outputs().items():
            store.save(config.key, output)
        store.save(config.key, dataclasses.replace(outputs()['лампа'], verified=True))
        tool, rig = ToolTest.tool(self, folder)
        tool._on_vehicle_config(config)
        self.assertIn('захват ? (не перевірено) · лампа ? · прожектор ?', tool.status_lines()[2])
        lines = [str(x) for x in tool.show_readiness()]
        self.assertIn('додаткові функції: 4 налаштовано, 3 не перевірено', '\n'.join(lines))
        journal = [e.text for e in tool.journal.entries()]
        self.assertTrue(any(t.startswith('Додаткові функції: захват → ') and 'не перевірено: захват, прожектор, '
                            'сирена' in t for t in journal), journal)


class LinkLossTextTest(WatchdogTestCase):
    """S8.5: per output type, from the parameters; never a claim that the program turns it off."""

    def test_each_type(self):
        from robot.aux_outputs import link_loss
        o = outputs()
        self.assertEqual(link_loss(o['лампа'], {'RC_OVERRIDE_TIME': 3.0}, receiver=False),
                         ('hold', 'через 3 с (RC_OVERRIDE_TIME) без приймача тримає останній стан'))
        self.assertEqual(link_loss(o['лампа'], {}, receiver=True)[0], 'receiver')
        self.assertIn('з приймачем — стан його перемикача, без приймача — останній стан', link_loss(o['лампа'])[1])
        self.assertEqual(link_loss(o['лампа'], {'RC_OVERRIDE_TIME': -1})[0], 'hold')
        self.assertEqual(link_loss(o['сирена'])[0], 'hold')
        self.assertEqual(link_loss(o['прожектор'])[0], 'hold')
        from robot.aux_outputs import parse_output
        self.assertEqual(link_loss(parse_output('x', ['command', '31010', '0', '1']))[0], 'unknown')
        self.assertIn('ваша оцінка: вимикається',
                      link_loss(parse_output('x', ['relay', '1'], on_link_loss='off'))[1])
        for output in o.values():
            self.assertNotIn('програма вимкне', link_loss(output)[1])


class RowsTest(SenderBase):
    """S8.7: the model a UI «Функції» block shows."""

    def test_rows(self):
        import types
        self.aux.set_robot('k1', outputs(), {'RC_OVERRIDE_TIME': 3.0})
        c = types.SimpleNamespace(aux_values={'лампа': 0.0, 'гудок': 0.0}, aux_kinds={'лампа': 'toggle', 'гудок': 'hold'},
                                  labels={'лампа': 'SC', 'гудок': 'B9'})
        self.aux.update(c, armed=True)
        self.aux.set('лампа', 1.0, 'Екран')
        self.aux.update(c, armed=True)
        rows = {r.name: r for r in self.aux.rows()}
        self.assertEqual(sorted(rows), ['гудок', 'захват', 'лампа', 'прожектор', 'сирена'])
        lamp = rows['лампа']
        self.assertEqual((lamp.output, lamp.control, lamp.kind, lamp.state, lamp.verified),
                         ('rc 9: 1100 / 1900 мкс', 'SC', 'toggle', 'ON', False))
        self.assertIn('RC_OVERRIDE_TIME', lamp.link_loss)
        self.assertEqual((rows['гудок'].output, rows['гудок'].control), ('не налаштовано на цьому роботі', 'B9'))
        self.assertTrue(rows['захват'].stop_off)


class SenderReviewFixTest(SenderBase):
    def test_stop_off_is_sent_while_disarmed(self):
        from robot.aux_outputs import parse_output
        self.aux.set_robot('k1', {'захват': parse_output('захват', ['servo', '11', '1000', '2000'], stop_off=True,
                                                         when_disarmed=False)})
        self.aux.update(control(захват=0.0), armed=True)
        self.aux.update(control(захват=1.0), armed=True)
        self.assertTrue(wait_for(lambda: self.servo_cmds(11) == [(11, 2000)], 1))
        self.aux.stop()
        self.aux.update(control(захват=1.0), armed=False)                 # the DISARM came with the STOP
        self.assertTrue(wait_for(lambda: self.servo_cmds(11) == [(11, 2000), (11, 1000)], 1))

    def test_a_new_connection_sends_nothing_until_the_robot_is_named(self):
        self.aux.set_robot('k1', outputs())
        self.aux.update(control(лампа=0.0, сирена=0.0), armed=True)
        self.assertEqual(self.aux.update(control(лампа=1.0, сирена=0.0), armed=True), {9: 1900})
        self.aux.suspend()
        self.assertEqual(self.aux.update(control(лампа=1.0, сирена=1.0), armed=True), {})
        time.sleep(0.2)
        self.assertEqual(self.relay_cmds(), [])
        self.aux.set_robot('k1', outputs())                                 # the same robot named: resent
        self.assertEqual(self.aux.update(control(лампа=1.0, сирена=1.0), armed=True), {9: 1900})


class TeleopReviewFixTest(Base):
    def test_reconfirm_suspends_the_functions(self):
        from tests.test_teleop import StubControl
        ctl = StubControl(aux_values={'лампа': 0.0}, aux_kinds={'лампа': 'toggle'})
        self.rig(control=ctl)
        self.teleop.aux.set_robot('k1', outputs())
        self.teleop.reconfirm()
        self.assertEqual(self.teleop.aux.update(control(лампа=1.0), armed=True), {})


class ToolReviewFixTest(WatchdogTestCase):
    def test_identity_doubt_sends_no_functions(self):
        import shutil
        import tempfile
        from robot.aux_outputs import AuxOutputStore
        from tests import robot_param_sets as sets
        from tests.test_unverified_arm import ToolTest, config_for
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        config = config_for(sets.scaled2(mask=5))
        AuxOutputStore(folder).save(config.key, outputs()['лампа'])
        tool, _rig = ToolTest.tool(self, folder)
        tool._on_vehicle_config(dataclasses.replace(config, identity_doubt='інший uid'))
        self.assertEqual(tool.teleop.aux.summary(), (0, 0))
        self.assertTrue(any('Додаткові функції не надсилаються: робота не впізнано напевно (інший uid)' in e.text
                            for e in tool.journal.entries()))
        tool._on_vehicle_config(config)
        self.assertEqual(tool.teleop.aux.summary(), (1, 1))
