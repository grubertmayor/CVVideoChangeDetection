"""S5.3: battery warnings for the operator (robot/battery.py), with hysteresis and a hold time.

No action on the robot (user decision 5): the watch only journals and reports the level."""
import unittest

from tests import WatchdogTestCase
from robot.battery import BatteryWatch
from robot.journal import CRITICAL, INFO, WARNING
from robot.settings import TelemetrySettings
from robot.telemetry import Field, TelemetrySnapshot

CELLS = 3


def snap(cell, remaining=50, stale=False, cells_from='estimated'):
    def f(value, unit):
        return Field(value, unit, 0.0, 'BATTERY_STATUS', 0.0, stale)
    return TelemetrySnapshot(battery_voltage=f(round(cell * CELLS, 3), 'V'), battery_cell_min=f(cell, 'V'),
                             battery_cell_avg=f(cell, 'V'), battery_remaining=f(remaining, '%'),
                             battery_cells=f(CELLS, ''), battery_cells_from=cells_from)


class Feed:
    """Drive a watch at 10 Hz on a fake clock; collect its events."""

    def __init__(self, settings=None):
        self.watch = BatteryWatch(settings or TelemetrySettings())
        self.t = 100.0
        self.events = []

    def hold(self, seconds, cell, remaining=50, **kw):
        end = self.t + seconds
        while self.t < end - 1e-9:
            event = self.watch.update(snap(cell, remaining, **kw), self.t)
            if event is not None:
                self.events.append((round(self.t - 100.0, 1), event))
            self.t += 0.1
        return self


