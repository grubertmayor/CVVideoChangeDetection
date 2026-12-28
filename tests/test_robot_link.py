"""S1.3: robot.link.MavLink, the link core, against the in-process fake_robot on free ports."""
import socket
import threading
import time
import unittest

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot


def free_port(kind=socket.SOCK_DGRAM):
    with socket.socket(socket.AF_INET, kind) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class Recorder:
    """State changes, hints, targets and STATUSTEXT of a link, with their times."""

    def __init__(self, link):
        self.lock = threading.Lock()
        self.states, self.hints, self.targets, self.texts = [], [], [], []
        link.subscribe('state', lambda old, new, status: self._add(self.states, (old, new)))
        link.subscribe('hint', lambda code, text: self._add(self.hints, (code, text)))
        link.subscribe('target', lambda ident: self._add(self.targets, ident))
        link.subscribe('statustext', lambda sev, text, src: self._add(self.texts, text))

    def _add(self, items, value):
        with self.lock:
            items.append((time.perf_counter(), value))

    def state_time(self, state, after=0.0):
        with self.lock:
            return next((t for t, (_old, new) in self.states if new == state and t >= after), None)

    def hint_codes(self):
        with self.lock:
            return [code for _t, (code, _text) in self.hints]


def wait_for(cond, timeout, step=0.02):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        value = cond()
        if value:
            return value
        time.sleep(step)
    return cond()


class LinkCase(WatchdogTestCase):
    def open_link(self, transport, host, port, **settings):
        from robot.link import MavLink
        from robot.settings import LinkSettings
        link = MavLink(LinkSettings(transport=transport, host=host, port=port, **settings))
        rec = Recorder(link)
        link.start()
        self.addCleanup(link.close)
        return link, rec

    def robot(self, *args, listen='udp:127.0.0.1:0'):
        robot = start_robot(*args, listen=listen)
        self.addCleanup(robot.stop)
        return robot

    def wait_state(self, link, state, timeout=3.0):
        self.assertTrue(wait_for(lambda: link.state == state, timeout),
                        'state {} not reached in {} s (now {})'.format(state, timeout, link.state))


class TransportTest(LinkCase):
    def check_connected(self, link, rec):
        from robot.link import LinkState
        self.wait_state(link, LinkState.CONNECTED)
        status = link.status()
        self.assertEqual((status.target.sysid, status.target.compid), (1, 1))
        self.assertEqual(status.target.profile.name, 'Generic')
        self.assertEqual(status.target.autopilot_name, 'MAV_AUTOPILOT_GENERIC')
        self.assertEqual(status.target.type_name, 'MAV_TYPE_GROUND_ROVER')
        self.assertEqual(status.target.mavlink_version, 2)
        self.assertIs(status.armed, False)
        self.assertEqual(status.mode_name, 'MANUAL')
        self.assertEqual([new for _t, (_o, new) in rec.states][:3],
                         [LinkState.CONNECTING, LinkState.WAITING_HEARTBEAT, LinkState.CONNECTED])
        self.assertEqual(len(rec.targets), 1)

    def test_udp_client(self):
        robot = self.robot()
        self.check_connected(*self.open_link('udp_client', '127.0.0.1', robot.port))

    def test_udp_listen(self):
        port = free_port()
        link, rec = self.open_link('udp_listen', '127.0.0.1', port)
        self.robot('--push', 'udp:127.0.0.1:{}'.format(port), listen=None)
        self.check_connected(link, rec)

    def test_tcp_client(self):
        robot = self.robot(listen='tcp:127.0.0.1:0')
        self.check_connected(*self.open_link('tcp_client', '127.0.0.1', robot.port))


class Injector:
    def __init__(self, port):
        from tools.mavlink_v2 import mavlink
        self.mavlink = mavlink
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addr = ('127.0.0.1', port)
        self.mav = {}

    def heartbeat(self, sysid, compid, mav_type, autopilot, seq):
        mav = self.mav.setdefault((sysid, compid), self.mavlink.MAVLink(None, srcSystem=sysid, srcComponent=compid))
        mav.seq = seq
        msg = self.mavlink.MAVLink_heartbeat_message(mav_type, autopilot, 0, 0, 4, 3)
        self.sock.sendto(msg.pack(mav), self.addr)

    def close(self):
        self.sock.close()


