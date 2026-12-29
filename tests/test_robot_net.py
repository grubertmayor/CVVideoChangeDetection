"""S17 T0: the virtual robot network itself (tools/sim/robot_net.py): the boards behave as described, and the invariant
counter really sees a packet to a wrong robot. No program code is judged here."""
import socket
import threading
import time

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for
from robot.mavlink_v2 import mavlink
from tools.sim.robot_net import KINDS, Net, WrongRobot


class Client:
    """A bare ground station on our side of the network: one UDP socket on the common port."""

    def __init__(self, net):
        self.net = net
        self.mav = mavlink.MAVLink(None, srcSystem=255, srcComponent=190)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(net.pc)
        self.sock.settimeout(0.05)
        self.parsers = {}

    def pack(self, msg):
        data = msg.pack(self.mav)
        self.mav.seq = (self.mav.seq + 1) % 256
        return data

    def send(self, msg, addr):
        self.sock.sendto(self.pack(msg), addr)

    def heartbeat(self, addr):
        self.send(mavlink.MAVLink_heartbeat_message(6, 8, 0, 0, 4, 3), addr)

    def heard(self, seconds):
        """[(addr, message)] of the next `seconds`."""
        out, end = [], time.perf_counter() + seconds
        while time.perf_counter() < end:
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except ConnectionResetError:
                continue
            parser = self.parsers.setdefault(addr, mavlink.MAVLink(None))
            parser.robust_parsing = True
            out += [(addr, m) for m in parser.parse_buffer(data) or []]
        return out

    def close(self):
        self.sock.close()


