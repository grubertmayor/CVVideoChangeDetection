"""docs/tx12_setup.md: the TX12 facts and the joy_probe commands it tells the user to run must hold."""
import os
import re
import unittest

from tests import WatchdogTestCase


class SetupDocTest(WatchdogTestCase):
    """docs/tx12_setup.md: the TX12 facts and every joy_probe command it tells the user to run must hold."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'docs', 'tx12_setup.md'),
                  encoding='utf-8') as f:
            self.text = f.read()

    def test_every_documented_joy_probe_command_parses(self):
        from tools import joy_probe
        commands = re.findall(r'pixi run joy_probe((?: --[a-z-]+(?: \d+)?)*)', self.text)
        self.assertGreaterEqual(len(commands), 4)
        for flags in commands:
            joy_probe.parse_args(flags.split())                     # SystemExit on an unknown flag

    def test_recommended_layout_matches_the_learn_hints(self):
        from robot.joystick_learn import FUNCTIONS
        hints = {key: hint for key, _label, _kind, hint in FUNCTIONS}
        self.assertIn('ЛІВИЙ стік, горизонталь) | КЕРМО', self.text)
        self.assertIn('ПРАВИЙ стік, вертикаль) | ГАЗ', self.text)
        self.assertIn('лівий стік вліво / вправо (CH4)', hints['steering'])     # the user's model (S4.6.7)
        self.assertIn('правий стік вперед / назад (CH2)', hints['throttle'])
        self.assertNotIn('mode', hints)                             # S4.6.2: no mode switch
        self.assertNotRegex(self.text, r'\| CH\d+ = [AB]\d \| `SC` \| [^в]')        # SC: free
        self.assertNotIn('estop', hints)                            # S4.6.3: DISARM is the stop
        # S4.6.7: the final layout on the user's model, nothing changed on the radio
        for key, switch in (('arm', 'SF'), ('reverse', 'SD'), ('smoothing_switch', 'SB'), ('camera_swap', 'SA')):
            self.assertIn(switch, hints[key])
            self.assertRegex(self.text, r'\| CH\d+ = [AB]\d \| `{}` \| [А-ЯІЄЇ]'.format(switch))
        self.assertNotRegex(self.text, r'`S[GH]`')                 # TX12 has no SG / SH
        self.assertNotIn('Як вивести S1 на канал', self.text)       # S4.6.7: no radio changes
        self.assertIn('CH5 = A4 | `SE` | вільний | сюди можна вивести S1', self.text)
        self.assertIn('8 осей', self.text)


if __name__ == '__main__':
    unittest.main()
