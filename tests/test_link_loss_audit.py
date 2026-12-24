"""S6.7.4: robot.link_loss_audit — the link-loss audit from the robot's parameters and the optional P fix."""
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_rc_override import config_for
from tests.test_vehicle_config import ParamLink


def changes(audit):
    return {c.name: (c.old, c.new) for c in audit.fix}


class PartialAuditTest(WatchdogTestCase):
    def test_partial_config_does_not_substitute_defaults(self):
        # S11 A4: missing audit params must not be replaced by defaults in the verdict.
        from robot import vehicle_config as vc
        from robot import link_loss_audit as la
        params = sets.scaled2(mask=5)   # would be safe if fully read
        for k in ('FS_GCS_ENABLE', 'FS_GCS_TIMEOUT', 'FS_ACTION', 'RC_OVERRIDE_TIME', 'RC_FS_TIMEOUT'):
            params.pop(k, None)
        missing = tuple(k for k in vc.PARAM_NAMES if k not in params)
        cfg = vc.VehicleConfig('k', 'ArduRover', params, missing, vc.classify(params), partial=True)
        audit = la.audit_config(cfg)
        self.assertEqual(audit.level, 'unknown')
        self.assertIn('прочитано частково', audit.text)
        self.assertNotIn('КРИТИЧНО', audit.text)
        self.assertEqual(audit.fix, ())


