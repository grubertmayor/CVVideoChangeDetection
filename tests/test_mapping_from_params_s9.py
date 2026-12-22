"""S9.3: the drive mapping from the robot's parameters (robot.mapping_from_params), no wheel movement."""
import dataclasses
import os
import tempfile

from tests import WatchdogTestCase
from tests import robot_param_sets as sets


def _robot1():
    from robot import vehicle_config as vc
    params = vc.load_param_file(sets.ROBOT1_PARAM)
    return params[0] if isinstance(params, tuple) else params


def _roles(mapping):
    return mapping.mixing, tuple((c.role, c.rc) for c in mapping.channels)


class FromParamsTest(WatchdogTestCase):
    def test_robot1_is_direct_rc3_rc1_with_the_default_rcmap_said(self):
        from robot.mapping_from_params import MEDIUM, from_params
        result = from_params(_robot1())
        best = result.best
        self.assertEqual(_roles(best.mapping), ('direct', (('throttle', 3), ('steering', 1))))  # the verified mapping
        self.assertEqual(best.confidence, MEDIUM)
        text = best.text()
        self.assertIn('RCMAP_THROTTLE 3 і RCMAP_ROLL 1, обидва канали виходять на виходи 2 і 1 без змішування', text)
        self.assertIn('RCMAP — заводські значення', text)
        self.assertIn('SERVO2_REVERSED на прямому проході RC нічого не змінює', text)
        self.assertEqual(result.unknown, ('RC5, RC6 теж виходять на виходи 3, 4 — роль невідома: не використано у '
                                          'схемі',))
        self.assertTrue(any('RC7' in e for e in result.excluded) or 7 not in {c.rc for c in best.mapping.channels})
        self.assertLessEqual(len(result.candidates), 3)
        self.assertEqual(best.mapping.source, 'params')
        self.assertFalse(best.mapping.verified)
        self.assertEqual([c.deadband for c in best.mapping.channels], [0.0, 0.0])      # never guessed from params
        self.assertEqual([(c.pwm_min, c.pwm_trim, c.pwm_max) for c in best.mapping.channels], [(1100, 1500, 1900)] * 2)

    def test_old_guess_said_tank_for_robot1(self):
        """Why S9.3: guess_mapping (outputs only) picked tank for robot1; the verified mapping is direct."""
        from robot import vehicle_config as vc
        from robot.rc_override import guess_mapping
        params = _robot1()
        self.assertEqual(guess_mapping(vc.classify(params), params).mixing, 'tank')

    def test_classic_rover_needs_no_mapping(self):
        from robot.mapping_from_params import from_params
        for params in (sets.classic_skid(), sets.classic_steer(), sets.mixed()):
            result = from_params(params)
            self.assertTrue(result.no_mapping_needed)
            self.assertEqual(result.candidates, ())
            self.assertIn('схема не потрібна', result.why)

    def test_tank_with_4_outputs_in_pairs(self):
        from robot.mapping_from_params import LOW, from_params
        params = sets.stock(SERVO1_FUNCTION=140, SERVO2_FUNCTION=140, SERVO3_FUNCTION=142, SERVO4_FUNCTION=142,
                            SERVO2_REVERSED=1, SERVO4_REVERSED=1)
        result = from_params(params)
        self.assertEqual(_roles(result.best.mapping), ('tank', (('left', 1), ('right', 3))))
        self.assertNotEqual(result.best.confidence, LOW)
        self.assertIn('кожен на двох виходах', result.best.text())
        direct = [c for c in result.candidates if c.mapping.mixing == 'direct']
        self.assertTrue(direct and all(c.confidence == LOW for c in direct))

    def test_car_one_esc_one_servo(self):
        from robot.mapping_from_params import HIGH, from_params
        result = from_params(sets.stock(SERVO1_FUNCTION=53, SERVO2_FUNCTION=51))
        self.assertEqual(_roles(result.best.mapping), ('direct', (('throttle', 3), ('steering', 1))))
        self.assertEqual(result.best.confidence, HIGH)
        self.assertIn('інших прохідних каналів немає', result.best.text())
        self.assertIn('заводські', result.best.text())                       # still said

    def test_rcmap_changed_from_defaults(self):
        from robot.mapping_from_params import HIGH, from_params
        result = from_params(sets.passthrough4(RCMAP_THROTTLE=5, RCMAP_ROLL=6))
        self.assertEqual(_roles(result.best.mapping), ('direct', (('throttle', 5), ('steering', 6))))
        self.assertEqual(result.best.confidence, HIGH)
        self.assertIn('RCMAP змінено із заводських', result.best.text())
        self.assertNotIn('заводські значення', result.best.text())

    def test_special_channel_among_pass_throughs_is_excluded(self):
        from robot.mapping_from_params import from_params
        result = from_params(sets.passthrough4(RC5_OPTION=153, MODE_CH=6), aux_rc=(9,))
        used = {c.rc for cand in result.candidates for c in cand.mapping.channels}
        self.assertFalse(used & {5, 6})
        self.assertIn('RC5: RC5_OPTION 153 (спеціальна функція), не колесо', result.excluded)
        self.assertIn('RC6: MODE_CH (перемикач режимів), не колесо', result.excluded)
        aux = from_params(sets.passthrough4(), aux_rc=(5,))
        self.assertIn('RC5: збережена додаткова функція (S8), не колесо', aux.excluded)

    def test_conflicting_hints_give_low_confidence_and_several_candidates(self):
        from robot.mapping_from_params import LOW, from_params
        params = sets.stock(SERVO1_FUNCTION=51, SERVO2_FUNCTION=51, SERVO3_FUNCTION=52, SERVO4_FUNCTION=53,
                            RCMAP_THROTTLE=2, RCMAP_ROLL=3)
        result = from_params(params)
        self.assertGreaterEqual(len(result.candidates), 2)
        self.assertEqual({c.mixing for c in (x.mapping for x in result.candidates)}, {'direct', 'tank'})
        self.assertTrue(all(c.confidence == LOW for c in result.candidates))
        self.assertIn('суперечливі ознаки', result.best.text())

    def test_no_pass_through(self):
        from robot.mapping_from_params import from_params
        result = from_params(sets.nothing())
        self.assertEqual(result.candidates, ())
        self.assertIn('жоден вихід не є прохідним каналом RC', result.why)

    def test_fake_robot_passthrough_tank_is_offered(self):
        """fake_robot --outputs passthrough is tank by construction (RCIN1 left, RCIN3 right), with the default RCMAP:
        the parameters cannot tell it from direct; tank is offered as a candidate (the check decides)."""
        from robot.mapping_from_params import from_params
        result = from_params(sets.passthrough2())
        tank = [c for c in result.candidates if c.mapping.mixing == 'tank']
        self.assertEqual(_roles(tank[0].mapping), ('tank', (('left', 1), ('right', 3))))


