"""S6.9.1: the robot's identity and RC mapping survive reconnects; a guess never allows ARM; a mapping never
changes silently (robot1, 2026-12-12: after a Wi-Fi outage AUTOPILOT_VERSION went unanswered, the key fell back
to the address and the verified direct mapping RC3/RC1 with a 40 % dead band became the tank guess)."""
import re
import tempfile
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_robot_link import wait_for
from tests.test_vehicle_config import ParamLink

UID_KEY = 'sysid1-0000000000abcdef'


class IdentityTest(WatchdogTestCase):
    def _watch(self, link, directory):
        from robot import vehicle_config as vc
        from tests.test_teleop import StubJournal
        journal = StubJournal()
        watch = vc.VehicleConfigWatch(link, journal, cache=vc.ConfigCache(directory),
                                      identity=vc.IdentityStore(directory),
                                      reader_factory=lambda lk: vc.ParamReader(lk, timeout_s=0.15, attempts=2))
        got = []
        watch.subscribe(got.append)
        watch.start()
        self.addCleanup(watch.close)
        return watch, journal, got

    def _wait(self, got, n, timeout=10):
        self.assertTrue(wait_for(lambda: len(got) >= n, timeout), got)

    def _reconnect(self, link):
        from robot.link import LinkState
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)

    def test_reconnect_without_autopilot_version_keeps_the_key(self):
        link = ParamLink(sets.passthrough4())
        self.addCleanup(link.close)
        _watch, journal, got = self._watch(link, tempfile.mkdtemp())
        self._wait(got, 1)
        self.assertEqual(got[0].key, UID_KEY)
        link.answers_version = False                  # robot1 after the outage: no COMMAND_ACK for 512
        self._reconnect(link)
        self._wait(got, 2)
        self.assertEqual(got[1].key, UID_KEY)
        self.assertEqual((got[1].identity, got[1].identity_doubt), ('remembered', None))   # same parameters
        self.assertTrue(any('uid плати не прочитано, використовую відомий для цієї адреси' in t
                            for t in journal.texts()), journal.texts())

    def test_remembered_uid_with_other_parameters_refuses_arm(self):
        # review: another robot behind the same bridge, no AUTOPILOT_VERSION: never the remembered robot's mapping
        from robot.rc_override import choose_plan
        link = ParamLink(sets.passthrough4())
        self.addCleanup(link.close)
        _watch, journal, got = self._watch(link, tempfile.mkdtemp())
        self._wait(got, 1)
        link.answers_version = False
        link.params = sets.passthrough2()                  # its own outputs
        self._reconnect(link)
        self._wait(got, 2)
        self.assertEqual((got[1].key, got[1].identity), (UID_KEY, 'remembered'))
        self.assertIn('SERVO2_FUNCTION', got[1].identity_doubt)
        self.assertTrue(any('можливо, інший робот' in t for t in journal.texts()), journal.texts())
        plan = choose_plan('auto', got[1], _direct())
        self.assertEqual(plan.mapping, _direct())
        self.assertIn('можливо, інший робот', plan.arm_refused)
        link.answers_version = True                        # the uid is read: no doubt any more
        self._reconnect(link)
        self._wait(got, 3)
        self.assertEqual((got[2].identity, got[2].identity_doubt), ('read', None))

    def test_uid_remembered_across_sessions(self):
        directory = tempfile.mkdtemp()
        link = ParamLink(sets.passthrough4())
        self.addCleanup(link.close)
        watch, _journal, got = self._watch(link, directory)
        self._wait(got, 1)
        watch.close()
        later = ParamLink(sets.passthrough4(), answers_version=False)      # the next session, no reply this time
        self.addCleanup(later.close)
        _watch, journal, got = self._watch(later, directory)
        self._wait(got, 1)
        self.assertEqual(got[0].key, UID_KEY)
        self.assertTrue(any('використовую відомий' in t for t in journal.texts()), journal.texts())

    def test_a_different_uid_is_another_robot(self):
        link = ParamLink(sets.passthrough4())
        self.addCleanup(link.close)
        _watch, journal, got = self._watch(link, tempfile.mkdtemp())
        self._wait(got, 1)
        link.uid = 0x123456                            # another board on the same address
        self._reconnect(link)
        self._wait(got, 2)
        self.assertEqual(got[1].key, 'sysid1-0000000000123456')
        self.assertTrue(any('інша плата' in t for t in journal.texts()), journal.texts())
        link.answers_version = False                   # now unreadable: the newest known board, not the old one
        self._reconnect(link)
        self._wait(got, 3)
        self.assertEqual(got[2].key, 'sysid1-0000000000123456')

    def test_no_uid_ever_known_uses_the_address(self):
        link = ParamLink(sets.passthrough4(), answers_version=False)
        self.addCleanup(link.close)
        _watch, journal, got = self._watch(link, tempfile.mkdtemp())
        self._wait(got, 1)
        self.assertEqual(got[0].key, 'sysid1-tcp 127.0.0.1:5762')
        self.assertFalse(any('використовую відомий' in t for t in journal.texts()))