class AuditTest(WatchdogTestCase):
    def setUp(self):
        from robot import link_loss_audit as la
        self.la = la

    def test_robot1_is_critical_and_the_fix_keeps_directions(self):
        from robot import vehicle_config as vc
        audit = self.la.audit_config(config_for(vc.load_param_file(sets.ROBOT1_PARAM)))
        self.assertEqual((audit.level, audit.unbounded, audit.run_on_s), ('critical', True, None))
        self.assertIn('без обмеження часу', audit.text)
        self.assertIn('КРИТИЧНО', audit.text)
        self.assertIn('RC1 (вихід 1, сирий)', audit.text)
        self.assertIn('HOLD', audit.text)                      # FS_ACTION 2: said, not the reason
        self.assertIn('RC_OVERRIDE_TIME 3 с', audit.receiver_text)
        self.assertEqual(changes(audit), {
            'SERVO1_FUNCTION': (51, 140), 'SERVO2_FUNCTION': (53, 142), 'SERVO3_FUNCTION': (55, 144),
            'SERVO4_FUNCTION': (56, 145), 'SERVO2_REVERSED': (1, 0), 'SERVO_RC_FS_MSK': (0, 1 + 4 + 16 + 32)})
        self.assertIn('КРИТИЧНО', audit.status_text)
        self.assertIn('robot_setup', audit.fix_note)

    def test_each_kind_of_robot(self):
        la = self.la
        cases = {
            'pass-through 2': (sets.passthrough2(), 'critical', None,
                               {'SERVO1_FUNCTION': (51, 140), 'SERVO3_FUNCTION': (53, 142), 'SERVO_RC_FS_MSK': (0, 5)}),
            'pass-through 4': (sets.passthrough4(), 'critical', None,
                               {'SERVO1_FUNCTION': (51, 140), 'SERVO2_FUNCTION': (53, 142),
                                'SERVO3_FUNCTION': (55, 144), 'SERVO4_FUNCTION': (56, 145),
                                'SERVO_RC_FS_MSK': (0, 53)}),
            'RCPassThru': (sets.rcpassthru(), 'critical', None,
                           {'SERVO1_FUNCTION': (1, 140), 'SERVO3_FUNCTION': (1, 142), 'SERVO_RC_FS_MSK': (0, 5)}),
            'scaled, no mask': (sets.scaled2(mask=0), 'critical', None, {'SERVO_RC_FS_MSK': (0, 5)}),
            'scaled, half mask': (sets.scaled2(mask=1), 'critical', None, {'SERVO_RC_FS_MSK': (1, 5)}),
            'scaled + mask': (sets.scaled2(mask=5), 'safe', 1.0, {}),
            'scaled + mask, failsafe off': (sets.scaled2(mask=5, FS_THR_ENABLE=0), 'critical', None,
                                            {'FS_THR_ENABLE': (0, 1)}),
            'scaled + mask, slow failsafe': (sets.scaled2(mask=5, RC_FS_TIMEOUT=2.0), 'critical', 2.0,
                                             {'RC_FS_TIMEOUT': (2.0, 1.0)}),
            'classic, S5 contract': (sets.classic_skid(), 'safe', 0.7, {}),
            'classic steer, S5 contract': (sets.classic_steer(), 'safe', 0.7, {}),
            # S12 B4: a mode change alone stops the robot, then needs a new ARM: 'rearm', not a block
            'classic, stock failsafe': (sets.classic_skid(FS_ACTION=2, RC_FS_TIMEOUT=1.0), 'rearm', 1.0,
                                        {'FS_ACTION': (2, 0)}),
            'classic, no failsafe': (sets.classic_skid(FS_THR_ENABLE=0), 'critical', None, {'FS_THR_ENABLE': (0, 1)}),
            'mixed': (sets.mixed(), 'safe', 0.7, {}),
            'needs arm': (sets.needs_arm(), 'critical', None,
                          {'SERVO1_FUNCTION': (51, 140), 'SERVO3_FUNCTION': (53, 142), 'SERVO_RC_FS_MSK': (0, 5)}),
        }
        for name, (params, level, run_on, fix) in cases.items():
            with self.subTest(name):
                audit = la.audit_config(config_for(params))
                self.assertEqual(audit.level, level)
                self.assertEqual(audit.run_on_s, run_on)
                self.assertEqual(changes(audit), fix)
                self.assertTrue(audit.text.startswith('При обриві зв’язку робот'))
                self.assertEqual('КРИТИЧНО' in audit.text, level == 'critical')
                self.assertEqual(audit.status_text is None, level == 'safe')
        safe = la.audit_config(config_for(sets.scaled2(mask=5)))
        self.assertIn('≈ 1.0 с, потім прохідні канали в trim', safe.text)
        self.assertIn('на прохідні канали не впливає', safe.text)       # HOLD with FS_ACTION 2: information only
        contract = la.audit_config(config_for(sets.classic_skid()))
        self.assertIn('≈ 0.7 с, потім газ і кермо в нуль, режим не змінюється', contract.text)

    def test_terminate_says_disarm_with_the_firmware_s_timing(self):
        # S7 C2: bucefal2 (ArduRover 4.6.2, FS_ACTION 5) disarmed twice on 2026-12-15: «Radio Failsafe» → «Throttle
        # disarmed». Terminate is a disarm, not a mode; Rover 4.6 declares the RC lost after a fixed 0.5 s
        # (radio.cpp), 4.7 after RC_FS_TIMEOUT; FS_ACTION follows FS_TIMEOUT later. Measured on the ride: 2.1 s
        # from our last MANUAL_CONTROL to the disarm.
        from robot import vehicle_config as vc
        params = sets.classic_skid(FS_ACTION=5, RC_FS_TIMEOUT=1.0, FS_TIMEOUT=1.5)
        old = self.la.audit_config(vc.VehicleConfig('k', 'ArduRover 4.6.2', params, (), vc.classify(params)))
        self.assertEqual(old.level, 'rearm')                       # S12 B4: stops, then needs a new ARM
        self.assertIn('≈ 0.5 с, потім газ і кермо в нуль', old.text)
        self.assertIn('DISARM через ≈ 2.0 с', old.text)
        self.assertIn('«Radio Failsafe» → «Throttle disarmed»', old.text)
        self.assertNotIn('режим → Terminate', old.text)
        self.assertEqual(changes(old)['FS_ACTION'], (5, 0))
        new = self.la.audit_config(vc.VehicleConfig('k', 'ArduRover 4.7.3', params, (), vc.classify(params)))
        self.assertIn('DISARM через ≈ 2.5 с', new.text)

    def test_gcs_failsafe_is_explained(self):
        # S7 C2: FS_GCS_ENABLE: no HEARTBEAT / MANUAL_CONTROL / RC_CHANNELS_OVERRIDE from SYSID_MYGCS for
        # FS_GCS_TIMEOUT -> the same FS_ACTION
        from robot import vehicle_config as vc
        params = sets.classic_skid(FS_ACTION=2, FS_GCS_ENABLE=1, FS_GCS_TIMEOUT=5)
        audit = self.la.audit_config(vc.VehicleConfig('k', 'ArduRover 4.6.2', params, (), vc.classify(params)))
        self.assertIn('GCS failsafe', audit.text)
        self.assertIn('5 с', audit.text)
        off = self.la.audit_config(config_for(sets.classic_skid()))
        self.assertNotIn('GCS failsafe', off.text)

    def test_unknown(self):
        la = self.la
        for config in (config_for({}, readable=False), config_for(sets.nothing()), None):
            with self.subTest(config):
                audit = la.audit_config(config)
                self.assertEqual(audit.level, 'unknown')
                self.assertIn('невідом' if config is not None else 'не перевірено', audit.text)
                self.assertEqual(audit.fix, ())
        self.assertIn('ОБРИВ', la.audit_config(None).status_text)

    def test_override_time_edge_values(self):
        la = self.la
        never = la.audit_config(config_for(sets.scaled2(mask=5, RC_OVERRIDE_TIME=-1)))
        self.assertIn('не закінчується ніколи', never.receiver_text)
        off = la.audit_config(config_for(sets.scaled2(mask=5, RC_OVERRIDE_TIME=0)))
        self.assertIn('ігнорує', off.receiver_text)

    def test_fix_text(self):
        la = self.la
        audit = la.audit_config(config_for(sets.passthrough2()))
        lines = la.fix_text(audit)
        self.assertIn('  SERVO1_FUNCTION 51 → 140  (RCIN1Scaled: з failsafe (сирий RCIN1 його не має))', lines)
        self.assertTrue(lines[-1].startswith('Нічого іншого не змінюється. Введіть «так»'))
        self.assertTrue(any('пам’ять робота' in line for line in lines))


