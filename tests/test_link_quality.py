"""S6.4: link quality good / poor / bad for the operator (robot/link_quality.py), with hysteresis and holds;
teleop shows the grade and the main reason and journals grade changes."""
import dataclasses
import time

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot


def status(**kw):
    from robot.link import LinkState, LinkStatus
    base = dict(state=LinkState.CONNECTED, state_age_s=10.0, transport='udp_client', address='x:1',
                heartbeat_age_s=0.3, loss_window=0.0, rtt_median_s=0.01, rtt_p95_s=0.02, rx_silence_s=0.05,
                rx_gap_max_window_s=0.15, rx_window_packets=200)
    base.update(kw)
    return LinkStatus(**base)


class GradeTest(WatchdogTestCase):
    def quality(self, **kw):
        from robot.link_quality import LinkQuality
        from robot.settings import LinkQualitySettings
        return LinkQuality(LinkQualitySettings(**kw))

    def test_good_poor_bad_with_reasons(self):
        q = self.quality()
        change = q.update(status(), 0.0)
        self.assertEqual((change.old, change.new), (None, 'good'))
        self.assertEqual(q.text(), "Зв'язок добрий")
        q = self.quality(quality_worse_hold_s=0)
        q.update(status(rtt_median_s=0.9, loss_window=0.12), 0.0)
        self.assertEqual(q.grade, 'poor')
        self.assertEqual(q.text(), "Зв'язок поганий: RTT 900 мс, втрати 12 %")
        q.update(status(rtt_median_s=0.9, loss_window=0.2), 1.0)
        self.assertEqual(q.grade, 'bad')
        self.assertEqual(q.reasons[0].metric, 'loss')                  # the worst first
        self.assertTrue(q.text().startswith("Зв'язок дуже поганий: втрати 20 %"))

    def test_loss_needs_a_sample(self):
        # measured: right after connecting, 9 lost of 71 (13 %) on `mid` (2 %) made the grade bad
        from robot.link_quality import LOSS_MIN_PACKETS
        q = self.quality()
        q.update(status(loss_window=0.13, rx_window_packets=LOSS_MIN_PACKETS - 1), 1.0)
        self.assertEqual(q.grade, 'good')
        q = self.quality()
        q.update(status(loss_window=0.13, rx_window_packets=LOSS_MIN_PACKETS), 1.0)
        self.assertEqual(q.grade, 'poor')

    def test_lost_link_is_bad(self):
        from robot.link import LinkState
        q = self.quality()
        q.update(status(state=LinkState.LOST, heartbeat_age_s=3.5, rx_silence_s=3.5), 0.0)
        self.assertEqual(q.grade, 'bad')

    def test_no_link_no_grade(self):
        from robot.link import LinkState
        q = self.quality()
        self.assertIsNone(q.update(status(state=LinkState.CONNECTING), 0.0))
        self.assertIsNone(q.grade)

    def test_no_grade_before_the_first_rtt(self):
        # measured: on `bad` the first seconds after connecting showed «добрий» until an RTT sample came
        q = self.quality()
        self.assertIsNone(q.update(status(rtt_median_s=None, rtt_p95_s=None), 0.0))
        self.assertIsNone(q.grade)
        self.assertEqual(q.update(status(rtt_median_s=None, rx_silence_s=0.8), 0.1).new, 'bad')   # silence: graded

    def test_holds_and_hysteresis_stop_flapping(self):
        q = self.quality()                                              # worse after 0.2 s, better after 3 s
        q.update(status(), 0.0)
        t, changes = 0.0, []
        for i in range(200):                                            # RTT flaps 0.55 <-> 0.65 every 0.1 s
            t += 0.1
            c = q.update(status(rtt_median_s=0.65 if i % 2 else 0.55), t)
            if c:
                changes.append((round(t, 1), c.new))
        # the first poor sample at 0.2 s held 0.2 s: poor at 0.4 s; 0.55 >= 0.6 x 0.8 keeps it poor (hysteresis)
        self.assertEqual(changes, [(0.4, 'poor')])
        for _ in range(29):                                             # 2.9 s of good values: still poor
            t += 0.1
            q.update(status(rtt_median_s=0.3), t)
        self.assertEqual(q.grade, 'poor')
        t += 0.2
        self.assertEqual(q.update(status(rtt_median_s=0.3), t).new, 'good')

    def test_silence_makes_it_bad_within_a_second(self):
        q = self.quality()
        q.update(status(), 0.0)
        t = 0.0
        while q.grade != 'bad':
            t += 0.04
            q.update(status(rx_silence_s=t), t)                         # an outage from t = 0
            self.assertLess(t, 1.0)
        self.assertLessEqual(t, 0.5 + 0.2 + 0.04 + 1e-9)

    def test_settings_validated_and_documented(self):
        from robot.settings import LINK_QUALITY_TOOLTIPS, LinkQualitySettings
        with self.assertRaises(ValueError):
            LinkQualitySettings(quality_rtt_poor_s=2.0, quality_rtt_bad_s=1.0).validate()
        with self.assertRaises(ValueError):
            LinkQualitySettings(quality_loss_bad=1.5).validate()
        names = [f.name for f in dataclasses.fields(LinkQualitySettings)]
        self.assertEqual(sorted(LINK_QUALITY_TOOLTIPS), sorted(names))
        for name, tip in LINK_QUALITY_TOOLTIPS.items():
            self.assertTrue(tip.startswith('NEW.'), name)
            self.assertIn('Діапазон', tip, name)
            self.assertIn('(за замовчуванням)', tip, name)
            self.assertRegex(tip, '[а-яіїєґ]', name)


