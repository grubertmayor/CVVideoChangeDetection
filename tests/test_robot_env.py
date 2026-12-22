"""S1.1: one documented way to run the robot tools, and a clear message when pymavlink is missing."""
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest

from tests import WatchdogTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PREFIX = 'pixi run --as-is --manifest-path bgslibrary/pixi.toml python'
# robot tool entry points: pixi task -> module
TOOL_TASKS = {
    'fake_robot': 'tools.fake_robot',
    'sim_smoke': 'tools.sim_smoke',
    'lossy_relay': 'tools.sim.lossy_relay',
    'mav_probe': 'tools.mav_probe',
    'joy_probe': 'tools.joy_probe',
}
SDL_TOOLS = ('tools.joy_probe',)          # need pysdl2, not pymavlink


def pinned(package='pymavlink'):
    with open(os.path.join(ROOT, 'requirements.txt'), encoding='utf-8') as fh:
        return re.search(r'^{}==([\w.]+)\s*$'.format(re.escape(package)), fh.read(), re.MULTILINE).group(1)


pinned_pymavlink = pinned


def pixi_tasks():
    with open(os.path.join(ROOT, 'pixi.toml'), 'rb') as fh:
        tasks = tomllib.load(fh)['tasks']
    return {name: (task['cmd'] if isinstance(task, dict) else task) for name, task in tasks.items()}


class PixiTasksTest(WatchdogTestCase):
    def test_robot_tools_run_in_the_bgslibrary_env(self):
        tasks = pixi_tasks()
        for task, module in TOOL_TASKS.items():
            self.assertEqual(tasks.get(task), '{} -m {}'.format(ENV_PREFIX, module))

    def test_robot_deps_installs_the_pinned_pymavlink_into_that_env(self):
        self.assertEqual(pixi_tasks().get('robot_deps'),
                         '{} -m pip install pymavlink=={} pysdl2=={} pysdl2-dll=={} av=={} pyserial=={}'.format(
                             ENV_PREFIX, pinned('pymavlink'), pinned('pysdl2'), pinned('pysdl2-dll'),
                             pinned('av'), pinned('pyserial')))               # S7: PyAV; S9.1: serial

    def test_robot_deps_pins_match_the_sdl_fix_hint(self):
        from tools import robot_deps
        self.assertEqual((robot_deps.PYSDL2_VERSION, robot_deps.PYSDL2_DLL_VERSION),
                         (pinned('pysdl2'), pinned('pysdl2-dll')))

    def test_sim_rover_runs_the_sitl_script(self):
        self.assertIn('tools\\sim\\run_ardupilot_rover.bat', pixi_tasks().get('sim_rover', ''))

    def test_sim_rover_wipe_starts_clean(self):
        # S6.0: forget saved parameters (eeprom.bin) so the .parm files apply
        self.assertEqual(pixi_tasks().get('sim_rover_wipe'), pixi_tasks()['sim_rover'] + ' --wipe')

    def test_the_fix_hint_names_the_pinned_version(self):
        from tools import robot_deps
        self.assertEqual(robot_deps.PYMAVLINK_VERSION, pinned_pymavlink())


class MissingPymavlinkTest(WatchdogTestCase):
    """Each entry point, started where `import pymavlink` fails, prints one Ukrainian line with the fix."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # a pymavlink package that cannot be imported shadows the installed one
        os.mkdir(os.path.join(tmp.name, 'pymavlink'))
        with open(os.path.join(tmp.name, 'pymavlink', '__init__.py'), 'w') as fh:
            fh.write("raise ImportError('No module named pymavlink (test)')\n")
        self.env = dict(os.environ, PYTHONPATH=os.pathsep.join([tmp.name, ROOT]), PYTHONIOENCODING='utf-8')

    def run_tool(self, module, *args):
        return subprocess.run([sys.executable, '-m', module, *args], cwd=ROOT, env=self.env,
                              capture_output=True, timeout=60, encoding='utf-8', errors='replace')

    def test_every_entry_point_exits_6_with_the_fix(self):
        for module in (m for m in TOOL_TASKS.values() if m not in SDL_TOOLS):
            with self.subTest(module=module):
                result = self.run_tool(module, '--help')
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 6, output)
                self.assertNotIn('Traceback', output)
                lines = [ln for ln in output.splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1, output)
                self.assertIn('pixi run robot_deps', lines[0])
                self.assertIn('bgslibrary', lines[0])
                self.assertIn('pymavlink', lines[0])
                self.assertRegex(lines[0], '[а-яіїєґ]')            # Ukrainian


class RunDocumentTest(WatchdogTestCase):
    def test_how_to_run_section_first(self):
        with open(os.path.join(ROOT, 'docs', 'robot_sim.md'), encoding='utf-8') as fh:
            text = fh.read()
        sections = re.findall(r'^## (.+)$', text, re.MULTILINE)
        self.assertEqual(sections[0], 'Як запускати')
        body = text.split('## Як запускати', 1)[1].split('\n## ', 1)[0]
        for needle in ('pixi run robot_deps', 'pixi run sim_smoke', 'pixi run sim_rover', 'pixi run sim_rover_wipe',
                       'bgslibrary\\.pixi\\envs\\default\\python.exe -m tools.'):
            self.assertIn(needle, body)


class MissingSdl2Test(MissingPymavlinkTest):
    """joy_probe, started where `import sdl2` fails, prints one Ukrainian line with the fix and exits 6."""

    def setUp(self):
        WatchdogTestCase.setUp(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.mkdir(os.path.join(tmp.name, 'sdl2'))
        with open(os.path.join(tmp.name, 'sdl2', '__init__.py'), 'w') as fh:
            fh.write("raise ImportError('No module named sdl2 (test)')\n")
        self.env = dict(os.environ, PYTHONPATH=os.pathsep.join([tmp.name, ROOT]), PYTHONIOENCODING='utf-8')

    def test_every_entry_point_exits_6_with_the_fix(self):
        for module in SDL_TOOLS:
            with self.subTest(module=module):
                result = self.run_tool(module, '--help')
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 6, output)
                self.assertNotIn('Traceback', output)
                lines = [ln for ln in output.splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1, output)
                self.assertIn('pixi run robot_deps', lines[0])
                self.assertIn('pysdl2', lines[0])


if __name__ == '__main__':
    unittest.main()