class SourceTest(WatchdogTestCase):
    def test_params_source_round_trips_and_is_not_a_guess(self):
        from robot.mapping_from_params import from_params
        from robot.rc_override import RcMapping, is_guess
        mapping = from_params(_robot1()).best.mapping
        mapping = dataclasses.replace(mapping, confidence='середня')
        back = RcMapping.from_json(mapping.to_json())
        self.assertEqual((back.source, back.confidence), ('params', 'середня'))
        self.assertFalse(is_guess(back))                                       # the operator's «так» chose it
        self.assertEqual(back.origin(), 'з параметрів (впевненість середня), не перевірено')
        old = RcMapping.from_json({k: v for k, v in mapping.to_json().items() if k != 'confidence'})
        self.assertEqual(old.confidence, '')

    def test_readiness_line(self):
        from robot import readiness
        from robot.mapping_from_params import from_params
        mapping = dataclasses.replace(from_params(_robot1()).best.mapping, confidence='висока')
        line = readiness._mapping(readiness.Facts(method='rc_override', mapping=mapping))
        self.assertEqual(line.mark, readiness.WARN)
        self.assertIn('з параметрів (впевненість висока), не перевірено', str(line))


class GuessPlanTest(WatchdogTestCase):
    def test_teleop_guess_uses_the_best_candidate_with_its_confidence(self):
        from robot.rc_override import GUESS_ARM, choose_plan, guess_prompt
        from tests.test_robot_identity import _config
        config = _config(_robot1())
        plan = choose_plan('auto', config)
        self.assertTrue(plan.guess)
        self.assertEqual(plan.arm_refused, GUESS_ARM)                          # S8.0 unchanged: one «так»
        self.assertEqual(_roles(plan.mapping), ('direct', (('throttle', 3), ('steering', 1))))
        prompt = guess_prompt(plan.mapping, plan.params_choice)
        self.assertIn('впевненість середня', prompt)
        self.assertIn('RCMAP — заводські значення', prompt)
        self.assertIn('«так»', prompt)