def _config(params, key='sysid1-test'):
    from robot import vehicle_config as vc
    return vc.VehicleConfig(key, 'ArduRover 4.7.3', params, (), vc.classify(params))


def _direct(verified=True, deadband=0.4, source='stand_test'):
    from robot.rc_override import ChannelMap, RcMapping
    return RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900, deadband=deadband),
                                ChannelMap(1, 'steering', 1100, 1500, 1900, deadband=deadband)),
                     verified=verified, source=source)


class UnverifiedArmTest(WatchdogTestCase):
    def test_plan_refuses_arm_for_the_guess_only(self):
        """S8.0 (was: any unverified mapping): only the program's guess refuses ARM; the user's drives, warned."""
        from robot.rc_override import choose_plan
        config = _config(sets.passthrough4())
        guess = choose_plan('auto', config)
        self.assertEqual((guess.method, guess.mapping.source), ('rc_override', 'guess'))
        self.assertIn('не перевірено', guess.arm_refused)
        self.assertIn('robot_setup', guess.arm_refused)
        user = choose_plan('auto', config, _direct(verified=False, source='user'))
        self.assertIsNone(user.arm_refused)
        self.assertIn('схема не перевірена на підставці', user.unverified)
        for rc_arm in ('software', 'autopilot', 'force'):
            with self.subTest(rc_arm):
                self.assertTrue(choose_plan('auto', config, rc_arm=rc_arm).arm_refused)
        self.assertIsNone(choose_plan('auto', config, _direct()).arm_refused)
        self.assertIsNone(choose_plan('auto', _config(sets.classic_skid())).arm_refused)    # manual_control

    def test_teleop_refuses_arm_with_a_guess_and_sends_only_trim(self):
        from robot import profiles
        from robot.rc_override import choose_plan
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        control, journal = StubControl(), StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, control, TeleopSettings(control_rate_hz=25))
        teleop.set_plan(choose_plan('auto', _config(sets.passthrough4())))
        teleop.start()
        self.addCleanup(teleop.close)
        control.request('arm')
        self.assertTrue(wait_for(lambda: any('Арм відхилено: схему каналів RC вгадано програмою' in t
                                             for t in journal.texts()), 1), journal.texts())
        control.set(throttle=0.8, steering=0.3)
        time.sleep(0.3)
        rc = [m for m in link.manual() if m.get_type() == 'RC_CHANNELS_OVERRIDE']
        self.assertTrue(rc)
        # S9.3: the guess is now the parameters' best candidate (direct RC3 / RC1, was tank on all four): trim on its
        # channels, RC5 / RC6 untouched (65535)
        self.assertTrue(all((m.chan1_raw, m.chan3_raw, m.chan5_raw, m.chan6_raw) == (1500, 1500, 65535, 65535)
                            for m in rc))
        self.assertFalse(any('керування дозволено' in t for t in journal.texts()))
        self.assertEqual(link.cmds(), [])


