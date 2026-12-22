"""S8.0: the stand check is strongly recommended, not mandatory.

A mapping the user set (--manual, --copy-from, --import, the stand wizard) drives without --check, with warnings: the
journal at connect and at each ARM, «(не перевірено)» in the status line, ⚠ in the readiness block, a console line
once per robot per session before the first ARM. A mapping the program guessed still needs the operator: the stand
check or «так» once in teleop (then it is saved as the operator's, unverified). A mapping change after a reconnect
stays blocked until «так» (S6.9.1).
"""
import tempfile
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_rc_override import config_for
from tests.test_robot_link import wait_for


def direct(verified=False, source='user'):
    from robot.rc_override import ChannelMap, RcMapping
    return RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900), ChannelMap(1, 'steering', 1100, 1500,
                                                                                         1900)),
                     verified=verified, source=source)


class PlanTest(WatchdogTestCase):
    def test_user_mappings_drive_unverified_with_a_warning(self):
        from robot.mapping_transfer import copied
        from robot.rc_override import choose_plan
        config = config_for(sets.passthrough4())
        for mapping in (direct(), copied(direct(verified=True), 'robot1'), direct(source='accepted')):
            with self.subTest(mapping.source):
                plan = choose_plan('auto', config, mapping, robot='robot2')
                self.assertEqual(plan.method, 'rc_override')
                self.assertIsNone(plan.arm_refused)
                self.assertEqual(plan.unverified, 'схема не перевірена на підставці: перевірте robot_setup robot2 '
                                                  '--check')
                self.assertIn(plan.unverified, plan.note)
        self.assertIsNone(choose_plan('auto', config, direct(verified=True, source='stand_test')).unverified)
        self.assertIn('<робот>', choose_plan('auto', config, direct()).unverified)       # no name known

    def test_a_guess_needs_the_check_or_yes(self):
        from robot.rc_override import GUESS_ARM, choose_plan
        plan = choose_plan('auto', config_for(sets.passthrough4()), robot='robot1')
        self.assertEqual(plan.mapping.source, 'guess')
        self.assertEqual(plan.arm_refused, GUESS_ARM)
        self.assertIn('«так»', GUESS_ARM)
        self.assertIn('перевірка на підставці', GUESS_ARM)
        self.assertTrue(plan.guess)

    def test_unknown_method_still_needs_the_check(self):
        """review: unknown outputs: whether the channels reach the motors at all is unknown; --control rc_override
        drives the user's mapping (warned), auto waits for the stand check as before."""
        from robot.rc_override import choose_plan
        nothing = config_for(sets.nothing())
        self.assertEqual(choose_plan('auto', nothing, direct()).method, 'blocked')
        plan = choose_plan('rc_override', nothing, direct())
        self.assertEqual((plan.method, plan.arm_refused), ('rc_override', None))
        self.assertTrue(plan.unverified)

    def test_accepted_guess_is_the_operators_unverified(self):
        from robot.rc_override import accept_guess, choose_plan
        guess = choose_plan('auto', config_for(sets.passthrough4())).mapping
        accepted = accept_guess(guess)
        self.assertEqual((accepted.source, accepted.verified, accepted.channels), ('accepted', False,
                                                                                   guess.channels))
        # S9.3: the guess comes from the parameters now and keeps its confidence
        self.assertEqual(accepted.origin(), 'припущення програми, прийняте оператором (впевненість середня), не '
                                            'перевірено')

    def test_guard_keeps_an_unverified_user_mapping(self):
        from robot.rc_override import MAPPING_CHANGED_BLOCK, ChannelMap, MappingGuard, RcMapping, choose_plan
        guard = MappingGuard()
        config = config_for(sets.passthrough4())
        plan, change = guard.check('k', choose_plan('auto', config, direct()))
        self.assertEqual((plan.mapping, change), (direct(), None))
        other = RcMapping('tank', (ChannelMap(3, 'left'), ChannelMap(1, 'right')), source='copied')
        plan, change = guard.check('k', choose_plan('auto', config, other))
        self.assertEqual((plan.mapping, plan.arm_refused), (direct(), MAPPING_CHANGED_BLOCK))     # still blocked
        self.assertIsNotNone(change)

    def test_guard_accepts_the_same_mapping_once_checked(self):
        """review: robot_setup --check (as the warning says) marks it verified: not a «changed mapping» block."""
        import dataclasses
        from robot.rc_override import MappingGuard, choose_plan
        guard = MappingGuard()
        config = config_for(sets.passthrough4())
        guard.check('k', choose_plan('auto', config, direct(source='copied')))
        checked = dataclasses.replace(direct(verified=True, source='copied'), channels=tuple(
            dataclasses.replace(c, moved_at=0.3) for c in direct().channels))
        plan, change = guard.check('k', choose_plan('auto', config, checked))
        self.assertEqual((plan.mapping, plan.arm_refused, change), (checked, None, None))
        plan, change = guard.check('k', choose_plan('auto', config, dataclasses.replace(checked, channels=tuple(
            dataclasses.replace(c, deadband=0.2) for c in checked.channels))))
        self.assertIsNotNone(change)                                       # a real change still blocks


