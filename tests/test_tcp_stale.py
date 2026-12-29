"""S6.9.2: a TCP link that never comes back (robot1, 2026-12-12: after a Wi-Fi outage the socket stayed open, nothing
arrived for 38 s; a fresh run connected and heard no HEARTBEAT) and no backlog of old commands after an outage."""
import time

from tests import WatchdogTestCase
from tests.test_robot_link import LinkCase, wait_for


class StaleTcpTest(LinkCase):
    def _accepted(self, robot):
        return robot.transport.clients_accepted

    def test_server_that_stops_sending_is_left_and_reconnected(self):
        from robot.link import LinkState
        robot = self.robot('--quiet', listen='tcp:127.0.0.1:0')
        link, rec = self.open_link('tcp_client', '127.0.0.1', robot.port, tcp_stale_reconnect_s=2.0,
                                   tcp_side_connect_s=0.0)          # S12 R2: the side connections tested alone
        self.wait_state(link, LinkState.CONNECTED)
        self.assertEqual(self._accepted(robot), 1)
        robot.mute = True                                  # the robot's TCP server is stuck: open, silent
        t0 = time.perf_counter()
        self.assertTrue(wait_for(lambda: self._accepted(robot) >= 2, 6), rec.hint_codes())
        took = time.perf_counter() - t0
        self.assertGreaterEqual(took, 2.0)
        self.assertLess(took, 2.0 + link.settings.reconnect_min_s + 1.0)
        self.assertIn('tcp_stale', rec.hint_codes())
        robot.mute = False
        self.assertTrue(wait_for(lambda: link.state == LinkState.CONNECTED, 5), link.state)

    def test_connected_but_never_heard_is_reconnected(self):
        # the user's fresh run: «TCP … з'єднано, але немає HEARTBEAT 5 с», then silence until Ctrl+C
        robot = self.robot('--quiet', listen='tcp:127.0.0.1:0')
        robot.mute = True
        _link, rec = self.open_link('tcp_client', '127.0.0.1', robot.port, tcp_stale_reconnect_s=1.0,
                                    reconnect_min_s=0.5, reconnect_max_s=4.0)
        times = []
        last = [0]

        def accepted():
            if self._accepted(robot) > last[0]:
                last[0] = self._accepted(robot)
                times.append(time.perf_counter())
            return last[0] >= 4
        self.assertTrue(wait_for(accepted, 15), rec.hint_codes())
        gaps = [b - a for a, b in zip(times, times[1:])]
        # never heard: the backoff doubles (1 s stale + 0.5, + 1.0, + 2.0), no reconnect every stale_s forever
        self.assertGreater(gaps[-1] - gaps[0], 1.0, gaps)

    def test_why_nobody_answers_stays_readable_while_it_reconnects(self):
        """S17: the window reads the status a few times a second; the reason was replaced by «closing it» at once."""
        robot = self.robot('--quiet', listen='tcp:127.0.0.1:0')
        robot.mute = True
        link, rec = self.open_link('tcp_client', '127.0.0.1', robot.port, tcp_stale_reconnect_s=1.0, no_heartbeat_hint_s=1.0,
                                   reconnect_min_s=0.2, reconnect_max_s=0.4)
        self.assertTrue(wait_for(lambda: 'tcp_stale' in rec.hint_codes(), 5), rec.hint_codes())
        seen, end = set(), time.perf_counter() + 4
        while time.perf_counter() < end:
            seen.add(link.status().hint_code)
            time.sleep(0.02)
        self.assertEqual(seen, {'tcp_no_heartbeat'})
        self.assertGreaterEqual(self._accepted(robot), 3)
        self.assertEqual(rec.hint_codes(), ['tcp_no_heartbeat', 'tcp_stale'])      # each line once in the journal

    def test_one_socket_per_link_and_close_really_closes(self):
        from robot import link as link_mod
        made = []
        original = link_mod._TcpClient.__init__

        def spy(self, *args, **kwargs):
            original(self, *args, **kwargs)
            made.append(self)
        link_mod._TcpClient.__init__ = spy
        self.addCleanup(setattr, link_mod._TcpClient, '__init__', original)
        robot = self.robot('--quiet', listen='tcp:127.0.0.1:0')
        robot.mute = True
        link, _rec = self.open_link('tcp_client', '127.0.0.1', robot.port, tcp_stale_reconnect_s=1.0,
                                    reconnect_min_s=0.2)
        self.assertTrue(wait_for(lambda: len(made) >= 3, 8), len(made))
        open_now = [t for t in made if t.sock.fileno() != -1]
        self.assertLessEqual(len(open_now), 1)
        link.close()
        self.assertEqual([t for t in made if t.sock.fileno() != -1], [])

    def test_stale_reconnect_setting(self):
        from robot.settings import LINK_TOOLTIPS, LinkSettings
        self.assertEqual(LinkSettings().tcp_stale_reconnect_s, 5.0)
        self.assertEqual(LinkSettings().tcp_hold_silence_s, 1.0)          # S6.10.8 (was 0.7)
        for bad in (dict(tcp_stale_reconnect_s=-1), dict(tcp_stale_reconnect_s=601), dict(tcp_hold_silence_s=-0.1),
                    dict(tcp_hold_silence_s=11)):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    LinkSettings(**bad).validate()
        LinkSettings(tcp_stale_reconnect_s=0).validate()           # 0 = off
        for name in ('tcp_stale_reconnect_s', 'tcp_hold_silence_s'):
            self.assertTrue(LINK_TOOLTIPS[name].startswith('NEW.'))
            self.assertIn('(за замовчуванням)', LINK_TOOLTIPS[name])