class MappingGuardTest(WatchdogTestCase):
    def test_active_mapping_never_switches_silently(self):
        from robot.rc_override import MAPPING_CHANGED_BLOCK, RECONNECT_BLOCK, MappingGuard, choose_plan
        guard = MappingGuard()
        verified = _direct()
        plan, change = guard.check('sysid1-uid', choose_plan('auto', _config(sets.passthrough4()), verified))
        self.assertEqual((plan.mapping, change), (verified, None))
        # the user's reconnect: the key fell back to the address, no stored mapping -> the guess
        guess_plan = choose_plan('auto', _config(sets.passthrough4(), key='sysid1-tcp 100.64.0.10:15760'))
        plan, change = guard.check('sysid1-tcp 100.64.0.10:15760', guess_plan)
        self.assertEqual(plan.mapping, verified)                    # trim on the channels in use, not the guess's
        self.assertEqual(plan.arm_refused, RECONNECT_BLOCK)
        self.assertIn('припущення (впевненість середня)', change)     # S9.3: the guess from the parameters
        # the identity is back: the mapping in use again, no confirmation needed
        plan, change = guard.check('sysid1-uid', choose_plan('auto', _config(sets.passthrough4()), verified))
        self.assertEqual((plan.mapping, plan.arm_refused, change), (verified, None, None))
        # the same robot, another mapping mid-session: blocked until the operator confirms
        other = _direct(deadband=0.2)
        plan, change = guard.check('sysid1-uid', choose_plan('auto', _config(sets.passthrough4()), other))
        self.assertEqual((plan.mapping, plan.arm_refused), (verified, MAPPING_CHANGED_BLOCK))
        self.assertIn('20 %', change)
        guard.accept()
        plan, change = guard.check('sysid1-uid', choose_plan('auto', _config(sets.passthrough4()), other))
        self.assertEqual((plan.mapping, plan.arm_refused, change), (other, None, None))

    def test_a_guess_is_never_the_mapping_in_use(self):
        from robot.rc_override import MappingGuard, choose_plan
        guard = MappingGuard()
        guess_plan = choose_plan('auto', _config(sets.passthrough4()))
        self.assertEqual(guard.check('k', guess_plan), (guess_plan, None))
        plan, change = guard.check('k', choose_plan('auto', _config(sets.passthrough4()), _direct()))
        self.assertEqual((plan.mapping, change), (_direct(), None))         # the stand test result: no block


