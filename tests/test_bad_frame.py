"""S6.8.6: BAD_DATA frame headers (sysid / compid / seq / len / msgID) with the source; a foreign program sending
HEARTBEAT with a wrong CRC is journaled once, and the link stays up."""
import time

from tests import WatchdogTestCase
from tests.robot_helpers import start_robot
from tests.test_link_sources import Injector, free_udp_port
from tools.mavlink_v2 import mavlink


def frame(msg, sysid, compid, seq, corrupt=True):
    mav = mavlink.MAVLink(None, srcSystem=sysid, srcComponent=compid)
    mav.seq = seq
    data = bytearray(msg.pack(mav))
    if corrupt:
        data[-1] ^= 0xFF
    return bytes(data)


def heartbeat():
    return mavlink.MAVLink_heartbeat_message(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0, 3)


class HeaderTest(WatchdogTestCase):
    def test_v2_and_v1_headers(self):
        from robot.link import frame_header
        h = frame_header(frame(heartbeat(), 255, 190, 77))
        self.assertEqual((h.version, h.sysid, h.compid, h.seq, h.msgid), (2, 255, 190, 77, 0))
        self.assertEqual(h.length, 9)
        self.assertEqual(h.text(), 'MAVLink2 sysid 255 compid 190 seq 77 len 9 msgID 0 (HEARTBEAT)')
        v1 = bytes([0xFE, 9, 5, 42, 1, 0]) + bytes(11)
        self.assertEqual(frame_header(v1).text(), 'MAVLink1 sysid 42 compid 1 seq 5 len 9 msgID 0 (HEARTBEAT)')
        self.assertIsNone(frame_header(b'\x00\x01\x02'))
        self.assertIsNone(frame_header(bytes([0xFD, 9, 0])))            # cut short: no ids
        self.assertIn('msgID 30 (ATTITUDE)', frame_header(
            frame(mavlink.MAVLink_attitude_message(0, 0, 0, 0, 0, 0, 0), 1, 1, 3)).text())


class ForeignHeartbeatTest(WatchdogTestCase):
    def test_journal_once_and_the_link_stays(self):
        from robot.journal import Journal
        from robot.link import LinkState, MavLink
        from robot.settings import LinkSettings
        from tools.sim.robot_net import Net
        net = Net(seed=1)
        self.addCleanup(net.close)
        robot, port = net.robot('udp_push'), net.port         # S17: only programs at the robot's address are heard
        address = robot.typed[0]
        masked = '.'.join(address.split('.')[:2]) + '.*.*'
        link = MavLink(LinkSettings(transport='udp_listen', host=address, port=port, bind_host='127.0.0.1'))
        journal = Journal(link)
        self.addCleanup(journal.close)
        link.start()
        self.addCleanup(link.close)
        deadline = time.perf_counter() + 5
        while link.state != LinkState.CONNECTED and time.perf_counter() < deadline:
            time.sleep(0.02)
        self.assertEqual(link.state, LinkState.CONNECTED)
        inject = Injector(port)
        self.addCleanup(inject.close)
        inject.sock.bind((address, 0))   # a remote source, not the public localhost endpoint
        for i in range(6):
            inject.sock.sendto(frame(heartbeat(), 255, 190, i), inject.addr)
            time.sleep(0.05)
        deadline = time.perf_counter() + 2
        while link.status().bad_data < 6 and time.perf_counter() < deadline:
            time.sleep(0.02)
        status = link.status()
        self.assertEqual(status.bad_data, 6)
        self.assertEqual(status.bad_data_header, 'MAVLink2 sysid 255 compid 190 seq 5 len 9 msgID 0 (HEARTBEAT)')
        self.assertEqual(status.bad_data_source, '{}:{}'.format(address, inject.sock.getsockname()[1]))
        deadline = time.perf_counter() + 2
        want = ('на цьому порту ще одна програма шле HEARTBEAT з неправильним CRC (sysid 255, compid 190), не '
                'автопілот; на керування не впливає')
        while not any(want in e.text for e in journal.entries()) and time.perf_counter() < deadline:
            time.sleep(0.02)
        texts = [e.text for e in journal.entries()]
        self.assertEqual(len([t for t in texts if want in t]), 1, texts)
        self.assertTrue(any(want in t and 'Від {}:****'.format(masked) in t for t in texts), texts)     # S6.10.2: masked
        bad = [t for t in texts if 'BAD_DATA' in t]
        self.assertEqual(len(bad), 1)
        self.assertIn('sysid 255 compid 190', bad[0])                 # the header beside the reason
        self.assertEqual(link.state, LinkState.CONNECTED)

    def test_the_autopilot_own_bad_heartbeat_is_not_called_foreign(self):
        from robot.journal import Journal
        from robot.link import LinkState, MavLink
        from robot.settings import LinkSettings
        port = free_udp_port()
        robot = start_robot('--push', 'udp:127.0.0.1:{}'.format(port), listen=None)
        self.addCleanup(robot.stop)
        link = MavLink(LinkSettings(transport='udp_listen', host='127.0.0.1', port=port))
        journal = Journal(link)
        self.addCleanup(journal.close)
        link.start()
        self.addCleanup(link.close)
        deadline = time.perf_counter() + 5
        while link.state != LinkState.CONNECTED and time.perf_counter() < deadline:
            time.sleep(0.02)
        inject = Injector(port)
        self.addCleanup(inject.close)
        inject.sock.sendto(frame(heartbeat(), 1, 1, 9), inject.addr)
        deadline = time.perf_counter() + 2
        while link.status().bad_data < 1 and time.perf_counter() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        self.assertFalse(any('ще одна програма' in e.text for e in journal.entries()))
