"""S7 C1: LOST from silence (no message at all for lost_after_s), not from the HEARTBEAT age alone; the journal's
«Зв'язок нестабільний» once per episode; journal times strictly increasing. Replays of the 2026-12-15 rides."""
import csv
import dataclasses
import datetime
import time
from pathlib import Path

from tests import WatchdogTestCase
from tests.test_telemetry import FakeLink

from robot.link import LinkState, MavLink, link_state
from robot.settings import LinkSettings

RIDES = Path(__file__).resolve().parent / 'data' / 'ride_2026-12-15_link.csv'


def ride_rows():
    with open(RIDES, encoding='utf-8') as f:
        return list(csv.DictReader(f))


def episodes(states, name):
    count, prev = 0, None
    for state in states:
        if state == name and prev != name:
            count += 1
        prev = state
    return count


def replay(rows, settings):
    """The recorded rows through the new rule. The HEARTBEAT age is not recorded: it is put just past the
    threshold the old rule used for the row's state (the worst case for the new rule)."""
    out, silence = [], 0.0
    for row in rows:
        if row['silence_ms']:
            silence = float(row['silence_ms']) / 1000.0
        hb_age = {'LOST': settings.lost_after_s + 0.5, 'DEGRADED': settings.degraded_after_s + 0.1}.get(
            row['link'], 0.2)
        if row['link'] in ('WAITING_HEARTBEAT', 'CONNECTING'):
            out.append(row['link'])
            continue
        out.append(link_state(silence, hb_age, settings).value)
    return out


class RuleTest(WatchdogTestCase):
    def test_heartbeats_lost_but_messages_flowing_is_degraded(self):
        s = LinkSettings()
        self.assertEqual(link_state(0.3, s.lost_after_s + 2, s), LinkState.DEGRADED)
        self.assertEqual(link_state(s.lost_after_s + 0.1, s.lost_after_s + 2, s), LinkState.LOST)
        self.assertEqual(link_state(0.1, s.degraded_after_s + 0.1, s), LinkState.DEGRADED)
        self.assertEqual(link_state(0.1, 0.5, s), LinkState.CONNECTED)

    def test_the_link_uses_the_rule(self):
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=9))
        now = time.perf_counter()
        with link._lock:
            link._last_hb = (now - 4.0,) + tuple(link._last_hb[1:]) if link._last_hb else (now - 4.0, None)
            link._last_target_rx = now - 0.2
            link._transport = object()
            link._hb_this_connection = True
            link._update_state(now)
            self.assertEqual(link._state, LinkState.DEGRADED)
            link._last_target_rx = now - 3.5
            link._update_state(now)
            self.assertEqual(link._state, LinkState.LOST)
            link._update_hint(now, None)
        self.assertIn('3.5 с', link._hint[1])
        self.assertIn('жодного повідомлення', link._hint[1])


class RideReplayTest(WatchdogTestCase):
    def test_the_six_false_losts_of_2026_12_15_disappear(self):
        s = LinkSettings()
        rows = ride_rows()
        for ride, old_losts in (('bucefal_try2', 4), ('bucefal_try3', 2)):
            part = [r for r in rows if r['ride'] == ride]
            with self.subTest(ride=ride):
                self.assertEqual(episodes([r['link'] for r in part], 'LOST'), old_losts)      # as recorded
                new = replay(part, s)
                self.assertEqual(episodes(new, 'LOST'), 0)
                self.assertEqual([n for r, n in zip(part, new) if r['link'] == 'LOST'],
                                 ['DEGRADED'] * sum(1 for r in part if r['link'] == 'LOST'))

    def test_a_real_silence_still_gives_lost(self):
        s = LinkSettings()
        part = [r for r in ride_rows() if r['ride'] == 'bucefal_try3'][:50]
        t0 = float(part[-1]['t'])
        silent = [dict(ride='x', t=str(t0 + k * 0.1), link='CONNECTED', silence_ms=str(k * 100))
                  for k in range(1, 40)]
        new = replay(part + silent, s)
        self.assertEqual(episodes(new, 'LOST'), 1)
        first = new.index('LOST') - len(part)
        self.assertAlmostEqual(first * 0.1 + 0.1, s.lost_after_s + 0.1, delta=0.11)