class TeleopArmTest(WatchdogTestCase):
    def test_arm_allowed_with_a_warning_at_each_arm(self):
        from robot import profiles
        from robot.journal import WARNING
        from robot.rc_override import choose_plan
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        link = StubLink(profiles.ARDUPILOT_ROVER)
        control, journal = StubControl(), StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, control, TeleopSettings(control_rate_hz=25))
        teleop.set_plan(choose_plan('auto', config_for(sets.passthrough4()), direct(), robot='robot2'))
        teleop.start()
        self.addCleanup(teleop.close)
        warn = 'схема не перевірена на підставці: перевірте robot_setup robot2 --check'
        self.assertEqual([c[1] for c in journal.calls if c[0] == 'add' and warn in c[2]], [WARNING])  # at connect
        for n in (1, 2):
            control.request('arm')
            self.assertTrue(wait_for(lambda: sum('керування дозволено' in t for t in journal.texts()) == n, 2),
                            journal.texts())
            control.request('disarm')
            time.sleep(0.1)
        at_arm = [c for c in journal.calls if c[0] == 'add' and c[2].startswith('ARM: ' + warn)]
        self.assertEqual([c[1] for c in at_arm], [WARNING, WARNING])
        control.request('arm')
        self.assertTrue(wait_for(lambda: sum('керування дозволено' in t for t in journal.texts()) == 3, 2))
        control.set(throttle=0.5)
        self.assertTrue(wait_for(lambda: teleop.status().last_rc and teleop.status().last_rc.get(3, 1500) > 1500, 2))


class ReadinessTest(WatchdogTestCase):
    def test_unverified_mapping_is_a_warning(self):
        from robot.readiness import WARN, readiness
        from tests.test_readiness import good_facts
        lines = {x.name: x for x in readiness(good_facts(mapping=direct()))}
        self.assertEqual(lines['мапінг RC'].mark, WARN)
        self.assertIn('не перевірено', lines['мапінг RC'].text)
        self.assertIn('рекомендовано robot_setup <робот> --check', lines['мапінг RC'].text)
        self.assertNotIn('ARM заборонено', lines['мапінг RC'].text)


