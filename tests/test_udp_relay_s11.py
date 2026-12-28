"""Loopback last-sender relay, including a separate direct return path to the vehicle."""
import socket
import threading
import time

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tests.test_robot_link import free_port, wait_for
from tests.test_udp_s11 import udp_socket
from robot.autodetect import detect, gcs_heartbeat
from robot.link import LinkState, MavLink, mavlink
from tools.sim.lossy_relay import LossyRelay, parse_args


class TunnelRelay(LossyRelay):
    """Forward telemetry from the vehicle address. Direct replies bypass relay target selection."""
    def _send_client(self, packet):
        self.direct.sendto(packet, self.client_addr)

    def _from_target(self, now):
        while True:
            try:
                data = self.direct.recv(65535)
            except BlockingIOError:
                break
            except ConnectionResetError:
                continue
            self.up.submit(data, now)
        return super()._from_target(now)


class RelayTests(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.robot = start_robot('--rate', 'HEARTBEAT=5', listen='tcp:127.0.0.1:0')
        self.addCleanup(self.robot.stop)
        self.rival = self.enterContext(udp_socket())
        self.local = ('127.0.0.1', free_port())

    def bench(self, away=False, tunnel=False):
        host = '127.0.0.2' if tunnel else '127.0.0.1'
        args = parse_args(['--listen', 'udp:{}:0'.format(host), '--target',
                           'tcp:127.0.0.1:{}'.format(self.robot.port), '--quiet'])
        initial = self.rival.getsockname() if away else self.local
        relay = (TunnelRelay if tunnel else LossyRelay)(args, initial_client=initial)
        if tunnel:
            relay.direct = self.enterContext(udp_socket())
            relay.direct.setblocking(False)
        self.remote = host, relay.port
        thread = threading.Thread(target=relay.run, daemon=True)
        thread.start()
        self.addCleanup(relay.close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(relay.stop)
        return relay

    def connect(self):
        result = detect([self.remote[0], str(self.remote[1])], local_port=self.local[1], listen_ports=())
        self.assertTrue(result.found, result.table())
        self.assertEqual((result.chosen.host, result.chosen.port), self.remote)
        self.assertEqual(result.settings().local_port, self.local[1])
        link = MavLink(result.settings()).start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.state == LinkState.CONNECTED, 4))
        return link

    def test_incoming_stays_put(self):
        relay = self.bench()
        self.connect().close()
        self.assertEqual(relay.target_switches, 0)
        # Control experiment: the old ephemeral probe would divert this same stream.
        self.rival.sendto(gcs_heartbeat(), self.remote)
        self.assertTrue(wait_for(lambda: relay.target_switches == 1, 1))
        self.assertEqual(relay.client_addr, self.rival.getsockname())

    def test_take_back_and_exit(self):
        relay = self.bench(away=True)
        self.connect().close()
        self.assertEqual(relay.client_addr, self.local)
        self.assertEqual(relay.target_switches, 1)

    def test_direct_control_and_recovery(self):
        """S17: the robot answers from another address; commands go to the typed one, the path that was proven, so a
        rival that writes to the relay cannot take the robot away for longer than one of our packets needs."""
        relay = self.bench(tunnel=True)
        link = self.connect()
        self.assertEqual(link.status().source, '{}:{}'.format(*relay.direct.getsockname()))
        came = relay.stats['up_in']
        states = []
        link.subscribe('state', lambda old, new, status: states.append(new))

        def drive(x):
            self.assertTrue(link.send(mavlink.MAVLink_manual_control_message(1, x, 0, 0, 0, 0)))

        drive(0)
        link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1, attempts=1)
        drive(300)
        self.assertTrue(wait_for(lambda: self.robot.manual_x == 300, 1))
        self.assertEqual(relay.target_switches, 0)
        self.assertGreaterEqual(relay.stats['up_in'], came + 3)
        self.rival.sendto(gcs_heartbeat(), self.remote)
        self.assertTrue(wait_for(lambda: relay.target_switches >= 1, 1))
        sent = 2
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            drive(0)
            sent += 1
            time.sleep(0.1)
        self.assertNotIn(LinkState.LOST, states)
        self.assertEqual(link.state, LinkState.CONNECTED)
        link.command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, attempts=1)
        self.assertEqual(relay.client_addr, self.local)
        self.assertEqual(relay.target_switches, 2)
        self.assertEqual(self.robot.arm_disarm_counts, {'ARM': 1, 'DISARM': 1})
        self.assertEqual(self.robot.rx_counts['MANUAL_CONTROL'], sent)