class TargetSelectionTest(LinkCase):
    def setUp(self):
        super().setUp()
        from tools.mavlink_v2 import mavlink
        self.m = mavlink
        self.port = free_port()
        self.inject = Injector(self.port)
        self.addCleanup(self.inject.close)

    def other_heartbeats(self, rounds):
        m = self.m
        for i in range(rounds):          # sparse sequence numbers, as packets forwarded by an autopilot
            self.inject.heartbeat(255, 190, m.MAV_TYPE_GCS, m.MAV_AUTOPILOT_INVALID, seq=(i * 40) % 256)
            # a companion that fills in the autopilot field must not be taken for the vehicle either
            self.inject.heartbeat(1, 191, m.MAV_TYPE_ONBOARD_CONTROLLER, m.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                  seq=(i * 25) % 256)
            time.sleep(0.05)

    def test_other_gcs_and_companion_are_not_the_target_and_not_loss(self):
        from robot.link import LinkState
        link, _rec = self.open_link('udp_listen', '127.0.0.1', self.port)
        self.other_heartbeats(5)                            # heard before the vehicle
        self.robot('--push', 'udp:127.0.0.1:{}'.format(self.port), listen=None)
        self.wait_state(link, LinkState.CONNECTED)
        self.other_heartbeats(5)
        time.sleep(0.5)
        status = link.status()
        self.assertEqual((status.target.sysid, status.target.compid), (1, 1))
        self.assertEqual(status.loss_total, 0.0)
        self.assertEqual(status.loss_window, 0.0)
        others = {(o.sysid, o.compid): o for o in status.other_sources}
        self.assertEqual(set(others), {(255, 190), (1, 191)})
        self.assertTrue(others[(255, 190)].is_gcs)
        self.assertFalse(others[(1, 191)].is_gcs)
        self.assertEqual(others[(255, 190)].received, 10)
        self.assertGreater(others[(255, 190)].seq_gaps, 0)
        self.assertEqual([(v.sysid, v.compid) for v in status.vehicles], [(1, 1)])

    def test_configured_sysid_is_chosen_among_several_vehicles(self):
        from robot.link import LinkState
        link, _rec = self.open_link('udp_listen', '127.0.0.1', self.port, target_sysid=1)
        for i in range(3):                                  # another vehicle, sysid 7, answers first
            self.inject.heartbeat(7, 1, self.m.MAV_TYPE_GROUND_ROVER, self.m.MAV_AUTOPILOT_ARDUPILOTMEGA, seq=i)
        self.robot('--push', 'udp:127.0.0.1:{}'.format(self.port), listen=None)
        self.wait_state(link, LinkState.CONNECTED)
        status = link.status()
        self.assertEqual(status.target.sysid, 1)
        self.assertEqual({v.sysid for v in status.vehicles}, {1, 7})
        self.assertEqual([o.sysid for o in status.other_sources], [7])

    def test_hint_when_only_another_gcs_is_heard(self):
        link, rec = self.open_link('udp_listen', '127.0.0.1', self.port, no_heartbeat_hint_s=0.5)
        for i in range(10):
            self.inject.heartbeat(255, 190, self.m.MAV_TYPE_GCS, self.m.MAV_AUTOPILOT_INVALID, seq=i)
            time.sleep(0.1)
        status = link.status()
        self.assertEqual(status.hint_code, 'only_other_sources')
        self.assertIn('чути лише іншу наземну станцію', status.hint.lower())
        self.assertIn('255/190', status.hint)
        self.assertIsNone(status.target)
        self.assertIn('only_other_sources', rec.hint_codes())


