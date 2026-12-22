"""tools/sim/rtsp_impair_proxy.py: the bad-link RTSP proxy of the S7 bench."""
import socket
import threading
import time

from tests import WatchdogTestCase

SETUP_REQUEST = (b'SETUP rtsp://127.0.0.1:8655/cam/trackID=0 RTSP/1.0\r\n'
                 b'CSeq: 3\r\n'
                 b'Transport: RTP/AVP/UDP;unicast;client_port=14726-14727\r\n\r\n')
SETUP_REPLY = (b'RTSP/1.0 200 OK\r\n'
               b'CSeq: 3\r\n'
               b'Transport: RTP/AVP;unicast;client_port=40000-40001;server_port=8000-8001;ssrc=A1\r\n'
               b'Session: 1234\r\n\r\n')


class SplitTest(WatchdogTestCase):
    def test_messages_and_interleaved_frames_are_cut_whole(self):
        from tools.sim.rtsp_impair_proxy import split_stream
        body = b'v=0\r\na=control:rtsp://h/cam\r\n'
        reply = b'RTSP/1.0 200 OK\r\nCSeq: 2\r\nContent-Length: %d\r\n\r\n' % len(body) + body
        frame = b'$\x00\x00\x05hello'
        items, rest = split_stream(reply + frame + frame[:6])
        self.assertEqual(items, [('rtsp', reply), ('$', 0, frame)])
        self.assertEqual(rest, frame[:6])
        items, rest = split_stream(rest + frame[6:])
        self.assertEqual(items, [('$', 0, frame)])
        self.assertEqual(rest, b'')

    def test_a_message_waits_for_its_body(self):
        from tools.sim.rtsp_impair_proxy import split_stream
        reply = b'RTSP/1.0 200 OK\r\nContent-Length: 10\r\n\r\n12345'
        self.assertEqual(split_stream(reply), ([], reply))


class RewriteTest(WatchdogTestCase):
    def test_transport_ports_and_urls_are_rewritten(self):
        from tools.sim.rtsp_impair_proxy import rewrite_message
        out = rewrite_message(SETUP_REQUEST, [(b'rtsp://127.0.0.1:8655', b'rtsp://127.0.0.1:8554')],
                              lambda kind, first: 50000 if kind == 'client_port' else None)
        self.assertIn(b'SETUP rtsp://127.0.0.1:8554/cam/trackID=0 RTSP/1.0', out)
        self.assertIn(b'Transport: RTP/AVP/UDP;unicast;client_port=50000-50001\r\n', out)

    def test_content_length_follows_a_rewritten_body(self):
        from tools.sim.rtsp_impair_proxy import rewrite_message
        body = b'a=control:rtsp://127.0.0.1:8554/cam/trackID=0\r\n'
        reply = b'RTSP/1.0 200 OK\r\nContent-Base: rtsp://127.0.0.1:8554/cam/\r\nContent-Length: %d\r\n\r\n' % len(
            body) + body
        out = rewrite_message(reply, [(b'rtsp://127.0.0.1:8554', b'rtsp://localhost:18655')])
        new_body = body.replace(b'127.0.0.1:8554', b'localhost:18655')
        self.assertTrue(out.endswith(new_body))
        self.assertIn(b'Content-Length: %d\r\n' % len(new_body), out)
        self.assertIn(b'Content-Base: rtsp://localhost:18655/cam/', out)


class FakeServer(threading.Thread):
    """Answers one SETUP (as SETUP_REPLY, with the client_port it was asked for) and, after PLAY, sends
    `count` RTP datagrams from its port 'server_port' to the client port the SETUP named."""

    def __init__(self, count=50):
        super().__init__(daemon=True)
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rtp.bind(('127.0.0.1', 0))
        self.count = count
        self.asked_port = None
        self.rtcp_seen = threading.Event()

    def run(self):
        conn, _ = self.listener.accept()
        buf = b''
        while b'PLAY' not in buf:
            buf += conn.recv(4096)
            if b'SETUP' in buf and self.asked_port is None and b'\r\n\r\n' in buf:
                text = buf.decode()
                self.asked_port = int(text.split('client_port=')[1].split('-')[0])
                reply = SETUP_REPLY.replace(b'client_port=40000-40001', 'client_port={}-{}'.format(
                    self.asked_port, self.asked_port + 1).encode()).replace(
                    b'server_port=8000-8001', 'server_port={}-{}'.format(
                        self.rtp.getsockname()[1], self.rtp.getsockname()[1] + 1).encode())
                conn.sendall(reply)
                buf = b''
        conn.sendall(b'RTSP/1.0 200 OK\r\nCSeq: 4\r\n\r\n')
        for i in range(self.count):
            self.rtp.sendto(b'\x80\x60' + i.to_bytes(2, 'big') + b'x' * 1000, ('127.0.0.1', self.asked_port))
            time.sleep(0.002)
        self.rtp.settimeout(2.0)
        try:
            self.rtp.recvfrom(2048)
            self.rtcp_seen.set()
        except socket.timeout:
            pass
        time.sleep(0.2)
        conn.close()
        self.listener.close()
        self.rtp.close()


