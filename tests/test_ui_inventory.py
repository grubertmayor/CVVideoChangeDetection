"""S10 U0: the inventory of today's UI and the console -> UI coverage registry."""
import os
import unittest

from tests import WatchdogTestCase

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

from app import MainWindow  # noqa: E402
from tools import dump_ui_tree  # noqa: E402


class InventoryTests(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.window = MainWindow(None, None)

    def tearDown(self):
        self.window.close()
        QApplication.processEvents()
        super().tearDown()

    def test_every_param_spec_key_has_a_place_or_a_reason(self):
        # U10: each PARAM_SPECS key is a control of this window (both windows build the same widgets), or an old
        # name kept only so saved settings load (coverage.PARAM_NO_UI)
        from params import PARAM_SPECS
        from ui import coverage
        self.assertTrue(set(coverage.PARAM_NO_UI) <= set(PARAM_SPECS))
        for key in PARAM_SPECS:
            with self.subTest(key=key):
                place = coverage.param_place(self.window, key)
                if key in coverage.PARAM_NO_UI:
                    self.assertIsNone(place)
                else:
                    self.assertIsNotNone(place, key)

    def test_every_interactive_widget_is_listed_with_what_it_drives(self):
        rows = dump_ui_tree.inventory_rows(self.window)
        attrs = {row['attr'] for row in rows}
        for attr in ('start_detection_button', 'stop_source_button', 'rtsp_url', 'rtsp_transport',
                     'capture_backend', 'algorithm_combo', 'source_type_combo', 'output_path',
                     'apply_roi_button', 'confirm_change_button', 'save_parameters_button', 'roi_shortcut'):
            with self.subTest(attr=attr):
                self.assertIn(attr, attrs)
        for row in rows:
            with self.subTest(row=row):
                self.assertTrue(row['drives'], 'no feature for {}'.format(row))
                self.assertTrue(row['target'], 'no new place for {}'.format(row))

    def test_registered_settings_show_their_key(self):
        rows = dump_ui_tree.inventory_rows(self.window)
        keys = {row['key'] for row in rows if row['key']}
        for key in ('rtsp_transport', 'capture_backend', 'min_area_px', 'alarm_volume_pct'):
            with self.subTest(key=key):
                self.assertIn(key, keys)
        self.assertNotIn('weak_link_mode', keys)       # S10 U3: HD / SD per camera; the old value migrates

    def test_markdown_inventory(self):
        text = dump_ui_tree.inventory_markdown(self.window)
        self.assertTrue(text.startswith('# '))
        self.assertIn('| start_detection_button |', text)


class CoverageRegistryTests(WatchdogTestCase):
    def test_tool_keys_are_read_from_argparse_including_advanced_and_subcommands(self):
        from ui import coverage
        teleop = coverage.cli_keys('teleop')
        self.assertIn('--record', teleop)
        self.assertNotIn('--help', teleop)
        self.assertNotIn('--help-advanced', teleop)
        profile = coverage.cli_keys('robot_profile')
        self.assertIn('add', profile)
        self.assertIn('add --sysid', profile)
        self.assertIn('--show-addresses', profile)          # an advanced key
        self.assertIn('--rtsp', coverage.cli_keys('app'))
        self.assertIn('--latency-ms', coverage.cli_keys('srt_gateway'))

    def test_every_tool_of_appendix_b_parses(self):
        from ui import coverage
        for tool in coverage.TOOLS:
            with self.subTest(tool=tool):
                self.assertTrue(coverage.cli_keys(tool), tool)

    def test_registry_names_only_real_keys(self):
        from ui import coverage
        for (tool, key), place in coverage.PLACES.items():
            with self.subTest(tool=tool, key=key):
                self.assertIn(tool, coverage.TOOLS)
                self.assertTrue(place.where)
                if key != '*' and not key.startswith('key:'):
                    self.assertIn(key, coverage.cli_keys(tool))

    def test_every_key_has_a_planned_place_or_is_console_only(self):
        from ui import coverage
        self.assertEqual(coverage.unplaced_keys(), [])

    def test_console_only_tools_are_not_in_the_registry(self):
        from ui import coverage
        for tool in coverage.CONSOLE_ONLY:
            self.assertNotIn(tool, coverage.TOOLS)

    def test_every_tool_and_pixi_task_has_a_decision(self):
        # a new tools/**.py entry point or pixi task must be placed (TOOLS), run from Сервіс or kept console only
        import glob
        import re
        from ui import coverage
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        names = set()
        for path in glob.glob(os.path.join(root, 'tools', '**', '*.py'), recursive=True):
            if os.sep + 'opt' + os.sep in path:
                continue                                  # 'tools/opt' is console only as a whole
            with open(path, encoding='utf-8') as f:
                if re.search(r"^if __name__ == ['\"]__main__['\"]:", f.read(), re.M):
                    names.add(os.path.splitext(os.path.basename(path))[0])
        with open(os.path.join(root, 'pixi.toml'), encoding='utf-8') as f:
            tasks = f.read().split('[tasks]', 1)[1].split('\n[', 1)[0]
        names.update(re.findall(r'^([A-Za-z_][\w-]*)\s*=', tasks, re.M))
        self.assertGreater(len(names), 30)
        self.assertEqual(sorted(n for n in names if not coverage.classified(n)), [])

    def test_every_place_of_the_plan_exists(self):
        # U10: 100 % — every console key of Appendix B has its place in the window now, not only planned
        from ui import coverage
        self.assertEqual(sorted(k for k, place in coverage.PLACES.items() if not place.done), [])

    def test_the_guide_shows_the_current_table(self):
        # docs/ui_guide.md, Appendix B: regenerate with python -m ui.coverage
        from ui import coverage
        with open(coverage.GUIDE, encoding='utf-8') as f:
            text = f.read()
        self.assertEqual(text, coverage.guide_with_table(text))


if __name__ == '__main__':
    unittest.main()