class HeartbeatTimeoutTest(LinkCase):
    def test_udp_client_degraded_lost_and_back(self):
        from robot.link import LinkState
        robot = self.robot()
        port = robot.port
        link, rec = self.open_link('udp_client', '127.0.0.1', port)
        self.wait_state(link, LinkState.CONNECTED)
        time.sleep(0.3)
        robot.stop()
        last_hb = time.perf_counter() - link.status().heartbeat_age_s
        self.wait_state(link, LinkState.LOST, timeout=5)
        last_rx = time.perf_counter() - link.status().rx_silence_s     # S7 C1: LOST counts from the last message
        degraded = rec.state_time(LinkState.DEGRADED, after=last_hb)
        lost = rec.state_time(LinkState.LOST, after=last_hb)
        self.assertAlmostEqual(degraded - last_hb, 1.5, delta=0.3)
        self.assertAlmostEqual(lost - last_rx, 3.0, delta=0.3)
        self.assertEqual(link.status().hint_code, 'heartbeat_lost')
        self.robot(listen='udp:127.0.0.1:{}'.format(port))           # restarted on the same port
        self.wait_state(link, LinkState.CONNECTED, timeout=3)
        self.assertIsNone(link.status().hint_code)
        self.assertEqual(link.status().loss_total, 0.0)              # the restart is not counted as loss

    def test_tcp_reconnects_with_backoff(self):
        """After an outage a new TCP try starts every second while the last one may still be going on (Windows reports a
        refusal only after some 2 s). When the robot is back, two of them can connect within some 20 ms; a server for one
        client (this one) then drops the first and a third connection follows. So 2 or 3 connections are both right; what
        counts is: connected in time, the commands never pause, no connection is left over."""
        from robot.link import LinkState
        from tools.mavlink_v2 import mavlink
        robot = self.robot(listen='tcp:127.0.0.1:0')
        port = robot.port
        link, rec = self.open_link('tcp_client', '127.0.0.1', port)
        self.wait_state(link, LinkState.CONNECTED)
        t_stop = time.perf_counter()
        robot.stop()                                   # the socket closes: DEGRADED at once, reconnecting (S2.1)
        self.wait_state(link, LinkState.DEGRADED, timeout=1)
        self.assertLess(rec.state_time(LinkState.DEGRADED, after=t_stop) - t_stop, 0.5)
        self.assertTrue(link.status().reconnecting)
        self.assertTrue(wait_for(lambda: 'tcp_refused' in rec.hint_codes(), 3))
        self.assertIn('tcp_reset', rec.hint_codes())
        time.sleep(2.0)                                # backoff 0.5, 1, 2 s ...
        t_restart = time.perf_counter()
        robot = self.robot(listen='tcp:127.0.0.1:{}'.format(port))
        arrived, handle = [], robot._handle

        def heard(msg, now):
            if msg.get_type() == 'MANUAL_CONTROL':
                arrived.append(time.perf_counter())
            return handle(msg, now)

        robot._handle = heard
        ended = threading.Event()

        def sticks():
            while not ended.wait(0.04):                # 25 Hz, as teleop
                link.send(mavlink.MAVLink_manual_control_message(1, 0, 0, 0, 0, 0))

        sender = threading.Thread(target=sticks, daemon=True)
        sender.start()
        self.addCleanup(sender.join, 2)
        self.addCleanup(ended.set)
        self.wait_state(link, LinkState.CONNECTED, timeout=7)
        back = rec.state_time(LinkState.CONNECTED, after=t_restart) - t_restart
        self.assertLess(back, 5.0 + 1.5)               # at most one max backoff plus a heartbeat
        # the vehicle was heard before: LOST until the new socket brings a fresh HEARTBEAT, never
        # CONNECTING / WAITING_HEARTBEAT again
        with rec.lock:
            after = [new for t, (_old, new) in rec.states if t >= t_stop]
        self.assertEqual(after[:2], [LinkState.DEGRADED, LinkState.LOST])
        self.assertEqual(after[-1], LinkState.CONNECTED)
        self.assertNotIn(LinkState.CONNECTING, after)
        self.assertNotIn(LinkState.WAITING_HEARTBEAT, after)
        time.sleep(1.3)                                # a second heartbeat on the new connection
        status = link.status()
        self.assertLess(status.hb_interval_max_s, 1.5)  # the outage is not one long heartbeat interval
        self.assertIn(status.connects, (2, 3))
        self.assertEqual((status.target.sysid, status.target.compid), (1, 1))
        self.assertIsNone(status.hint_code)
        self.assertGreater(len(arrived), 25)
        self.assertLess(max(b - a for a, b in zip(arrived, arrived[1:])), 0.5)      # below the robot's own timeout
        accepted = robot.transport.clients_accepted
        time.sleep(1.5)                                # longer than the time between two tries: nobody else comes
        self.assertEqual((robot.transport.clients_accepted, link.status().connects), (accepted, status.connects))
        self.assertTrue(robot.transport.connected and link.state == LinkState.CONNECTED)
        with self.assertRaises(BlockingIOError):       # and none waits at the door
            robot.transport.server.accept()


