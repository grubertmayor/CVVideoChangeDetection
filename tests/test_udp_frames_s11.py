"""S11 B6.2: MAVLink framing across datagrams on the link and in discovery."""
import threading
import time

from tests import WatchdogTestCase
from tests.test_robot_link import free_port, wait_for
from tests.test_udp_s11 import heartbeat, udp_socket
from robot.autodetect import detect
from robot.link import MavLink, mavlink
from robot.mavlink_v2 import UdpParsers
from robot.settings import AutodetectSettings, LinkSettings


def packets():
    sender = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
    for seq in range(246):
        sender.seq = seq
        if seq % 5 == 0:
            msg = mavlink.MAVLink_heartbeat_message(10, 3, 0, 0, 4, 3)
        else:
            msg = mavlink.MAVLink_attitude_message(seq, 1, 2, 3, 4, 5, 6)
        yield msg.pack(sender)


class UdpFrameTests(WatchdogTestCase):
    def receive(self, mode, chunks, count):
        port = free_port()
        dest = ('127.0.0.1', port)

        def send():
            with udp_socket() as a, udp_socket() as b:
                for source, data in chunks:
                    (a, b)[source].sendto(data, dest)
                    time.sleep(0.001)

        if mode == 'link':
            with MavLink(LinkSettings('udp_listen', dest[0], port, bind_host=dest[0])) as link:
                heard = []
                link.subscribe('message', lambda msg, t: heard.append((msg.get_srcSystem(), msg.get_seq())))
                self.assertTrue(wait_for(lambda: link.status().connects, 1))
                send()
                wait_for(lambda: len(heard) >= count, 1)
                return heard
        sender = threading.Timer(0.2, send)
        sender.start()
        try:
            result = detect([str(port)], settings=AutodetectSettings(timeout_s=2), listen_ports=(),
                            bind_host=dest[0])
        finally:
            sender.join(2)
        return result.probes[0]

    def test_whole_and_cut_stream(self):
        whole = list(packets())
        stream = b''.join(whole)
        for size in (0, 64, 256):
            parts = [stream[i:i + size] for i in range(0, len(stream), size)] if size else whole
            for mode in ('link', 'detect'):
                with self.subTest(mode=mode, size=size):
                    result = self.receive(mode, [(0, part) for part in parts], len(whole))
                    total = len(result) if mode == 'link' else result.frames
                    print('{} {}: {}/{}'.format(mode, size or 'whole', total, len(whole)))
                    self.assertEqual(total, 246)
                    if mode == 'link':
                        self.assertEqual(result, [(1, seq) for seq in range(246)])
                    else:
                        self.assertEqual([v.sysid for v in result.vehicles], [1])

    def check_vehicles(self, chunks, ids):
        for mode in ('link', 'detect'):
            with self.subTest(mode=mode):
                result = self.receive(mode, chunks, len(ids))
                if mode == 'link':
                    self.assertEqual([sysid for sysid, seq in result], ids)
                else:
                    self.assertEqual(result.frames, len(ids))
                    self.assertEqual([v.sysid for v in result.vehicles], sorted(set(ids)))

    def test_interleaved_senders_never_complete_each_others_packets(self):
        a, b = heartbeat(1), heartbeat(2)
        # Start with two halves of a third heartbeat sent from different ports.
        c = heartbeat(3)
        self.check_vehicles([(0, c[:8]), (1, c[8:]), (0, a), (0, a[:6]), (1, b[:8]),
                             (1, b[8:]), (0, a[6:])], [1, 2, 1])

    def test_bad_crc_and_truncated_length_do_not_swallow_the_next_frames(self):
        bad = bytearray(heartbeat(3))
        bad[-1] ^= 1
        self.check_vehicles([(0, bad), (0, heartbeat()), (0, b'\xfd\xff\x00\x00'),
                             (0, heartbeat(2)), (0, heartbeat(4))], [1, 2, 4])

    def test_partial_frames_expire_by_idle_time_and_capacity(self):
        pool = UdpParsers()
        data = heartbeat()
        pool.feed(('localhost', 1), data[:9], 0)
        self.assertEqual([m.get_type() for m in pool.feed(('localhost', 1), data[9:], 31)], ['BAD_DATA'])
        for port in range(33):
            pool.feed(('localhost', port), data[:9], 32)
        self.assertEqual([m.get_type() for m in pool.feed(('localhost', 0), data[9:], 33)], ['BAD_DATA'])
        self.assertEqual([msg.get_type() for msg in pool.feed(('localhost', 32), data[9:], 33)], ['HEARTBEAT'])

    def test_complete_frame_inside_a_split_payload_is_not_a_vehicle(self):
        pool = UdpParsers()
        source = ('localhost', 1)
        inner = heartbeat(3)
        tx = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
        packet = mavlink.MAVLink_encapsulated_data_message(1, inner.ljust(253, b'x')).pack(tx)
        cut = packet.index(inner)
        self.assertEqual(pool.feed(source, packet[:cut], 0), [])
        self.assertEqual([m.get_type() for m in pool.feed(source, packet[cut:], 1)], ['ENCAPSULATED_DATA'])