class ReconnectScenarioTest(WatchdogTestCase):
    """The user's sequence on fake_robot over TCP: drive with a verified direct mapping, Wi-Fi off (outage), back,
    AUTOPILOT_VERSION unanswered from now on, the robot's TCP server resets the connection, reconnect."""

    def _rig(self):
        from robot import link_loss_audit as loss_audit
        from robot.rc_override import RcMappingStore
        from tests.test_teleop_tool import ToolRig
        rig = ToolRig(self, '--outputs', 'passthrough', '--listen', 'tcp:127.0.0.1:0')
        rig.key = 'sysid1-{:016x}'.format(0xFA4E0000 + rig.robot.port)
        RcMappingStore(rig.folder).save(rig.key, _direct())
        loss_audit.AckStore(rig.folder).ack(rig.key)      # the operator's «так» to the link-loss risk, given before
        rig.argv = lambda *extra: (['tcp_client', '127.0.0.1', str(rig.robot.port), '--mapping-dir', rig.folder,
                                    '--no-tailscale'] + list(extra))
        return rig

    def _arm_and_drive(self, rig, throttle=0.5):
        from tests.test_teleop_tool import ARM, GUID, THR
        armed = rig.text().count('керування дозволено (програмний ARM)')
        rig.fake.set_axis(GUID, THR, 0.0)
        rig.fake.set_axis(GUID, ARM, -1.0)
        time.sleep(0.3)
        rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: rig.text().count('керування дозволено (програмний ARM)') > armed, 5),
                        rig.text())
        rig.fake.set_axis(GUID, THR, throttle)
        self.assertTrue(wait_for(lambda: rig.robot.rc_in[3] > 1700, 5), rig.text())

    def test_outage_remote_close_and_no_version_keep_the_verified_mapping(self):
        from tests.test_teleop_tool import ScriptedKeys
        rig = self._rig()
        keys = ScriptedKeys([])
        thread, result = rig.run(keys)
        self.addCleanup(lambda: (keys.script.append((0.0, 'q')), thread.join(15)))
        self.assertTrue(wait_for(lambda: 'мапінг каналів RC (перевірка на підставці' in rig.text(), 15), rig.text())
        self._arm_and_drive(rig)
        rig.robot.answer_version = False
        rig.robot.outage(4.0)
        self.assertTrue(wait_for(lambda: '→ LOST' in rig.text(), 6), rig.text())
        # S7 C1: the first message after the outage may come before the HEARTBEAT: LOST -> DEGRADED -> CONNECTED
        self.assertTrue(wait_for(lambda: re.search(r'LOST → (DEGRADED[\s\S]*→ )?CONNECTED', rig.text()), 10),
                        rig.text())
        rig.robot.drop_client(reset=True)
        self.assertTrue(wait_for(lambda: 'uid плати не прочитано' in rig.text(), 20), rig.text())
        mark = len(rig.text())
        self.assertTrue(wait_for(lambda: 'RC override, мертва зона RC3 40 %, RC1 40 %' in rig.text()[mark:], 10),
                        rig.text()[mark:])
        self.assertNotIn('припущення', rig.text())
        self.assertNotIn('робот не впізнано', rig.text())
        # the same robot: the sticks drive again with the same mapping, no new ARM needed
        self.assertTrue(wait_for(lambda: rig.robot.rc_in[3] > 1700, 10), rig.text()[mark:])

    def test_mapping_changed_mid_session_is_blocked_until_confirmed(self):
        from robot.rc_override import RcMappingStore
        from tests.test_teleop_tool import ARM, GUID, THR, ScriptedKeys
        rig = self._rig()
        keys = ScriptedKeys([])
        thread, result = rig.run(keys)
        self.addCleanup(lambda: (keys.script.append((0.0, 'q')), thread.join(15)))
        self.assertTrue(wait_for(lambda: 'мапінг каналів RC (перевірка на підставці' in rig.text(), 15), rig.text())
        self._arm_and_drive(rig)
        RcMappingStore(rig.folder).save(rig.key, _direct(deadband=0.2))     # edited in another console meanwhile
        rig.robot.outage(3.5)                       # LOST -> CONNECTED: the configuration is read again and finds it
        self.assertTrue(wait_for(lambda: 'мапінг каналів RC цього робота змінився' in rig.text(), 20), rig.text())
        # S12 B3: the operator drives: the mapping in use stays and the question waits for DISARM
        self.assertTrue(wait_for(lambda: 'питання відкладено до DISARM' in rig.text(), 5), rig.text())
        self.assertGreater(rig.robot.rc_in[3], 1700)
        rig.fake.set_axis(GUID, THR, 0.0)
        rig.fake.set_axis(GUID, ARM, -1.0)                                  # DISARM: the change applies, then the question
        self.assertTrue(wait_for(lambda: rig.robot.rc_in[3] == 1500, 5), rig.text())
        asked = rig.text().count('щоб прийняти новий мапінг') + 1          # the journal line said it was kept
        self.assertTrue(wait_for(lambda: rig.text().count('щоб прийняти новий мапінг') >= asked, 5), rig.text())
        time.sleep(0.3)
        rig.fake.set_axis(GUID, ARM, 1.0)
        time.sleep(0.5)                              # the ARM edge reaches a teleop tick (40 ms) before the answer
        prompts = rig.text().count('щоб прийняти новий мапінг')
        for ch in 'ні\r':                                                 # review: a wrong answer asks again
            keys.script.append((0.0, ch))
        self.assertTrue(wait_for(lambda: rig.text().count('щоб прийняти новий мапінг') > prompts, 5), rig.text())
        self.assertIn('новий мапінг не прийнято', rig.text())
        for ch in 'так\r':
            keys.script.append((0.0, ch))
        self.assertTrue(wait_for(lambda: 'Оператор прийняв новий мапінг' in rig.text(), 5), rig.text())
        # S6.10.3: while the question was open ARM waited for the answer (journal lines are shown after it here: a
        # console without cursor moves)
        self.assertTrue(wait_for(lambda: 'Арм відхилено: спершу дайте відповідь на питання в консолі' in rig.text(), 5),
                        rig.text())
        self._arm_and_drive(rig)
        self.assertTrue(wait_for(lambda: 'мертва зона RC3 20 %, RC1 20 %' in rig.text(), 5))