class QualityTest(LinkCase):
    def fast_attitude(self, link):
        from tools.mavlink_v2 import mavlink
        link.command(mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, mavlink.MAVLINK_MSG_ID_ATTITUDE, 20000,
                     timeout=0.5, attempts=8)

    def test_loss_window_resets_after_reconnect(self):
        """S11 A3: after an outage the old loss window must not be reported as current loss."""
        from robot.link import LinkState
        robot = self.robot('--loss', '0.4', '--seed', '7')
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port)
        self.wait_state(link, LinkState.CONNECTED, timeout=8)     # S17: a few answered numbers, not the first HEARTBEAT
        self.fast_attitude(link)
        time.sleep(3)
        before = link.status()
        self.assertIsNotNone(before.loss_window)
        self.assertGreater(before.loss_window, 0.2)
        port = robot.port
        robot.stop()
        self.wait_state(link, LinkState.LOST, timeout=5)
        time.sleep(0.5)
        self.robot('--loss', '0.0', listen='udp:127.0.0.1:{}'.format(port))
        self.wait_state(link, LinkState.CONNECTED, timeout=8)
        # give it a moment to receive clean packets on the fresh connection
        time.sleep(1.5)
        after = link.status()
        # the outage gap itself must not become "sequence loss", and old pre-outage
        # loss must not be shown as the current window after reconnect
        self.assertIsNotNone(after.loss_window)
        self.assertLess(after.loss_window, 0.05,
                        'stale pre-outage loss leaked into post-reconnect window: {}'.format(after.loss_window))

    def test_clean_link_has_no_loss_and_rates(self):
        from robot.link import LinkState
        robot = self.robot()
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port)
        self.wait_state(link, LinkState.CONNECTED)
        self.fast_attitude(link)
        time.sleep(2.5)
        status = link.status()
        self.assertEqual(status.loss_total, 0.0)
        self.assertEqual(status.loss_window, 0.0)
        self.assertEqual(status.bad_data, 0)
        self.assertGreater(status.rx_msgs_per_s, 50)
        self.assertGreater(status.rx_bytes_per_s, 1000)
        self.assertGreater(status.tx_bytes_per_s, 0)
        self.assertLess(status.hb_interval_max_s, 1.3)

    def test_loss_20_percent_is_measured(self):
        from robot.link import LinkState
        robot = self.robot('--loss', '0.2', '--seed', '5')
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port)
        self.wait_state(link, LinkState.CONNECTED)
        self.fast_attitude(link)
        time.sleep(4)
        status = link.status()
        self.assertGreater(status.received, 150)
        self.assertAlmostEqual(status.loss_total, 0.2, delta=0.05)
        self.assertAlmostEqual(status.loss_window, 0.2, delta=0.05)

    def test_rtt_from_timesync_is_twice_the_delay(self):
        from robot.link import LinkState
        robot = self.robot('--delay-ms', '100')
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port, timesync_interval_s=0.5)
        self.wait_state(link, LinkState.CONNECTED)
        wait_for(lambda: link.status().rtt_median_s is not None and len(robot.rx_counts) and
                 robot.rx_counts.get('TIMESYNC', 0) >= 4, 5)
        time.sleep(0.4)
        status = link.status()
        self.assertEqual(status.rtt_source, 'TIMESYNC')
        self.assertAlmostEqual(status.rtt_last_s, 0.2, delta=0.04)
        self.assertAlmostEqual(status.rtt_median_s, 0.2, delta=0.04)
        self.assertLess(status.rtt_max_s, 0.24)

    def test_rtt_falls_back_to_command_ack(self):
        from robot.link import LinkState
        from tools.mavlink_v2 import mavlink
        robot = self.robot('--no-timesync', '--delay-ms', '50')
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port, timesync_interval_s=0.3)
        self.wait_state(link, LinkState.CONNECTED)
        self.assertIsNone(link.status().rtt_source)          # n/a before any reply
        link.command(mavlink.MAV_CMD_REQUEST_MESSAGE, mavlink.MAVLINK_MSG_ID_SYS_STATUS)
        status = link.status()
        self.assertEqual(status.rtt_source, 'COMMAND_ACK')
        self.assertAlmostEqual(status.rtt_last_s, 0.1, delta=0.04)


