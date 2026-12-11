"""tools/link_impairment.py: outages (S5.4: a link cut for a while, at fixed times or switched at run time)."""
import argparse

from tests import WatchdogTestCase


class Clock:
    def __init__(self):
        self.t = 50.0

    def __call__(self):
        return self.t


class OutageTest(WatchdogTestCase):
    def test_outage_window_drops_everything_then_the_link_is_back(self):
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(outages=[(1.0, 2.0)], clock=clock)       # from 1 s to 3 s after creation
        passed = []
        for step in range(40):                                        # 4 s at 10 Hz
            clock.t = 50.0 + step * 0.1
            passed.append(imp.submit(step))
        self.assertTrue(all(passed[:10]))
        self.assertFalse(any(passed[10:30]))
        self.assertTrue(all(passed[30:]))
        self.assertEqual(imp.dropped, 20)
        self.assertEqual(imp.outage_dropped, 20)

    def test_blackout_switched_at_run_time(self):
        from tools.link_impairment import LinkImpairment
        imp = LinkImpairment()
        self.assertTrue(imp.active is False)
        imp.blackout = True
        self.assertTrue(imp.active)
        self.assertFalse(imp.submit('a'))
        imp.blackout = False
        self.assertTrue(imp.submit('b'))
        self.assertEqual(imp.pop_due(), ['b'])

    def test_blackout_also_drops_what_is_still_queued(self):
        # a cut cable loses what was in flight too: a delayed packet must not arrive after the cut began
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(delay_ms=400, clock=clock)
        imp.submit('in flight')
        imp.blackout = True
        clock.t += 1.0
        self.assertEqual(imp.pop_due(), [])

    def test_outage_option_and_pair(self):
        from tools.link_impairment import add_impairment_arguments, impairment_pair
        parser = argparse.ArgumentParser()
        add_impairment_arguments(parser)
        args = parser.parse_args(['--outage', '5:2', '--outage', '20:300'])
        self.assertEqual(args.outage, [(5.0, 2.0), (20.0, 300.0)])
        up, down = impairment_pair(args)
        self.assertEqual(up.outages, [(5.0, 2.0), (20.0, 300.0)])
        self.assertEqual(down.outages, up.outages)
        for bad in ('5', 'a:2', '5:-1', '-1:2'):
            with self.assertRaises(SystemExit):
                parser.parse_args(['--outage', bad])

    def test_a_short_window_between_polls_still_drops_what_was_in_flight(self):
        # review S5.4: the drop must not depend on a poll landing inside the window
        from tools.link_impairment import LinkImpairment
        clock = Clock()
        imp = LinkImpairment(delay_ms=400, outages=[(0.3, 0.01)], clock=clock)
        imp.submit('in flight at the cut')                          # t 0 -> released at 0.4
        clock.t += 0.35
        imp.submit('after the cut')                                 # released at 0.75
        clock.t += 1.0
        self.assertEqual(imp.pop_due(), ['after the cut'])
        self.assertEqual(imp.outage_dropped, 1)

    def test_not_finite_outage_values_are_refused(self):
        from tools.link_impairment import LinkImpairment, add_impairment_arguments
        parser = argparse.ArgumentParser()
        add_impairment_arguments(parser)
        for bad in ('nan:2', '5:nan', 'inf:2'):
            with self.assertRaises(SystemExit):
                parser.parse_args(['--outage', bad])
        with self.assertRaises(ValueError):
            LinkImpairment(outages=[(float('nan'), 1.0)])
