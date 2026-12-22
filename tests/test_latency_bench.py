"""The latency bench reads frame indices back from compressed frames and rejects broken ones."""

import cv2
import numpy as np

from tests import WatchdogTestCase
from tools import latency_bench as bench


class IndexPatternTests(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        self.texture = bench.base_texture()

    def test_index_survives_strong_jpeg_compression(self):
        for index in (0, 1, 255, 4097, 65535):
            frame = bench.make_frame(self.texture, index)
            ok, data = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 20])
            decoded = cv2.imdecode(data, cv2.IMREAD_COLOR)
            with self.subTest(index=index):
                self.assertEqual(bench.decode_index(decoded), index)

    def test_index_wraps_at_16_bits(self):
        frame = bench.make_frame(self.texture, 65536 + 7)
        self.assertEqual(bench.decode_index(frame), 7)

    def test_grey_smeared_corner_is_unreadable(self):
        frame = bench.make_frame(self.texture, 1234)
        frame[:bench.PATTERN_H, :bench.PATTERN_W] = 128
        self.assertIsNone(bench.decode_index(frame))

    def test_a_flipped_bit_fails_the_check(self):
        frame = bench.make_frame(self.texture, 1234)
        cell = bench.CELL
        frame[:cell, :cell] = 255 - frame[:cell, :cell]
        self.assertIsNone(bench.decode_index(frame))

    def test_a_grey_block_on_a_tenth_of_the_picture_is_corrupted(self):
        frame = bench.make_frame(self.texture, 50)
        self.assertEqual(bench.bad_share(frame, self.texture, 50), 0.0)
        frame[300:520, 500:900] = 128     # 220 x 400 px: 9.5 % of 1280 x 720
        self.assertGreater(bench.bad_share(frame, self.texture, 50), bench.CORRUPT_SHARE)


class RelayTests(WatchdogTestCase):
    """The impairment relay delays, stalls and drops a TCP stream (ports 18554/18555)."""

    LISTEN, TARGET = 18555, 18554

    def setUp(self):
        super().setUp()
        import multiprocessing as mp
        import socket
        import tempfile
        import threading
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(('127.0.0.1', self.TARGET))
        self.server.listen()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        self.link = bench.Link()
        self.folder = tempfile.TemporaryDirectory()
        self.relay = mp.Process(target=bench.relay_main, daemon=True,
                                args=(self.link, self.folder.name + '/relay.log', self.LISTEN, self.TARGET))
        self.relay.start()
        bench._wait_port(self.LISTEN)

    def tearDown(self):
        self.stop.set()
        self.relay.terminate()
        self.relay.join(5)
        self.server.close()
        self.folder.cleanup()
        super().tearDown()

    def _serve(self):
        """Send an 8-byte wall-clock timestamp every 10 ms to each client."""
        import struct
        import threading
        import time
        self.server.settimeout(0.2)
        while not self.stop.is_set():
            try:
                conn, _ = self.server.accept()
            except OSError:
                continue

            def send(conn=conn):
                try:
                    while not self.stop.is_set():
                        conn.sendall(struct.pack('<d', time.time()))
                        time.sleep(0.01)
                except OSError:
                    conn.close()
            threading.Thread(target=send, daemon=True).start()

    def _delays(self, sock, seconds):
        import struct
        import time
        out, buffer, end = [], b'', time.time() + seconds
        sock.settimeout(0.5)
        while time.time() < end:
            try:
                data = sock.recv(4096)
            except TimeoutError:
                continue                     # nothing during a stall: keep waiting
            except OSError:
                break                        # the relay cut the connection
            if not data:
                break
            buffer += data
            while len(buffer) >= 8:
                (sent,) = struct.unpack('<d', buffer[:8])
                buffer = buffer[8:]
                out.append((time.time(), (time.time() - sent) * 1000.0))
        return out

    def test_delay_stall_and_link_down(self):
        import socket
        import time
        with socket.create_connection(('127.0.0.1', self.LISTEN)) as sock:
            clean = [d for _, d in self._delays(sock, 0.5)]
            self.link.delay_ms.value = 200.0
            time.sleep(0.4)
            delayed = [d for _, d in self._delays(sock, 0.6)]
            self.link.delay_ms.value = 0.0
            self._delays(sock, 0.5)
            stall_end = bench.apply_event(self.link, 'stall', 0.5)
            stalled = self._delays(sock, 1.0)
            bench.apply_event(self.link, 'down', 0.3)
            after_down = self._delays(sock, 0.6)
        self.assertLess(max(clean), 50.0)
        self.assertGreater(min(delayed), 180.0)
        first_after = min(t for t, _ in stalled)
        self.assertGreaterEqual(first_after, stall_end - 0.6)        # nothing arrives during the stall...
        self.assertTrue(any(d > 400.0 for _, d in stalled))         # ...then the held data comes late
        self.assertLess(len(after_down), 10)                        # the open connection is cut


class ReportTests(WatchdogTestCase):
    def test_report_prints_a_row_from_saved_results(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        row = {'scenario': 'clean', 'transport': 'tcp', 'gop_s': 1.0, 'actual_transport': 'tcp',
               'capture_ms': {'p50': 85.0, 'p95': 95.0, 'max': 100.0}, 'dropped': 0, 'first_frame_s': 1.8,
               'recover': [], 'corrupted_shown': 0, 'cpu_pct_one_core': 14.0, 'stop_ms': 118, 'errors': [],
               'validated': True}
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder) / 'lbl_tcp_gop1.0'
            run.mkdir()
            (run / 'results.json').write_text(json.dumps([row]), encoding='utf-8')
            with patch.object(bench, 'OUT_DIR', Path(folder)):
                text = bench.report(['lbl'])
        line = [line for line in text.splitlines() if line.startswith('lbl')][0]
        self.assertIn('clean', line)
        self.assertIn(' 85 ', line)
