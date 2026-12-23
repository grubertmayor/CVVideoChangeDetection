"""S2.1: a dead link shows LOST (also while TCP reconnects) and no frozen values.

Seen by the user on ArduPilot SITL over TCP: SITL killed at +18 s, then 42 s of
`CONNECTING  HB age 42.96 s ... RTT 2 ms  rx 25 msg/s  armed no  mode MANUAL`."""
import time
import unittest

from tests.test_robot_link import LinkCase, wait_for


class DeadLinkCase(LinkCase):
    def kill_and_check(self, transport, listen):
        from robot.link import LinkState
        robot = self.robot(listen=listen)
        port = robot.port
        link, rec = self.open_link(transport, '127.0.0.1', port)
        self.wait_state(link, LinkState.CONNECTED)
        self.assertTrue(wait_for(lambda: link.status().rtt_last_s is not None, 3))
        alive = link.status()
        self.assertTrue(wait_for(lambda: link.status().rx_msgs_per_s > 5, 2))
        alive = link.status()
        self.assertFalse(alive.vehicle_state_stale)
        self.assertFalse(alive.reconnecting)
        armed, mode = alive.armed, alive.mode_name

        # Stop between heartbeats, when other traffic still arrives (the S7 silence rule).
        self.assertTrue(wait_for(lambda: (s := link.status()).heartbeat_age_s > 0.45 and s.rx_silence_s < 0.15, 3))
        t_stop = time.perf_counter()
        robot.stop()
        self.wait_state(link, LinkState.LOST, timeout=5)
        lost_at = wait_for(lambda: rec.state_time(LinkState.LOST, after=t_stop), 1)
        self.assertIsNotNone(lost_at)
        # State and callback are published separately. Measure the same 300 ms deadline
        # against the last target packet, including packets in flight at stop().
        stamp = time.perf_counter()
        status = link.status()
        last_rx = stamp - status.rx_silence_s
        self.assertGreaterEqual(status.rx_silence_s, 3.0)
        self.assertLess(lost_at - last_rx, 3.0 + 0.3)
        # never back to CONNECTING / WAITING_HEARTBEAT once the vehicle was heard
        with rec.lock:
            after = [new for t, (_old, new) in rec.states if t >= t_stop]
        self.assertNotIn(LinkState.CONNECTING, after)
        self.assertNotIn(LinkState.WAITING_HEARTBEAT, after)

        self.assertTrue(wait_for(lambda: link.status().rx_msgs_per_s == 0, max(0.0, t_stop + 2.0 - time.perf_counter())),
                        'rx rate still {} 2 s after the robot stopped'.format(link.status().rx_msgs_per_s))
        dead = link.status()
        self.assertEqual(dead.rx_bytes_per_s, 0)
        self.assertEqual((dead.rtt_last_s, dead.rtt_median_s, dead.rtt_max_s), (None, None, None))
        self.assertEqual((dead.armed, dead.mode_name), (armed, mode))       # last known, but stale
        self.assertTrue(dead.vehicle_state_stale)
        time.sleep(0.5)
        later = link.status()
        self.assertGreater(later.vehicle_state_age_s, dead.vehicle_state_age_s + 0.4)
        self.assertAlmostEqual(later.vehicle_state_age_s, later.heartbeat_age_s, delta=0.05)

        t_restart = time.perf_counter()
        self.robot(listen=listen.replace(':0', ':{}'.format(port)))
        self.wait_state(link, LinkState.CONNECTED, timeout=7)
        self.assertTrue(wait_for(lambda: link.status().rtt_last_s is not None, 3))
        self.assertTrue(wait_for(lambda: link.status().rx_msgs_per_s > 5, 2.5))
        back = link.status()
        self.assertFalse(back.vehicle_state_stale)
        self.assertFalse(back.reconnecting)
        self.assertLess(back.vehicle_state_age_s, 1.5)
        time.sleep(1.3)
        self.assertLess(link.status().hb_interval_max_s, 1.5)       # the outage is not a heartbeat interval
        return link, rec, t_stop, t_restart, dead


class DeadLinkTest(DeadLinkCase):
    def test_tcp_shows_lost_while_reconnecting(self):
        from robot.link import LinkState
        link, rec, t_stop, _t_restart, dead = self.kill_and_check('tcp_client', 'tcp:127.0.0.1:0')
        self.assertTrue(dead.reconnecting)
        self.assertGreaterEqual(dead.reconnect_attempts, 1)
        self.assertIsNotNone(dead.reconnect_in_s)
        # the closed socket is known at once: DEGRADED without waiting degraded_after_s
        degraded = rec.state_time(LinkState.DEGRADED, after=t_stop)
        self.assertLess(degraded - t_stop, 0.5)
        self.assertEqual(link.status().connects, 2)

    def test_tcp_socket_gone_makes_vehicle_state_stale_at_once(self):
        # review: DEGRADED because the socket closed, not by HEARTBEAT age: armed / mode are not current
        from robot.link import LinkState
        robot = self.robot(listen='tcp:127.0.0.1:0')
        link, _rec = self.open_link('tcp_client', '127.0.0.1', robot.port)
        self.wait_state(link, LinkState.CONNECTED)
        robot.stop()
        self.wait_state(link, LinkState.DEGRADED, timeout=1)
        status = link.status()
        self.assertLess(status.heartbeat_age_s, 1.5)
        self.assertTrue(status.vehicle_state_stale)

    def test_udp_shows_lost_and_recovers(self):
        _link, _rec, _t_stop, _t_restart, dead = self.kill_and_check('udp_client', 'udp:127.0.0.1:0')
        self.assertFalse(dead.reconnecting)                         # UDP has no connection to remake

    def test_before_the_vehicle_is_heard_connecting_stays(self):
        from robot.link import LinkState
        from tests.test_robot_link import free_port
        import socket
        link, rec = self.open_link('tcp_client', '127.0.0.1', free_port(socket.SOCK_STREAM))
        time.sleep(1.5)
        status = link.status()
        self.assertEqual(status.state, LinkState.CONNECTING)
        self.assertIsNone(status.vehicle_state_age_s)
        self.assertNotIn(LinkState.LOST, [new for _t, (_o, new) in rec.states])


class ReorderedOnlyWindowTest(DeadLinkCase):
    def test_window_with_only_late_packets_has_no_loss(self):
        # lossy_relay --profile bad (jitter): a late packet gives gap -1; when the window holds only such
        # packets (their skip was counted before the window), status() divided by zero (seen on SITL)
        from robot.link import MavLink
        from robot.settings import LinkSettings
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=9))
        self.addCleanup(link.close)
        now = time.perf_counter()
        link._loss_events.append((now - 30.0, 1))        # the skip, outside the window
        link._loss_events.append((now, -1))              # the late packet itself
        self.assertEqual(link.status().loss_window, 0.0)
        link._loss_events.append((now, -1))
        link._loss_events.append((now, 0))
        self.assertEqual(link.status().loss_window, 0.0)


if __name__ == '__main__':
    unittest.main()