class CommandTest(LinkCase):
    def test_command_ack_and_retries(self):
        from robot.link import CommandTimeout, LinkState
        from tools.mavlink_v2 import mavlink
        robot = self.robot()
        link, rec = self.open_link('udp_client', '127.0.0.1', robot.port)
        self.wait_state(link, LinkState.CONNECTED)
        ack = link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
        self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)
        self.assertTrue(wait_for(lambda: link.status().armed, 2.5))
        self.assertEqual(link.command(mavlink.MAV_CMD_NAV_TAKEOFF).result, mavlink.MAV_RESULT_UNSUPPORTED)
        self.assertTrue(wait_for(lambda: any('Armed' in text for _t, text in rec.texts), 1))
        robot.stop()
        t0 = time.perf_counter()
        with self.assertRaises(CommandTimeout):
            link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, timeout=0.3, attempts=3)
        self.assertAlmostEqual(time.perf_counter() - t0, 0.9, delta=0.2)

    def test_lost_commands_are_resent(self):
        from robot.link import LinkState
        from tools.mavlink_v2 import mavlink
        # 30 % loss each way: an attempt gets its ACK with p = 0.49; 15 attempts all fail with p < 1e-4
        robot = self.robot('--loss', '0.3', '--seed', '2')
        link, _rec = self.open_link('udp_client', '127.0.0.1', robot.port)
        self.wait_state(link, LinkState.CONNECTED, timeout=6)
        for _i in range(5):
            ack = link.command(mavlink.MAV_CMD_REQUEST_MESSAGE, mavlink.MAVLINK_MSG_ID_SYS_STATUS,
                               timeout=0.3, attempts=15)
            self.assertEqual(ack.result, mavlink.MAV_RESULT_ACCEPTED)


class RobustnessTest(LinkCase):
    def test_close_is_quick_with_the_robot_gone(self):
        from tools.mavlink_v2 import mavlink
        cases = [('udp_client', free_port()), ('udp_listen', free_port()),
                 ('tcp_client', free_port(socket.SOCK_STREAM))]
        for transport, port in cases:
            with self.subTest(transport=transport):
                link, _rec = self.open_link(transport, '127.0.0.1', port)
                time.sleep(1.2)                           # heartbeats to nobody, TCP refused and retried
                self.assertIs(link.send(mavlink.MAVLink_heartbeat_message(6, 8, 0, 0, 4, 3)),
                              transport == 'udp_client')
                t0 = time.perf_counter()
                link.close()
                self.assertLess(time.perf_counter() - t0, 1.0)
                self.assertFalse(link._thread.is_alive())
                self.assertEqual(link.state.value, 'DISCONNECTED')

    def test_send_never_raises(self):
        from tools.mavlink_v2 import mavlink
        link, _rec = self.open_link('udp_client', '127.0.0.1', free_port())
        time.sleep(0.3)
        bad = mavlink.MAVLink_heartbeat_message('not a number', 8, 0, 0, 4, 3)
        self.assertFalse(link.send(bad))
        self.assertEqual(link.status().send_errors, 1)

    def test_listener_errors_do_not_stop_the_link(self):
        from robot.link import LinkState
        robot = self.robot()
        from robot.link import MavLink
        from robot.settings import LinkSettings
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=robot.port))
        link.subscribe('message', lambda msg, t: 1 / 0)
        link.start()
        self.addCleanup(link.close)
        self.wait_state(link, LinkState.CONNECTED)


class HintTest(LinkCase):
    def wait_hint(self, link, code, timeout=3.0):
        self.assertTrue(wait_for(lambda: link.status().hint_code == code, timeout),
                        'hint {} not shown, got {!r}'.format(code, link.status().hint))
        return link.status().hint

    def test_udp_client_without_heartbeat(self):
        link, _rec = self.open_link('udp_client', '127.0.0.1', free_port(), no_heartbeat_hint_s=0.5)
        hint = self.wait_hint(link, 'udp_no_heartbeat')
        self.assertIn('tailscale ping 127.0.0.1', hint)
        self.assertIn('порт', hint)

    def test_udp_listen_silent(self):
        link, _rec = self.open_link('udp_listen', '127.0.0.1', free_port(), no_heartbeat_hint_s=0.5)
        self.assertIn('брандмауер', self.wait_hint(link, 'udp_listen_silent'))

    def test_tcp_refused(self):
        from robot.link import LinkState
        link, _rec = self.open_link('tcp_client', '127.0.0.1', free_port(socket.SOCK_STREAM))
        self.assertIn('відхилено', self.wait_hint(link, 'tcp_refused'))
        self.assertEqual(link.state, LinkState.CONNECTING)

    def test_address_not_resolved(self):
        link, _rec = self.open_link('udp_client', 'no-such-host.invalid', 14550)
        self.assertIn('no-such-host.invalid', self.wait_hint(link, 'resolve_failed', timeout=10))