class BatteryWatchTest(WatchdogTestCase):
    def test_ok_battery_is_silent_and_known_after_the_hold(self):
        feed = Feed().hold(2.0, 3.9)
        self.assertIsNone(feed.watch.level)                      # not yet held 3 s
        feed.hold(1.5, 3.9)
        self.assertEqual(feed.watch.level, 'ok')
        self.assertEqual(feed.events, [])

    def test_low_is_journaled_after_three_seconds_with_volts_cell_and_percent(self):
        feed = Feed().hold(4.0, 3.9)                             # the drop starts at 4.0 s
        feed.hold(2.9, 3.45, remaining=40)
        self.assertEqual(feed.events, [])
        feed.hold(0.3, 3.45, remaining=40)
        self.assertEqual(len(feed.events), 1)
        when, event = feed.events[0]
        self.assertAlmostEqual(when, 7.0, delta=0.11)            # held 3 s
        self.assertEqual((event.level, event.journal_level), ('low', WARNING))
        self.assertEqual(event.text, 'Батарея низька: 10.35 В (3S оцінка, 3.45 В на банку), 40 %')
        self.assertEqual(feed.watch.level, 'low')

    def test_sag_flapping_across_the_threshold_is_not_journaled(self):
        feed = Feed().hold(4.0, 3.9)
        for _ in range(5):                                       # 2 s below, 1 s above, five times
            feed.hold(2.0, 3.45).hold(1.0, 3.6)
        self.assertEqual(feed.events, [])
        self.assertEqual(feed.watch.level, 'ok')

    def test_recovery_needs_the_hysteresis_and_the_hold(self):
        feed = Feed().hold(4.0, 3.9).hold(3.5, 3.45)
        self.assertEqual(feed.watch.level, 'low')
        feed.hold(10.0, 3.53)                                    # above 3.5 but inside the 0.05 V band
        self.assertEqual(feed.watch.level, 'low')
        self.assertEqual(len(feed.events), 1)
        feed.hold(3.5, 3.56, remaining=60)
        self.assertEqual(feed.watch.level, 'ok')
        event = feed.events[-1][1]
        self.assertEqual((event.level, event.journal_level), ('ok', INFO))
        self.assertEqual(event.text, 'Батарея: заряд відновився: 10.68 В (3S оцінка, 3.56 В на банку), 60 %')

    def test_critical_then_back_to_low(self):
        feed = Feed().hold(4.0, 3.9).hold(3.5, 3.25, remaining=8)
        event = feed.events[-1][1]
        self.assertEqual((event.level, event.journal_level), ('critical', CRITICAL))
        self.assertEqual(event.text, 'Батарея критично низька: 9.75 В (3S оцінка, 3.25 В на банку), 8 %')
        feed.hold(5.0, 3.33, remaining=13)                        # above 3.3, inside the band
        self.assertEqual(feed.watch.level, 'critical')
        feed.hold(3.5, 3.4, remaining=13)
        event = feed.events[-1][1]
        self.assertEqual((event.level, event.journal_level), ('low', WARNING))
        self.assertEqual(event.text, 'Батарея низька (заряд відновився з критичного): 10.20 В '
                                     '(3S оцінка, 3.40 В на банку), 13 %')

    def test_flapping_between_low_and_critical_still_warns(self):
        # review S5.3: each low <-> critical switch must not restart the hold, or nothing is ever shown
        feed = Feed().hold(4.0, 3.9)
        for _ in range(3):
            feed.hold(1.0, 3.32).hold(1.0, 3.28)                 # low, critical, low, ...
        self.assertEqual([e.level for _t, e in feed.events][:1], ['low'])     # the mildest seen during the hold
        self.assertAlmostEqual(feed.events[0][0], 7.0, delta=0.11)

    def test_first_reading_flapping_is_confirmed_after_the_hold(self):
        feed = Feed()
        for _ in range(3):
            feed.hold(1.0, 3.9).hold(1.0, 3.45)
        self.assertIsNotNone(feed.watch.level)

    def test_remaining_percent_has_its_own_hysteresis(self):
        feed = Feed().hold(4.0, 3.9, remaining=50).hold(3.5, 3.9, remaining=20)
        self.assertEqual(feed.watch.level, 'low')
        feed.hold(5.0, 3.9, remaining=21)                        # within 2 % of the threshold: still low
        self.assertEqual(feed.watch.level, 'low')
        feed.hold(3.5, 3.9, remaining=23)
        self.assertEqual(feed.watch.level, 'ok')

    def test_stale_data_makes_the_level_unknown_not_ok(self):
        feed = Feed().hold(4.0, 3.9)
        self.assertEqual(feed.watch.level, 'ok')
        feed.hold(0.5, 3.9, stale=True)
        self.assertFalse(feed.watch.fresh)
        self.assertIsNone(feed.watch.current())
        feed.hold(0.5, 3.9)
        self.assertEqual(feed.watch.current(), 'ok')             # fresh again: the confirmed level

    def test_remaining_percent_alone_makes_it_low(self):
        feed = Feed().hold(4.0, 3.9).hold(3.5, 3.8, remaining=15)
        self.assertEqual(feed.watch.level, 'low')
        self.assertEqual(feed.events[-1][1].journal_level, WARNING)

    def test_stale_or_missing_data_changes_nothing_and_restarts_the_hold(self):
        feed = Feed().hold(4.0, 3.9).hold(2.0, 3.45).hold(2.0, 3.45, stale=True).hold(2.0, 3.45)
        self.assertEqual(feed.events, [])                        # 2 + 2 s around the gap, never 3 s fresh
        self.assertEqual(feed.watch.level, 'ok')
        self.assertIsNone(feed.watch.update(TelemetrySnapshot(), feed.t))

    def test_measured_cells_are_named_as_such(self):
        feed = Feed()
        feed.hold(4.0, 3.9, cells_from='BATTERY_STATUS').hold(3.5, 3.45, cells_from='BATTERY_STATUS')
        self.assertIn('(3S, мін. банка 3.45 В)', feed.events[-1][1].text)

    def test_unknown_remaining_is_left_out(self):
        feed = Feed().hold(4.0, 3.9, remaining=None).hold(3.5, 3.45, remaining=None)
        self.assertEqual(feed.events[-1][1].text, 'Батарея низька: 10.35 В (3S оцінка, 3.45 В на банку)')

    def test_settings_hysteresis_and_hold(self):
        feed = Feed(TelemetrySettings(battery_hysteresis_v=0.0, battery_hold_s=1.0))
        feed.hold(1.5, 3.9).hold(1.2, 3.45).hold(1.2, 3.51)
        self.assertEqual([e.level for _t, e in feed.events], ['low', 'ok'])
        for bad in (dict(battery_hysteresis_v=-0.01), dict(battery_hysteresis_v=0.51),
                    dict(battery_hold_s=-1), dict(battery_hold_s=61)):
            with self.assertRaises(ValueError, msg=bad):
                TelemetrySettings(**bad).validate()

    def test_tooltips_are_ukrainian_with_range_default_and_new(self):
        from robot.settings import TELEMETRY_TOOLTIPS
        for key, needles in (('battery_hysteresis_v', ('0..0.5', '0.05', 'NEW')),
                             ('battery_hold_s', ('0..60', '3', 'NEW'))):
            for needle in needles:
                self.assertIn(needle, TELEMETRY_TOOLTIPS[key])


if __name__ == '__main__':
    unittest.main()