class ReplanWhileBlockedTest(WatchdogTestCase):
    def test_wait_plan_does_not_resolve_the_change(self):
        # review: a 'wait' configuration (no parameter answer yet) is not «робота впізнано»
        import threading
        import types
        from robot import vehicle_config as vc
        from robot.rc_override import RECONNECT_BLOCK, MappingGuard
        from tests.test_teleop import StubJournal
        from tools.teleop import TeleopTool
        tool = object.__new__(TeleopTool)
        plans, asked = [], []
        tool.args = types.SimpleNamespace(control='auto', rc_arm='auto')
        tool._lock, tool._stand, tool._audit, tool._line = threading.Lock(), None, None, None
        tool._rereading = None
        tool.guard, tool._guard_change, tool.journal = MappingGuard(), None, StubJournal()
        tool.teleop = types.SimpleNamespace(set_plan=lambda plan, robot=None: plans.append(plan))
        tool.ack_store = types.SimpleNamespace(acked=lambda key: True)
        tool._ask = lambda prompt, fn: prompt in asked or asked.append(prompt)      # idempotent, as TeleopTool._ask
        stores = {'sysid1-uid': _direct()}
        tool.rc_store = types.SimpleNamespace(load=stores.get)
        tool.aux_store = types.SimpleNamespace(load=lambda key: {})       # S8.4: no user functions
        tool._config = _config(sets.passthrough4(), key='sysid1-uid')
        tool._replan()
        self.assertEqual(plans[-1].mapping, _direct())
        tool._config = _config(sets.passthrough4(), key='sysid1-tcp 100.64.0.10:15760')     # not recognised
        tool._replan()
        self.assertEqual(plans[-1].arm_refused, RECONNECT_BLOCK)
        self.assertEqual(len(asked), 1)
        waiting = vc.VehicleConfig('sysid1-tcp 100.64.0.10:15760', 'ArduRover', {}, (),
                                   vc.Outputs(vc.UNKNOWN, complete=False, reason='повторю'))
        tool._config = waiting
        tool._replan()
        self.assertFalse(any('Робота впізнано' in t for t in tool.journal.texts()), tool.journal.texts())
        self.assertIsNotNone(tool._guard_change)
        tool._config = _config(sets.passthrough4(), key='sysid1-tcp 100.64.0.10:15760')
        tool._replan()
        self.assertEqual(len(asked), 1)                     # the same change: not asked twice
        tool._config = _config(sets.passthrough4(), key='sysid1-uid')                         # recognised again
        tool._replan()
        self.assertTrue(any('Робота впізнано' in t for t in tool.journal.texts()))
        self.assertIsNone(plans[-1].arm_refused)