class SettingLink(ParamLink):
    """ParamLink that also applies PARAM_SET (and echoes PARAM_VALUE), except for names in `refuse`."""

    def __init__(self, params, refuse=()):
        super().__init__(params)
        self.refuse = set(refuse)
        self.sets = []

    def send(self, msg):
        if msg.get_type() == 'PARAM_SET':
            name = msg.param_id if isinstance(msg.param_id, str) else msg.param_id.decode()
            self.sets.append((name, msg.param_value))
            if name not in self.refuse:
                self.params[name] = msg.param_value
                with self._lock:
                    self._pending.append((time.perf_counter() + 0.01, name))
            return True
        return super().send(msg)


class ApplyFixTest(WatchdogTestCase):
    def test_refused_without_the_word(self):
        from robot import link_loss_audit as la
        from tests.test_teleop import StubJournal
        link = SettingLink(sets.passthrough2())
        self.addCleanup(link.close)
        journal = StubJournal()
        audit = la.audit_config(config_for(sets.passthrough2()))
        for answer in ('', 'так ні', 'yes', None):
            self.assertIsNone(la.apply_fix(link, audit.fix, lambda: answer, journal))
        self.assertEqual(link.sets, [])
        self.assertIn('Зміни параметрів скасовано оператором (нічого не записано)', journal.texts())

    def test_written_and_read_back(self):
        from robot import link_loss_audit as la
        from tests.test_teleop import StubJournal
        link = SettingLink(sets.passthrough2(), refuse=('SERVO_RC_FS_MSK',))
        self.addCleanup(link.close)
        journal = StubJournal()
        audit = la.audit_config(config_for(sets.passthrough2()))
        writer = la.ParamWriter(link, timeout_s=0.2, attempts=2)
        results = la.apply_fix(link, audit.fix, lambda: ' Так ', journal, writer=writer)
        self.assertEqual([(c.name, back) for c, back in results],
                         [('SERVO1_FUNCTION', 140.0), ('SERVO3_FUNCTION', 142.0), ('SERVO_RC_FS_MSK', 0.0)])
        self.assertEqual(link.params['SERVO1_FUNCTION'], 140.0)
        self.assertEqual({n for n, _v in link.sets}, {'SERVO1_FUNCTION', 'SERVO3_FUNCTION', 'SERVO_RC_FS_MSK'})
        texts = journal.texts()
        self.assertIn('SERVO1_FUNCTION: 51 → 140 (записано й прочитано назад)', texts)
        self.assertIn('SERVO_RC_FS_MSK: 0 → не підтверджено (прочитано 0)', texts)
        after = la.audit_config(config_for(dict(link.params, SERVO_RC_FS_MSK=5)))
        self.assertEqual(after.level, 'safe')