class RobotSetupFromParamsTest(WatchdogTestCase):
    """robot_setup ROBOT --from-params against fake_robot with robot1's mapping parameters."""

    def _run(self, answers, *extra):
        from tests.robot_helpers import start_robot
        from tools import robot_setup
        robot = start_robot('--outputs', 'passthrough', '--param', 'SERVO1_FUNCTION=51', '--param',
                            'SERVO2_FUNCTION=53', '--param', 'SERVO3_FUNCTION=55', '--param', 'SERVO4_FUNCTION=56')
        self.addCleanup(robot.stop)
        folder = tempfile.mkdtemp()
        out, answers = [], list(answers)
        code = robot_setup.main(['udp_client', '127.0.0.1', str(robot.port), '--mapping-dir', folder, '--from-params']
                                + list(extra), ask=lambda q: (out.append(q), answers.pop(0))[1], say=out.append)
        return code, '\n'.join(out), folder, robot

    def test_yes_saves_the_best_as_params_unverified(self):
        from robot.rc_override import RcMappingStore
        code, out, folder, robot = self._run(['так'])
        self.assertEqual(code, 0, out)
        self.assertIn('1. direct: газ RC3; кермо RC1 — впевненість', out)
        key = 'sysid1-{:016x}'.format(0xFA4E0000 + robot.port)
        saved = RcMappingStore(folder).load(key)
        self.assertIsNotNone(saved, out)
        self.assertEqual((saved.source, saved.verified), ('params', False))
        self.assertEqual(_roles(saved), ('direct', (('throttle', 3), ('steering', 1))))
        self.assertIn('не перевірено', out)
        self.assertIn('--check', out)                                          # the check is recommended

    def test_a_number_picks_another_and_no_saves_nothing(self):
        from robot.rc_override import RcMappingStore
        code, out, folder, robot = self._run(['2'])
        key = 'sysid1-{:016x}'.format(0xFA4E0000 + robot.port)
        self.assertEqual(RcMappingStore(folder).load(key).mixing, 'tank', out)
        code, out, folder, robot = self._run(['ні'])
        self.assertEqual(code, 1, out)
        self.assertFalse(os.path.exists(os.path.join(folder, 'rc_mapping.json')))


class OneChannelLeftTest(WatchdogTestCase):
    def test_one_wheel_channel_left_says_why(self):
        """Full suite S9.3: RCMAP_THROTTLE on an aux channel left one channel: no candidate, a reason (was '')."""
        from robot.mapping_from_params import from_params
        params = {'SERVO1_FUNCTION': 51, 'SERVO3_FUNCTION': 59, 'RCMAP_THROTTLE': 9}
        result = from_params(params, {9})
        self.assertEqual(result.candidates, ())
        self.assertIn('лишився лише RC1', result.lines()[0])
        self.assertIn('RC9: збережена додаткова функція', result.lines()[1])