class JournalReplayTest(WatchdogTestCase):
    def test_one_unstable_line_per_episode_and_times_only_go_forward(self):
        from robot.journal import Journal
        s = LinkSettings()
        part = [r for r in ride_rows() if r['ride'] == 'bucefal_try2']
        states = replay(part, s)
        now = [0.0]
        base = datetime.datetime(2026, 12, 15, 12, 0, 0)
        link = FakeLink('ArduPilot')
        journal = Journal(link, monotonic=lambda: now[0], clock=lambda: base + datetime.timedelta(seconds=now[0]))
        self.addCleanup(journal.close)
        prev = None
        for row, state in zip(part, states):
            now[0] = float(row['t'])
            if prev is not None and state != prev:
                status = dataclasses.replace(link.status(), hb_interval_max_window_s=1.6)
                for fn in list(link.listeners.get('state', [])):
                    fn(LinkState[prev], LinkState[state], status)
            prev = state
        journal.close()
        entries = [e for e in journal.entries() if e.source == 'link']
        times = [e.time for e in journal.entries()]
        self.assertEqual(times, sorted(times))
        self.assertEqual(len(set(times)), len(times))                 # strictly increasing
        starts = [e for e in entries if e.text.startswith("Зв'язок нестабільний: короткі")]
        sums = [e for e in entries if e.text.startswith("Зв'язок нестабільний (підсумок)")]
        self.assertTrue(starts)
        self.assertTrue(sums)
        self.assertLessEqual(len(sums), len(starts))                  # a summary only after more flaps
        kinds = ['s' if e in starts else 'e' for e in entries if e in starts or e in sums]
        self.assertRegex(''.join(kinds), r'^(se?)+$')                 # a summary right after its own start
        self.assertLessEqual(len(starts), 12)                         # the old journal: 27 lines on this ride


class OutageTriggerTest(WatchdogTestCase):
    def test_an_outage_ending_in_degraded_still_counts_as_a_reconnect(self):
        # S7 C1: a message before the first HEARTBEAT ends LOST in DEGRADED; the configuration is still read
        # again (same robot or not) and the streams still checked, as after LOST -> CONNECTED
        import tempfile
        from robot import vehicle_config as vc
        from tests.test_vehicle_config import ParamLink
        from tests import robot_param_sets as sets
        link = ParamLink(sets.passthrough2())
        self.addCleanup(link.close)
        watch = vc.VehicleConfigWatch(link, None, cache=vc.ConfigCache(tempfile.mkdtemp()))
        reasons = []
        watch._request = reasons.append
        watch._on_state(LinkState.CONNECTED, LinkState.DEGRADED, None)
        watch._on_state(LinkState.DEGRADED, LinkState.CONNECTED, None)
        self.assertEqual(reasons, [])                                  # a flap: nothing to read
        watch._on_state(LinkState.DEGRADED, LinkState.LOST, None)
        watch._on_state(LinkState.LOST, LinkState.DEGRADED, None)
        watch._on_state(LinkState.DEGRADED, LinkState.CONNECTED, None)
        self.assertEqual(reasons, ['connected'])


class StaleVehicleStateTest(WatchdogTestCase):
    def test_an_old_heartbeat_makes_armed_and_mode_stale_while_degraded(self):
        # review: telemetry without HEARTBEATs keeps DEGRADED (not LOST), but armed / mode come only from the
        # HEARTBEAT: older than lost_after_s they must be marked stale (the robot may have disarmed meanwhile)
        from robot.link import vehicle_state_stale
        from robot.settings import LinkSettings
        s = LinkSettings()
        self.assertFalse(vehicle_state_stale('CONNECTED', 0.5, s))
        self.assertFalse(vehicle_state_stale('DEGRADED', 2.0, s))
        self.assertTrue(vehicle_state_stale('DEGRADED', 3.5, s))
        self.assertTrue(vehicle_state_stale('LOST', 0.5, s))
        self.assertTrue(vehicle_state_stale('DEGRADED', 0.5, s, hb_on_socket=False))