class EndToEndTest(WatchdogTestCase):
    def _run(self, extra_args):
        from tools.sim import rtsp_impair_proxy as proxy_mod
        server = FakeServer()
        server.start()
        args = proxy_mod.parse_args(['--upstream', 'rtsp://127.0.0.1:{}'.format(server.port), '--listen', '0']
                                    + extra_args)
        proxy = proxy_mod.Proxy(args)
        thread = threading.Thread(target=proxy.serve, args=(8,), daemon=True)
        thread.start()
        self.addCleanup(proxy.close)
        viewer_rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        viewer_rtp.bind(('127.0.0.1', 0))
        viewer_rtp.settimeout(1.0)
        self.addCleanup(viewer_rtp.close)
        port = viewer_rtp.getsockname()[1]
        control = socket.create_connection(('127.0.0.1', args.listen))
        self.addCleanup(control.close)
        control.sendall(SETUP_REQUEST.replace(b'8655', str(args.listen).encode()).replace(
            b'client_port=14726-14727', 'client_port={}-{}'.format(port, port + 1).encode()))
        reply = b''
        while b'\r\n\r\n' not in reply:
            reply += control.recv(4096)
        self.assertNotEqual(server.asked_port, port, 'the server must send to the proxy, not to the viewer')
        self.assertIn('client_port={}-{}'.format(port, port + 1).encode(), reply)
        proxy_server_port = int(reply.split(b'server_port=')[1].split(b'-')[0])
        control.sendall(b'PLAY rtsp://127.0.0.1/cam RTSP/1.0\r\nCSeq: 4\r\n\r\n')
        got = []
        sender = None
        try:
            while True:
                data, sender = viewer_rtp.recvfrom(2048)
                got.append(int.from_bytes(data[2:4], 'big'))
        except socket.timeout:
            pass
        if sender is not None:
            self.assertEqual(sender[1], proxy_server_port)
            viewer_rtp.sendto(b'\x81\xc9rtcp', ('127.0.0.1', proxy_server_port))   # a punch on RTP: upstream
        return server, got

    def test_rtp_reaches_the_viewer_through_the_proxy(self):
        server, got = self._run([])
        self.assertEqual(got, list(range(50)))
        self.assertTrue(server.rtcp_seen.wait(3), 'the viewer\'s packet did not reach the server')

    def test_loss_applies_to_rtp(self):
        _server, got = self._run(['--loss', '0.5', '--seed', '3'])
        self.assertTrue(5 < len(got) < 45, len(got))


class SetupPairingTest(WatchdogTestCase):
    def test_a_refused_setup_does_not_shift_the_next_reply(self):
        """Review: a 401 to a SETUP has no Transport; the retried SETUP's reply must get its own client port."""
        from tools.sim import rtsp_impair_proxy as proxy_mod
        args = proxy_mod.parse_args(['--upstream', 'rtsp://127.0.0.1:8554', '--listen', '0'])
        session = proxy_mod.Session(None, ('127.0.0.1', 1), args, {})
        self.addCleanup(lambda: [s.close() for pair in list(session.server_side.values())
                                 + list(session.client_side.values()) for s in pair])
        session._request(SETUP_REQUEST)                                       # CSeq 3, client 14726
        session._reply(b'RTSP/1.0 401 Unauthorized\r\nCSeq: 3\r\nWWW-Authenticate: Digest realm="x"\r\n\r\n')
        session._request(SETUP_REQUEST.replace(b'CSeq: 3', b'CSeq: 4'))      # retried with credentials
        session._request(SETUP_REQUEST.replace(b'CSeq: 3', b'CSeq: 5').replace(b'trackID=0', b'trackID=1')
                         .replace(b'14726-14727', b'14728-14729'))
        second = session._reply(SETUP_REPLY.replace(b'CSeq: 3', b'CSeq: 5'))
        first = session._reply(SETUP_REPLY.replace(b'CSeq: 3', b'CSeq: 4').replace(b'8000-8001', b'8002-8003'))
        self.assertIn(b'client_port=14728-14729', second)
        self.assertIn(b'client_port=14726-14727', first)
        self.assertEqual(session.pending_client_ports, {})