class TeleopToolAuditTest(WatchdogTestCase):
    """The audit in tools/teleop.py: journal, status, the one-time «так», the P key (no robot parameters changed
    without the word)."""

    def _tool(self, folder):
        from tools import teleop
        from tests.test_teleop_tool import ToolRig
        rig = ToolRig(self)
        args = teleop.parse_args(rig.argv('--mapping-dir', folder, '--no-tailscale'))
        tool = teleop.TeleopTool(args, write=rig.write, joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        return tool, rig

    def _type(self, tool, text):
        for key in text:
            self.assertTrue(tool._type(key))

    def test_critical_robot_needs_one_confirmation(self):
        import tempfile
        from tests.test_robot_link import wait_for
        folder = tempfile.mkdtemp()
        tool, rig = self._tool(folder)
        config = config_for(sets.passthrough2())
        tool._on_vehicle_config(config)
        texts = [e.text for e in tool.journal.entries()]
        self.assertTrue(any(t.startswith('При обриві зв’язку робот триматиме останню команду без обмеження')
                            for t in texts))
        self.assertTrue(any('RC_OVERRIDE_TIME 3 с' in t for t in texts))
        self.assertIn('КРИТИЧНО: при обриві робот їде далі', ' '.join(tool.status_lines()))
        plan = tool.teleop._plan_now()
        self.assertEqual((plan.method, plan.ack_needed), ('rc_override', 'підтвердіть ризик обриву: введіть «так» і '
                                                                         'Enter у консолі'))
        self.assertIn('при обриві робот може їхати далі', rig.text())
        self._type(tool, 'ні\r')                               # a wrong answer: still blocked, asked again
        self.assertTrue(wait_for(lambda: 'не підтверджено: ARM заблоковано' in rig.text(), 2))
        self.assertTrue(wait_for(lambda: tool._line is not None, 2))
        self.assertTrue(tool.teleop._plan_now().ack_needed)
        self._type(tool, 'так\r')
        self.assertTrue(wait_for(lambda: tool.teleop._plan_now().ack_needed is None, 2))
        self.assertTrue(any('Оператор підтвердив' in e.text for e in tool.journal.entries()))
        # stored per robot: the next connect asks nothing
        tool2, _rig2 = self._tool(folder)
        tool2._on_vehicle_config(config)
        self.assertIsNone(tool2.teleop._plan_now().ack_needed)
        # S8.0: the risk is not asked again; the open question is the program's guess of the RC mapping
        self.assertTrue(wait_for(lambda: tool2._line is not None, 2))
        self.assertTrue(tool2._line[0].startswith('Схему каналів RC вгадано програмою'), tool2._line[0])
        # a safe audit clears it
        tool2._on_vehicle_config(config_for(sets.scaled2(mask=5)))
        from robot.link_loss_audit import AckStore
        self.assertFalse(AckStore(folder).acked(config.key))

    def test_safe_robot_asks_nothing_and_p_says_so(self):
        import tempfile
        tool, rig = self._tool(tempfile.mkdtemp())
        tool._on_vehicle_config(config_for(sets.classic_skid()))
        self.assertIsNone(tool.teleop._plan_now().ack_needed)
        self.assertIsNone(tool._line)
        self.assertNotIn('КРИТИЧНО', ' '.join(tool.status_lines()))
        tool._fix_key()
        self.assertIn('P: змінювати нічого не треба', rig.text())

    def test_p_shows_the_fix_and_writes_nothing_without_the_word(self):
        import tempfile
        from tests.test_robot_link import wait_for
        tool, rig = self._tool(tempfile.mkdtemp())
        sent = []
        tool.link.send = lambda msg: sent.append(msg) or True
        tool._on_vehicle_config(config_for(sets.passthrough2()))
        self._type(tool, 'так\r')                                # the risk prompt first
        self.assertTrue(wait_for(lambda: tool._line is None, 2))
        tool._fix_key()
        self.assertIn('SERVO1_FUNCTION 51 → 140', rig.text())
        self._type(tool, 'ні\r')
        self.assertTrue(wait_for(lambda: any('скасовано оператором' in e.text for e in tool.journal.entries()), 2))
        self.assertEqual([m for m in sent if m.get_type() == 'PARAM_SET'], [])

    def test_p_and_q_work_while_the_risk_prompt_waits(self):
        import tempfile
        import threading
        from tests.test_robot_link import wait_for
        tool, rig = self._tool(tempfile.mkdtemp())
        tool.link.send = lambda msg: True
        tool._on_vehicle_config(config_for(sets.passthrough2()))
        self.assertIn('може їхати далі', tool._line[0])
        script = list('p')
        tool.keys = lambda: script.pop(0) if script else None
        thread = threading.Thread(target=tool._keys, daemon=True)
        thread.start()
        self.addCleanup(tool._quit.set)
        self.assertTrue(wait_for(lambda: 'SERVO1_FUNCTION 51 → 140' in rig.text(), 2), rig.text())
        self.assertEqual(tool._typed, '')
        script.extend('ні\r')                                     # no change: the risk prompt comes back
        self.assertTrue(wait_for(lambda: tool._line is not None and 'може їхати далі' in tool._line[0], 2))
        script.append('q')
        self.assertTrue(wait_for(tool._quit.is_set, 2))