class ProfilesTest(WatchdogTestCase):
    def test_identification_and_mode_names(self):
        from robot import profiles
        from tools.mavlink_v2 import mavlink
        ap = profiles.identify(mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, mavlink.MAV_TYPE_GROUND_ROVER)
        self.assertEqual(ap.name, 'ArduPilot')
        self.assertEqual([ap.mode_name(m) for m in (0, 4, 15, 10, 99)], ['MANUAL', 'HOLD', 'GUIDED', 'AUTO', '99'])
        self.assertEqual((ap.manual_mode, ap.hold_mode), (0, 4))
        px4 = profiles.identify(mavlink.MAV_AUTOPILOT_PX4, mavlink.MAV_TYPE_GROUND_ROVER)
        self.assertEqual((px4.name, px4.mode_name(65536)), ('PX4', '65536'))
        generic = profiles.identify(mavlink.MAV_AUTOPILOT_GENERIC, mavlink.MAV_TYPE_GROUND_ROVER)
        self.assertEqual((generic.name, generic.mode_name(0), generic.mode_name(1)), ('Generic', 'MANUAL', 'HOLD'))
        self.assertTrue(profiles.is_armed(mavlink.MAV_MODE_FLAG_SAFETY_ARMED | 1))
        self.assertFalse(profiles.is_armed(mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED))


class SettingsTest(WatchdogTestCase):
    def test_connection_strings(self):
        from robot.settings import parse_connection
        cases = {
            'udp_client 10.0.0.5 14550': ('udp', '10.0.0.5', 14550),
            'tcp:127.0.0.1:5762': ('tcp_client', '127.0.0.1', 5762),
            'udpout:127.0.0.1:14560': ('udp', '127.0.0.1', 14560),
            'udpin:0.0.0.0:14550': ('udp_listen', '', 14550),
            'udp:14550': ('udp_listen', '', 14550),
            'udpin:127.0.0.1:14560': ('udp_listen', '127.0.0.1', 14560),
            'udp_listen 10.0.0.5 14550': ('udp_listen', '10.0.0.5', 14550),    # S17: the robot's address
        }
        for spec, expected in cases.items():
            s = parse_connection(spec)
            self.assertEqual((s.transport, s.host, s.port), expected, spec)
        self.assertEqual(parse_connection('tcp:h:1', gcs_compid=190).gcs_compid, 190)
        for bad in ('serial:COM3', 'udp_client host', 'tcp:host:x', 'udp_client h 70000'):
            with self.assertRaises(ValueError, msg=bad):
                parse_connection(bad)

    def test_defaults(self):
        from robot.settings import LinkSettings
        s = LinkSettings()
        self.assertEqual((s.degraded_after_s, s.lost_after_s), (1.5, 3.0))
        # S7 C2: our GCS HEARTBEAT at 2 Hz (was 1 Hz): ArduPilot's GCS failsafe sees us through 18 % loss bursts
        self.assertEqual((s.gcs_heartbeat_hz, s.heartbeat_interval_s), (2.0, 0.5))
        for bad in (0.1, 20.0):
            with self.assertRaises(ValueError):
                LinkSettings(gcs_heartbeat_hz=bad).validate()
        self.assertEqual((s.reconnect_min_s, s.reconnect_max_s), (0.5, 1.0))        # S12 B6: the cap was 5 s
        self.assertEqual((s.gcs_sysid, s.gcs_compid), (255, 25))
        with self.assertRaises(ValueError):
            LinkSettings(transport='pigeon').validate()
        with self.assertRaises(ValueError):
            LinkSettings(degraded_after_s=3, lost_after_s=2).validate()


if __name__ == '__main__':
    unittest.main()
