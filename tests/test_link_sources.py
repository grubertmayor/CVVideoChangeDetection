"""S1.2: link loss counts only the target vehicle; other sources and BAD_DATA are reported apart.

ArduPilot forwards packets from its other channels (e.g. Mission Planner's 255/190 HEARTBEAT) to
ours: their sequence numbers jump between forwarded packets, which is not loss on our link."""
import socket
import time
import unittest

from tests import WatchdogTestCase
from tests.robot_helpers import Gcs, start_robot
from tools.mavlink_v2 import mavlink


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class Injector:
    """Raw packets from other sources into a link that listens on a UDP port."""

    def __init__(self, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addr = ('127.0.0.1', port)
        self.mav = {}

    def send(self, msg, sysid, compid, seq, corrupt=False):
        mav = self.mav.setdefault((sysid, compid), mavlink.MAVLink(None, srcSystem=sysid, srcComponent=compid))
        mav.seq = seq
        data = bytearray(msg.pack(mav))
        if corrupt:
            data[-1] ^= 0xFF                    # wrong CRC
        self.sock.sendto(bytes(data), self.addr)

    def close(self):
        self.sock.close()


class SourcesTest(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        port = free_udp_port()
        self.gcs = Gcs('udpin:127.0.0.1:{}'.format(port))
        self.addCleanup(self.gcs.close)
        self.robot = start_robot('--push', 'udp:127.0.0.1:{}'.format(port), listen=None)
        self.addCleanup(self.robot.stop)
        self.inject = Injector(port)
        self.addCleanup(self.inject.close)
        self.gcs.wait('HEARTBEAT', lambda m: m.get_srcSystem() == 1, timeout=3)

    def test_other_gcs_and_companion_do_not_count_as_loss(self):
        gcs_hb = mavlink.MAVLink_heartbeat_message(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 4, 3)
        companion_hb = mavlink.MAVLink_heartbeat_message(
            mavlink.MAV_TYPE_ONBOARD_CONTROLLER, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 4, 3)
        for i in range(10):                     # forwarded packets: every 40th sequence number
            self.inject.send(gcs_hb, 255, 190, seq=(i * 40) % 256)
            self.inject.send(companion_hb, 1, 191, seq=(i * 25) % 256)
            time.sleep(0.1)
        time.sleep(0.3)
        self.assertEqual(self.gcs.measured_loss, 0.0)
        self.assertGreater(self.gcs.seq_received, 10)
        self.assertEqual(self.gcs.vehicle, (1, 1))
        others = self.gcs.other_sources()
        self.assertEqual(set(others), {(255, 190), (1, 191)})
        self.assertEqual(others[(255, 190)].received, 10)
        self.assertEqual(others[(255, 190)].mav_type, mavlink.MAV_TYPE_GCS)
        self.assertEqual(others[(1, 191)].mav_type, mavlink.MAV_TYPE_ONBOARD_CONTROLLER)
        self.assertGreater(others[(255, 190)].seq_gaps, 0)          # reported per source, not hidden
        self.assertEqual(others[(255, 190)].msg_types, {'HEARTBEAT': 10})

    def test_remote_companion_is_counted_but_cannot_confirm_disarm(self):
        from threading import Timer
        from robot.link import CommandTimeout

        self.robot.mute = True
        command = mavlink.MAV_CMD_COMPONENT_ARM_DISARM
        ack = mavlink.MAVLink_command_ack_message(command, mavlink.MAV_RESULT_ACCEPTED)
        sender = Timer(0.1, self.inject.send, args=(ack, 1, 191, 0))
        sender.start()
        self.addCleanup(sender.join, 1)
        with self.assertRaises(CommandTimeout):
            self.gcs.link.command(command, 0, timeout=0.5, attempts=1)
        others = self.gcs.other_sources()
        self.assertIn((1, 191), others)
        self.assertEqual(others[(1, 191)].msg_types, {'COMMAND_ACK': 1})

    def test_forwarded_packets_without_heartbeat_show_their_types(self):
        # ArduPilot does not forward another GCS's HEARTBEAT to a channel where its sysid is known
        # (both GCS 255), only its broadcasts: TIMESYNC requests, COMMAND_LONG to 0/0
        for i in range(3):
            self.inject.send(mavlink.MAVLink_timesync_message(0, 123 + i), 255, 190, seq=i * 9)
        self.inject.send(mavlink.MAVLink_command_long_message(0, 0, 512, 0, 1, 0, 0, 0, 0, 0, 0), 255, 190, seq=40)
        time.sleep(0.3)
        other = self.gcs.other_sources()[(255, 190)]
        self.assertIsNone(other.mav_type)
        self.assertEqual(other.msg_types, {'TIMESYNC': 3, 'COMMAND_LONG': 1})
        self.assertEqual(self.gcs.measured_loss, 0.0)

    def test_bad_data_counted_apart_with_message_id(self):
        att = mavlink.MAVLink_attitude_message(0, 0, 0, 0, 0, 0, 0)
        self.inject.send(att, 1, 1, seq=0, corrupt=True)
        self.inject.send(att, 1, 1, seq=1, corrupt=True)
        deadline = time.perf_counter() + 2
        while self.gcs.bad_data < 2 and time.perf_counter() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.gcs.bad_data, 2)
        self.assertEqual(self.gcs.bad_data_ids, {mavlink.MAVLINK_MSG_ID_ATTITUDE: 2})
        self.assertEqual(self.gcs.measured_loss, 0.0)


class GcsIdsTest(WatchdogTestCase):
    def test_default_ids_are_the_gcs_sysid_and_an_own_component(self):
        # sysid 255: ArduPilot takes MANUAL_CONTROL only from MAV_GCS_SYSID (255); component 25, not
        # Mission Planner's 190, so each GCS can tell the other's forwarded packets from its own
        gcs = Gcs('udpout:127.0.0.1:{}'.format(free_udp_port()))
        self.addCleanup(gcs.close)
        self.assertEqual((gcs.settings.gcs_sysid, gcs.settings.gcs_compid), (255, 25))

    def test_sim_smoke_ids_are_configurable(self):
        from tools import sim_smoke
        args = sim_smoke.parse_args(['tcp:127.0.0.1:5762'])
        self.assertEqual((args.gcs_sysid, args.gcs_compid), (255, 25))
        args = sim_smoke.parse_args(['tcp:127.0.0.1:5762', '--gcs-sysid', '254', '--gcs-compid', '190'])
        self.assertEqual((args.gcs_sysid, args.gcs_compid), (254, 190))


class VehicleLossTest(WatchdogTestCase):
    def test_loss_of_the_vehicle_is_still_measured(self):
        robot = start_robot('--loss', '0.2', '--seed', '3')
        self.addCleanup(robot.stop)
        gcs = Gcs('udpout:127.0.0.1:{}'.format(robot.port))
        self.addCleanup(gcs.close)
        # with this seed our first three packets are lost, so the robot knows us only after 3 s; its first heartbeat that
        # is not lost comes after 3, 4 or 6 s, by the order of its first messages in this process: 5 s were too short
        gcs.wait('HEARTBEAT', timeout=15)
        for _attempt in range(8):               # ~60 msg/s of ATTITUDE; the command may be lost
            try:
                gcs.set_interval(mavlink.MAVLINK_MSG_ID_ATTITUDE, 50, timeout=0.5)
                break
            except AssertionError:
                continue
        time.sleep(3)
        self.assertGreater(gcs.seq_received, 120)
        self.assertAlmostEqual(gcs.measured_loss, 0.2, delta=0.05)


if __name__ == '__main__':
    unittest.main()


class BadDataReasonTest(WatchdogTestCase):
    """S6.7.6: BAD_DATA keeps pymavlink's reason and the source address; the journal says it, rate-limited."""

    def test_reason_source_and_journal(self):
        from robot.journal import Journal
        from robot.link import MavLink
        from robot.settings import LinkSettings
        port = free_udp_port()
        link = MavLink(LinkSettings(transport='udp_listen', host='127.0.0.2', port=port))     # S17: the robot's address
        events = []
        link.subscribe('bad_data', lambda *a: events.append(a))
        journal = Journal(link)
        self.addCleanup(journal.close)
        link.start()
        self.addCleanup(link.close)
        from robot.link import LinkState
        deadline = time.perf_counter() + 5                       # the socket is bound: nothing sent before is lost
        while link.state != LinkState.WAITING_HEARTBEAT and time.perf_counter() < deadline:
            time.sleep(0.01)
        inject = Injector(port)
        self.addCleanup(inject.close)
        inject.sock.bind(('127.0.0.2', 0))   # exercise remote masking, not the localhost exception
        att = mavlink.MAVLink_attitude_message(0, 0, 0, 0, 0, 0, 0)
        for i in range(5):
            inject.send(att, 1, 1, seq=i, corrupt=True)
        deadline = time.perf_counter() + 2
        while link.status().bad_data < 5 and time.perf_counter() < deadline:
            time.sleep(0.02)
        status = link.status()
        self.assertEqual(status.bad_data, 5)
        self.assertIn('invalid MAVLink CRC in msgID 30', status.bad_data_reason)
        source = '127.0.0.2:{}'.format(inject.sock.getsockname()[1])
        self.assertEqual(status.bad_data_source, source)
        self.assertEqual(len(events), 1)                           # rate-limited: the first, then 1 per 30 s
        count, reason, src = events[0]
        self.assertEqual((count, src), (1, source))
        deadline = time.perf_counter() + 2
        while not any('BAD_DATA' in e.text for e in journal.entries()) and time.perf_counter() < deadline:
            time.sleep(0.02)
        texts = [e.text for e in journal.entries() if 'BAD_DATA' in e.text]
        self.assertEqual(len(texts), 1)
        self.assertIn('від 127.0.*.*:****', texts[0])          # S6.10.2: the source masked in the journal
        self.assertIn('invalid MAVLink CRC in msgID 30', texts[0])
        self.assertIn('docs/robot_sim.md', texts[0])