class LinkStatusFieldsTest(WatchdogTestCase):
    def test_silence_gap_and_rtt_p95(self):
        from robot.link import LinkState, MavLink
        from robot.settings import LinkSettings
        robot = start_robot('--outage', '3:1.5')
        self.addCleanup(robot.stop)
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=robot.port,
                                    timesync_interval_s=0.2)).start()
        self.addCleanup(link.close)
        deadline = time.perf_counter() + 5
        while link.state != LinkState.CONNECTED and time.perf_counter() < deadline:
            time.sleep(0.05)
        time.sleep(1.0)
        s = link.status()
        self.assertLess(s.rx_silence_s, 0.3)
        self.assertIsNotNone(s.rtt_p95_s)
        self.assertGreaterEqual(s.rtt_p95_s, s.rtt_median_s)
        time.sleep(max(0.0, 3.0 + 1.0 - (time.perf_counter() - robot.t_start)))     # 1 s into the outage
        self.assertGreater(link.status().rx_silence_s, 0.8)
        time.sleep(1.5)
        s = link.status()
        self.assertLess(s.rx_silence_s, 0.3)
        self.assertGreater(s.rx_gap_max_window_s, 1.4)


class ProfileCalibrationTest(WatchdogTestCase):
    """Defaults on the S6.1 profiles (fake_robot, our link, 12 s each): good -> good, mid -> good / poor,
    bad / lte_weak -> poor / bad, an outage -> bad within 1 s."""

    def grades(self, *robot_args, seconds=12.0, outage_at=None):
        from robot.link import LinkState, MavLink
        from robot.link_quality import LinkQuality
        from robot.settings import LinkSettings
        robot = start_robot(*robot_args)
        self.addCleanup(robot.stop)
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=robot.port)).start()
        self.addCleanup(link.close)
        q = LinkQuality()
        deadline = time.perf_counter() + 8
        while link.state != LinkState.CONNECTED and time.perf_counter() < deadline:
            time.sleep(0.05)
        seen, bad_at = [], None
        start = time.perf_counter()
        while time.perf_counter() - start < seconds:
            now = time.perf_counter()
            q.update(link.status(), now)
            if q.grade is None:                            # not graded until the first RTT (S6.4)
                self.assertLess(now - start, 5.0, 'no grade 5 s after connecting')
            elif now - start > 3.0:
                seen.append(q.grade)
            if outage_at is not None and bad_at is None and q.grade == 'bad':
                bad_at = now - robot.t_start - outage_at
            time.sleep(0.04)
        return set(seen), bad_at

    def test_good(self):
        self.assertEqual(self.grades('--profile', 'good')[0], {'good'})

    def test_mid(self):
        self.assertLessEqual(self.grades('--profile', 'mid')[0], {'good', 'poor'})

    def test_bad(self):
        grades = self.grades('--profile', 'bad')[0]
        self.assertLessEqual(grades, {'poor', 'bad'})

    def test_lte_weak(self):
        grades = self.grades('--profile', 'lte_weak', '--outage-every', '0')[0]   # outages: the next test
        self.assertLessEqual(grades, {'poor', 'bad'})

    def test_outage_is_bad_within_a_second(self):
        _grades, bad_at = self.grades('--profile', 'good', '--outage', '6:3', seconds=8.0, outage_at=6.0)
        self.assertIsNotNone(bad_at)
        self.assertLess(bad_at, 1.0)