class HoldUnitTest(WatchdogTestCase):
    """S6.9.2 review: what the hold and a forced neutral do, without sockets."""

    def _link(self, **kw):
        from robot.link import MavLink
        from robot.settings import LinkSettings
        from tools.mavlink_v2 import mavlink

        class Transport:
            def __init__(self):
                self.calls = []

            def send(self, data, droppable=False):
                self.calls.append(droppable)
                return True

            def close(self, abort=False):
                pass
        link = MavLink(LinkSettings(transport='tcp_client', host='127.0.0.1', port=1, **kw))
        self.addCleanup(link.close)
        link._transport = Transport()
        msg = mavlink.MAVLink_rc_channels_override_message(1, 1, 1500, *([65535] * 7), *([0] * 10))
        return link, msg

    def test_silent_robot_holds_only_teleop_and_never_a_forced_neutral(self):
        link, msg = self._link()
        link._last_target_rx = time.perf_counter() - 1.0                 # silent 1 s > 0.7 s
        self.assertTrue(link.control_hold())
        self.assertFalse(link.send(msg, hold=True))                      # teleop's stick command: held
        self.assertTrue(link.send(msg))                                  # the stand test's rest value: sent
        self.assertTrue(link.send(msg, hold=True, force=True))           # the neutral: sent, never dropped
        self.assertEqual(link._transport.calls, [True, False])
        self.assertEqual(link.status().control_held, 1)

    def test_heartbeat_only_robot_is_not_held_between_heartbeats(self):
        link, _msg = self._link()
        now = time.perf_counter()
        link._rx_gaps.extend((now - 5 + i, 1.0) for i in range(5))      # only a 1 Hz HEARTBEAT
        link._last_target_rx = now - 0.9
        self.assertFalse(link.control_hold())
        link._last_target_rx = now - 2.5                                 # 2.5 usual gaps: held
        self.assertTrue(link.control_hold())


RAMP_START, RAMP_PER_S = 0.2, 0.02           # throttle = 0.2 + 0.02 / s: the PWM tells when it was sent