class ToolTest(WatchdogTestCase):
    def tool(self, folder, *extra):
        from tools import teleop
        from tests.test_teleop_tool import ToolRig
        rig = ToolRig(self)
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--mapping-dir', folder, '--no-tailscale', *extra)),
                                 write=rig.write, joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        tool.link.send = lambda msg, **kw: True
        return tool, rig

    def test_status_line_and_one_console_line_before_the_first_arm(self):
        from robot.rc_override import RcMappingStore
        folder = tempfile.mkdtemp()
        config = config_for(sets.scaled2(mask=5))
        RcMappingStore(folder).save(config.key, direct())
        tool, rig = self.tool(folder)
        tool._on_vehicle_config(config)
        self.assertIn('RC override (не перевірено)', tool.status_lines()[0])
        self.assertNotIn('ARM заборонено', tool.status_lines()[0])
        tool._unverified_arm_note()
        tool._unverified_arm_note()
        self.assertEqual(rig.text().count('Можна їхати, але перевірка на підставці дуже рекомендована'), 1, rig.text())
        self.assertIn('Увага: схема не перевірена на підставці: перевірте robot_setup <робот> --check', rig.text())

    def test_guess_asks_yes_once_and_saves_it_as_the_operators(self):
        folder = tempfile.mkdtemp()
        config = config_for(sets.scaled2(mask=5))
        tool, rig = self.tool(folder)
        tool._on_vehicle_config(config)
        self.assertTrue(wait_for(lambda: tool._line is not None, 3), rig.text())
        self.assertIn('вгадано програмою', tool._line[0])
        self.assertTrue(tool.teleop._plan_now().arm_refused)
        for key in 'так\r':
            tool._type(key)
        self.assertTrue(wait_for(lambda: tool.rc_store.load(config.key) is not None, 3), rig.text())
        saved = tool.rc_store.load(config.key)
        self.assertEqual((saved.source, saved.verified), ('accepted', False))
        self.assertTrue(wait_for(lambda: tool.teleop._plan_now().arm_refused is None, 3), rig.text())
        self.assertEqual(tool.teleop._plan_now().mapping, saved)

    def test_s_starts_the_stand_check_from_the_guess_question(self):
        """review: S was typed into the answer; now it opens the stand check (which replaces the question)."""
        folder = tempfile.mkdtemp()
        config = config_for(sets.scaled2(mask=5))
        tool, rig = self.tool(folder)
        tool.stand_monitor = False
        started = []
        tool._stand_key = lambda: started.append(True)
        tool._on_vehicle_config(config)
        self.assertTrue(wait_for(lambda: tool._line is not None, 3), rig.text())
        keys = iter(['і', None])
        tool.keys = lambda: next(keys, 'q')
        tool._keys()
        self.assertEqual(started, [True])
        self.assertEqual(tool._typed, '')

    def test_yes_replaces_a_stored_guess_entry(self):
        """review: an entry saved as source 'guess' (an old build, a hand edit) is replaced by «так»."""
        from robot.rc_override import RcMappingStore, choose_plan
        folder = tempfile.mkdtemp()
        config = config_for(sets.scaled2(mask=5))
        RcMappingStore(folder).save(config.key, choose_plan('auto', config).mapping)
        tool, rig = self.tool(folder)
        tool._on_vehicle_config(config)
        self.assertTrue(wait_for(lambda: tool._line is not None, 3), rig.text())
        for key in 'так\r':
            tool._type(key)
        self.assertTrue(wait_for(lambda: tool.rc_store.load(config.key).source == 'accepted', 3), rig.text())

    def test_guess_not_accepted_stays_refused(self):
        folder = tempfile.mkdtemp()
        config = config_for(sets.scaled2(mask=5))
        tool, rig = self.tool(folder)
        tool._on_vehicle_config(config)
        self.assertTrue(wait_for(lambda: tool._line is not None, 3), rig.text())
        for key in 'ні\r':
            tool._type(key)
        time.sleep(0.3)
        self.assertIsNone(tool.rc_store.load(config.key))
        self.assertTrue(tool.teleop._plan_now().arm_refused)


class RobotSetupTextTest(WatchdogTestCase):
    def test_copy_ends_with_the_check_suggestion(self):
        from tests.test_copy_mapping import CopyFlowTest
        case = CopyFlowTest('test_overwriting_a_verified_mapping_asks')
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.setup('robot1', '--manual', 'direct', '--throttle', '3', '--steering', '1')
        code, text = case.setup('robot2', '--copy-from', 'robot1')
        self.assertEqual(code, 0, text)
        self.assertNotIn('ARM заборонено', text)
        last = text.strip().splitlines()[-1]
        self.assertIn('pixi run robot_setup robot2 --check', last)
        self.assertIn('рекомендовано', last)