class NetCase(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.net = Net(seed=5)
        self.addCleanup(self.net.close)

    def client(self):
        client = Client(self.net)
        self.addCleanup(client.close)
        return client


class BoardTest(NetCase):
    def test_every_other_robot_sends_from_its_own_address_with_the_same_sysid(self):
        client = self.client()
        others = self.net.others(5)
        heard = client.heard(1.3)
        sources = {addr[0] for addr, m in heard if m.get_type() == 'HEARTBEAT'}
        self.assertEqual(sources, {r.ip for r in others})
        self.assertEqual({m.get_srcSystem() for _a, m in heard}, {1})
        self.net.check()

    def test_the_invariant_counts_one_packet_by_its_type(self):
        client = self.client()
        robot = self.net.robot('udp_wait')
        others = self.net.others(3)
        waiting = self.net.others(1, mode='wait')[0]
        addr = next(a for a, m in client.heard(0.6) if a[0] == others[1].ip)
        client.heartbeat(robot.typed)
        client.heard(0.2)
        self.net.check(robot)
        client.send(mavlink.MAVLink_manual_control_message(1, 1, 0, 0, 0, 0), addr)
        client.heartbeat((waiting.ip, self.net.port))
        client.sock.sendto(b'?', addr)
        self.assertTrue(wait_for(lambda: len(self.net.wrong(robot)) == 2 and others[1].received['bytes'], 2))
        self.assertEqual(self.net.wrong(robot), {others[1].ip + '/1': {'MANUAL_CONTROL': 1, 'bytes': 1},
                                                 waiting.ip + '/1': {'HEARTBEAT': 1}})
        with self.assertRaises(WrongRobot):
            self.net.check(robot)

    def test_uid_requests_of_the_open_list_may_be_allowed(self):
        client = self.client()
        other = self.net.others(1)[0]
        addr = client.heard(0.5)[0][0]
        client.send(mavlink.MAVLink_command_long_message(1, 1, mavlink.MAV_CMD_REQUEST_MESSAGE, 0, 148, 0, 0, 0, 0, 0,
                                                         0), addr)
        answers = [m for _a, m in client.heard(0.4) if m.get_type() == 'AUTOPILOT_VERSION']
        self.assertEqual([m.uid for m in answers], [other.uid])
        self.net.check(allowed=('uid request',))
        with self.assertRaises(WrongRobot):
            self.net.check()

    def test_the_question_for_the_board_uid_is_counted_apart_at_our_own_robots_too(self):
        client = self.client()
        robot = self.net.robot('udp_wait')

        def ask(command, message):
            client.send(mavlink.MAVLink_command_long_message(1, 1, command, 0, message, 0, 0, 0, 0, 0, 0), robot.typed)
        ask(mavlink.MAV_CMD_REQUEST_MESSAGE, 148)
        self.assertTrue(wait_for(lambda: robot.received(), 2))
        self.assertEqual(robot.received(), {'uid request': 1})
        ask(mavlink.MAV_CMD_REQUEST_MESSAGE, 24)                    # any other message or command stays a command
        ask(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 148)
        self.assertTrue(wait_for(lambda: robot.received() == {'uid request': 1, 'COMMAND_LONG': 2}, 2), robot.received())

    def test_udp_server_takes_a_new_client_only_after_three_seconds(self):
        robot = self.net.robot('udp_server')
        client = self.client()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as old:
            old.bind(('127.0.0.1', 0))
            old.sendto(client.pack(mavlink.MAVLink_heartbeat_message(6, 8, 0, 0, 4, 3)), robot.typed)
            time.sleep(0.2)
            client.heartbeat(robot.typed)
            self.assertEqual(client.heard(0.5), [])
            time.sleep(2.6)
            client.heartbeat(robot.typed)
            self.assertTrue(client.heard(0.5))

    def test_udp_other_answers_from_its_second_address_and_loses_what_comes_there(self):
        robot = self.net.robot('udp_other')
        client = self.client()
        client.heartbeat(robot.typed)
        sources = {a for a, _m in client.heard(0.4)}
        self.assertEqual(len(sources), 1)
        self.assertNotEqual(next(iter(sources))[0], robot.typed[0])
        client.send(mavlink.MAVLink_manual_control_message(1, 1, 0, 0, 0, 0), next(iter(sources)))
        self.assertTrue(wait_for(lambda: robot.transport.lost_at_back, 1))
        self.assertNotIn('MANUAL_CONTROL', robot.received())

    def test_push_board_comes_back_from_a_new_port_after_a_restart(self):
        robot = self.net.robot('udp_push')
        client = self.client()
        first = {a for a, _m in client.heard(0.4)}
        robot.restart(0.5)
        time.sleep(0.4)
        client.heard(0.1)
        second = {a for a, _m in client.heard(0.8)}
        self.assertEqual({a[0] for a in first | second}, {robot.typed[0]})
        self.assertFalse(first & second)

    def test_twins_answer_one_number_twice_and_two_sysids_with_two_names(self):
        client = self.client()
        for kind, names in (('twins', {(1, 1)}), ('two_sysids', {(1, 1), (2, 1)}), ('companion', {(1, 1), (1, 191)})):
            with self.subTest(kind=kind):
                robot = self.net.robot(kind)
                client.heartbeat(robot.typed)
                client.send(mavlink.MAVLink_timesync_message(0, 77), robot.typed)
                answers = [m for _a, m in client.heard(0.5) if m.get_type() == 'TIMESYNC']
                self.assertEqual([m.ts1 for m in answers], [77, 77])
                self.assertEqual(len({m.tc1 for m in answers}), 2)
                self.assertEqual({(m.get_srcSystem(), m.get_srcComponent()) for m in answers}, names)

    def test_tcp_robot_dials_and_dials_again(self):
        robot = self.net.robot('tcp_dial', again_s=(0.2, 0.3))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(self.net.pc)
            server.listen(2)
            server.settimeout(8)
            for _i in range(2):
                conn, addr = server.accept()
                conn.settimeout(2)
                self.assertEqual(addr[0], robot.typed[0])
                self.assertTrue(conn.recv(100))
                conn.close()

    def test_every_kind_has_a_robot_and_leaves_nothing_behind(self):
        import threading
        before = threading.active_count()
        for kind in KINDS:
            with self.subTest(kind=kind):
                with Net(seed=9) as net:
                    robot = net.robot(kind)
                    net.others(2)
                    self.assertEqual(robot.typed[1], net.port)
                    self.assertEqual(robot.types, ('auto', KINDS[kind]))
        self.assertTrue(wait_for(lambda: threading.active_count() <= before, 3), threading.enumerate())


class DroppedFromAnotherThreadTest(WatchdogTestCase):
    """A test cuts the connection from its own thread, at any moment: the simulated robot has to live on."""

    def test_the_robot_survives(self):
        for kind in ('tcp_server', 'tcp_server_many', 'tcp_dial'):
            with self.subTest(kind), Net(seed=9) as net:
                robot = net.robot(kind, **({'again_s': (0.0, 0.0)} if kind == 'tcp_dial' else {}))
                server = socket.create_server(net.pc) if kind == 'tcp_dial' else None
                stop, client = threading.Event(), None

                def drop():
                    while not stop.wait(0.0005):
                        robot.transport.drop(True)
                thread = threading.Thread(target=drop, daemon=True)
                thread.start()
                try:
                    if server is not None:
                        server.settimeout(0.5)
                    end = time.perf_counter() + 4.0
                    while time.perf_counter() < end and robot._thread.is_alive():
                        try:
                            client = server.accept()[0] if server is not None else socket.create_connection(robot.typed, 0.5)
                            for _i in range(20):
                                client.sendall(b'x' * 200)
                        except OSError:
                            pass
                        finally:
                            if client is not None:
                                client.close()
                    self.assertTrue(robot._thread.is_alive(), 'the thread of the simulated robot died')
                finally:
                    stop.set()
                    thread.join(2)
                    if server is not None:
                        server.close()