class OutageBacklogTest(WatchdogTestCase):
    """fake_robot over TCP, teleop driving with a throttle ramp; during the outage the robot neither reads nor sends
    (what the GCS sends waits in the TCP buffers and arrives at once when the outage ends) and refuses new
    connections. Every RC override the robot handles after the outage is dated from its PWM."""

    def _drive_through_outage(self, outage_s, settle_s):
        from tests.test_robot_identity import ReconnectScenarioTest
        from tests.test_teleop_tool import ARM, GUID, THR, ScriptedKeys
        helper = ReconnectScenarioTest('test_outage_remote_close_and_no_version_keep_the_verified_mapping')
        helper.addCleanup = self.addCleanup
        rig = helper._rig()
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        RcMappingStore(rig.folder).save(rig.key, RcMapping('direct', (
            ChannelMap(3, 'throttle', 1100, 1500, 1900), ChannelMap(1, 'steering', 1100, 1500, 1900)),
            verified=True, source='stand_test'))
        keys = ScriptedKeys([])
        thread, _result = rig.run(keys, '--expo-levels', '0,0,0')      # linear: the PWM dates the command
        self.addCleanup(lambda: (keys.script.append((0.0, 'q')), thread.join(15)))
        self.assertTrue(wait_for(lambda: 'мапінг каналів RC (перевірка на підставці' in rig.text(), 15), rig.text())
        rig.fake.set_axis(GUID, ARM, 1.0)
        self.assertTrue(wait_for(lambda: 'керування дозволено (програмний ARM)' in rig.text(), 5), rig.text())
        t_start = time.perf_counter()
        rig.robot.override_log = []

        def ramp():
            rig.fake.set_axis(GUID, THR, min(1.0, RAMP_START + RAMP_PER_S * (time.perf_counter() - t_start)))
        while time.perf_counter() - t_start < 2.0:
            ramp()
            time.sleep(0.02)
        rig.robot.outage(outage_s)
        t_end = time.perf_counter() + outage_s
        while time.perf_counter() < t_end + settle_s:
            ramp()
            time.sleep(0.02)
        log = list(rig.robot.override_log)

        def age(t, pwm):
            return t - (t_start + ((pwm - 1500) / 400.0 - RAMP_START) / RAMP_PER_S)
        # the stick's own dead zone shifts every value by the same amount: the age before the outage is the zero
        before = sorted(age(t, ch[2]) for t, ch in log if t < t_end - outage_s and ch[2] > 1500)
        bias = before[len(before) // 2]
        after = [(t, ch[2]) for t, ch in log if t >= t_end]      # chan3 = throttle
        stale = [(round(t - t_end, 3), pwm, round(age(t, pwm) - bias, 1)) for t, pwm in after
                 if age(t, pwm) - bias > 1.0]
        return rig, after, stale

    def test_long_outage_no_old_commands_after_recovery(self):
        rig, after, stale = self._drive_through_outage(15.0, 8.0)
        self.assertTrue(after, rig.text()[-3000:])
        stale = [s for s in stale if s[1] != 1500]     # trim cannot be dated (fresh after a reconnect: reconfirm)
        self.assertEqual(stale, [], 'old RC overrides after a 15 s outage: {} (first {}, oldest {} s)'.format(
            len(stale), stale[:3], max((s[2] for s in stale), default=0)))
        self.assertGreater(after[-1][1], 1600)                  # the sticks drive again with fresh values

    def test_short_outage_backlog_is_small_and_ends_with_trim(self):
        rig, after, stale = self._drive_through_outage(2.0, 3.0)
        driving = [s for s in stale if s[1] != 1500]
        self.assertLessEqual(len(driving), 25, 'old driving overrides after a 2 s outage: {}'.format(driving[:5]))
        if stale:
            self.assertEqual(stale[-1][1], 1500, stale)          # the backlog's newest is trim
        self.assertGreater(after[-1][1], 1600)