class TeleopQualityTest(WatchdogTestCase):
    """teleop shows the grade and the main reason; the journal gets each (held) grade change."""

    def test_status_and_journal(self):
        import types
        from tests.test_teleop import StubControl, StubJournal, StubLink, StubTelemetry
        from robot.settings import LinkQualitySettings, TeleopSettings
        from robot.teleop import Teleop
        link = StubLink()
        values = {'rtt_median_s': 0.01, 'loss_window': 0.0}
        base_status = link.status

        def status():
            s = vars(base_status())
            s.update(heartbeat_age_s=0.3, rtt_p95_s=0.02, rx_silence_s=0.05, rx_gap_max_window_s=0.1, rx_window_packets=200, **values)
            return types.SimpleNamespace(**s)
        link.status = status
        journal = StubJournal()
        teleop = Teleop(link, StubTelemetry(), journal, StubControl(), TeleopSettings(),
                        quality_settings=LinkQualitySettings())
        self.addCleanup(teleop.close)
        teleop.start()
        self.assertTrue(wait(lambda: teleop.status().link_quality == 'good', 2))
        self.assertEqual(teleop.status().link_quality_text, "Зв'язок добрий")
        values.update(rtt_median_s=0.9, loss_window=0.12)
        self.assertTrue(wait(lambda: teleop.status().link_quality == 'poor', 1.0))
        self.assertEqual(teleop.status().link_quality_text, "Зв'язок поганий: RTT 900 мс, втрати 12 %")
        links = [c for c in journal.calls if c[0] == 'add' and c[3] == 'link']
        self.assertEqual([c[2] for c in links], ["Зв'язок добрий", "Зв'язок поганий: RTT 900 мс, втрати 12 %"])
        self.assertEqual(links[1][1], 'ПОПЕРЕДЖЕННЯ')
        values.update(rtt_median_s=0.01, loss_window=0.0)
        time.sleep(2.0)
        self.assertEqual(teleop.status().link_quality, 'poor')                    # better only after 3 s
        self.assertTrue(wait(lambda: teleop.status().link_quality == 'good', 2.0))


def wait(pred, timeout):
    end = time.perf_counter() + timeout
    while time.perf_counter() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class QualityDocsTest(WatchdogTestCase):
    def test_documented(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'docs', 'robot_sim.md'), encoding='utf-8') as fh:
            sim = fh.read()
        self.assertIn('### Link quality grade for the operator (S6.4)', sim)
        from robot.settings import LINK_QUALITY_TOOLTIPS, LinkQualitySettings
        import dataclasses
        names = {f.name for f in dataclasses.fields(LinkQualitySettings)}
        self.assertEqual(set(LINK_QUALITY_TOOLTIPS), names)
        for name, tip in LINK_QUALITY_TOOLTIPS.items():
            self.assertTrue(tip.startswith('NEW.'), name)
            self.assertIn('Діапазон', tip, name)
            self.assertIn('(за замовчуванням)', tip, name)
