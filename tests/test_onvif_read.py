"""tools/onvif_read.py: read-only ONVIF against a fake camera (S7 V1)."""
import base64
import hashlib
import http.server
import re
import threading

from tests import WatchdogTestCase

ENV = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
       'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
       'xmlns:tt="http://www.onvif.org/ver10/schema"><s:Body>{}</s:Body></s:Envelope>')
TIME = ('<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:UTCDateTime><tt:Time><tt:Hour>10</tt:Hour>'
        '<tt:Minute>0</tt:Minute><tt:Second>0</tt:Second></tt:Time><tt:Date><tt:Year>2026</tt:Year><tt:Month>12'
        '</tt:Month><tt:Day>15</tt:Day></tt:Date></tt:UTCDateTime></tds:SystemDateAndTime>'
        '</tds:GetSystemDateAndTimeResponse>')
CAPS = ('<tds:GetCapabilitiesResponse><tds:Capabilities><tt:Media><tt:XAddr>http://192.168.1.64/onvif/Media'
        '</tt:XAddr></tt:Media></tds:Capabilities></tds:GetCapabilitiesResponse>')


def encoder(token, name, enc, w, h, fps, gov, kbps, prof='High'):
    return ('<trt:Profiles token="{}" fixed="true"><tt:Name>{}</tt:Name><tt:VideoEncoderConfiguration>'
            '<tt:Encoding>{}</tt:Encoding><tt:Resolution><tt:Width>{}</tt:Width><tt:Height>{}</tt:Height>'
            '</tt:Resolution><tt:RateControl><tt:FrameRateLimit>{}</tt:FrameRateLimit><tt:EncodingInterval>1'
            '</tt:EncodingInterval><tt:BitrateLimit>{}</tt:BitrateLimit></tt:RateControl><tt:H264><tt:GovLength>{}'
            '</tt:GovLength><tt:H264Profile>{}</tt:H264Profile></tt:H264></tt:VideoEncoderConfiguration>'
            '</trt:Profiles>').format(token, name, enc, w, h, fps, kbps, gov, prof)


PROFILES = ('<trt:GetProfilesResponse>' + encoder('profile1', 'mainStream', 'H264', 1920, 1080, 25, 50, 4096)
            + encoder('profile2', 'subStream', 'H264', 640, 480, 25, 50, 1024) + '</trt:GetProfilesResponse>')
NETWORK = ('<tds:GetNetworkInterfacesResponse><tds:NetworkInterfaces token="eth0"><tt:Info><tt:MTU>1500</tt:MTU>'
           '</tt:Info></tds:NetworkInterfaces></tds:GetNetworkInterfacesResponse>')


class FakeCamera(http.server.BaseHTTPRequestHandler):
    seen = []
    password = 'secret'

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length'])).decode()
        action = re.search(r'<(?:tds|trt):(\w+)', body.split('Body>', 1)[1]).group(1)
        self.seen.append((self.path, action, body))
        if action != 'GetSystemDateAndTime' and not self._auth_ok(body):
            self._reply(400, ENV.format('<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>'
                                        'ter:NotAuthorized</s:Value></s:Subcode></s:Code><s:Reason><s:Text '
                                        'xml:lang="en">Sender not Authorized</s:Text></s:Reason></s:Fault>'))
            return
        answers = {'GetSystemDateAndTime': TIME, 'GetCapabilities': CAPS, 'GetProfiles': PROFILES,
                   'GetNetworkInterfaces': NETWORK}
        if action == 'GetStreamUri':
            token = re.search(r'ProfileToken>([^<]+)<', body).group(1)
            answer = ('<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>rtsp://192.168.1.64:554/{}</tt:Uri>'
                      '</trt:MediaUri></trt:GetStreamUriResponse>').format(token)
        elif action.startswith('Set') or action not in answers:
            self._reply(500, ENV.format('<s:Fault><s:Reason><s:Text>no</s:Text></s:Reason></s:Fault>'))
            return
        else:
            answer = answers[action]
        self._reply(200, ENV.format(answer))

    def _auth_ok(self, body):
        m = re.search(r'Username>([^<]*)<.*?Password[^>]*>([^<]*)<.*?Nonce[^>]*>([^<]*)<.*?Created>([^<]*)<', body, re.S)
        if not m:
            return False
        user, digest, nonce, created = m.groups()
        expected = base64.b64encode(hashlib.sha1(base64.b64decode(nonce) + created.encode()
                                                 + self.password.encode()).digest()).decode()
        return user == 'admin' and digest == expected and created.startswith('2026-12-15T10:00')

    def _reply(self, code, text):
        data = text.encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/soap+xml')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class OnvifTest(WatchdogTestCase):
    def setUp(self):
        super().setUp()
        FakeCamera.seen = []
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeCamera)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = 'http://127.0.0.1:{}/onvif/device_service'.format(self.server.server_address[1])

    def test_profiles_uris_and_mtu_with_the_cameras_clock(self):
        from tools.onvif_read import OnvifReader
        profiles, mtu = OnvifReader(self.url, 'admin', 'secret').read_all()
        self.assertEqual(mtu, 1500)
        self.assertEqual([(p.token, p.encoding, p.width, p.height, p.fps, p.gov, p.bitrate_kbps) for p in profiles],
                         [('profile1', 'H264', 1920, 1080, 25.0, 50, 4096), ('profile2', 'H264', 640, 480, 25.0, 50, 1024)])
        self.assertEqual(profiles[1].uri, 'rtsp://192.168.1.64:554/profile2')
        self.assertAlmostEqual(profiles[1].gop_s, 2.0)
        # the media service named a LAN address: we keep using the address we reached
        self.assertTrue(any(path == '/onvif/Media' for path, _a, _b in FakeCamera.seen))

    def test_never_a_set_call(self):
        from tools.onvif_read import OnvifReader
        OnvifReader(self.url, 'admin', 'secret').read_all()
        actions = [action for _p, action, _b in FakeCamera.seen]
        self.assertTrue(actions)
        self.assertTrue(all(a.startswith('Get') for a in actions), actions)

    def test_wrong_password_is_an_onvif_error(self):
        from tools.onvif_read import OnvifError, OnvifReader
        with self.assertRaises(OnvifError) as caught:
            OnvifReader(self.url, 'admin', 'wrong').read_all()
        self.assertIn('NotAuthorized', str(caught.exception))

    def test_no_camera_is_an_onvif_error(self):
        from tools.onvif_read import OnvifError, OnvifReader
        with self.assertRaises(OnvifError):
            OnvifReader('http://127.0.0.1:9/onvif/device_service', timeout_s=1).read_all()


class SuggestTest(WatchdogTestCase):
    def test_main_and_weak_link_sub_with_what_to_change(self):
        from tools.onvif_read import EncoderProfile, report_lines, suggest
        main = EncoderProfile('profile1', 'mainStream', 'H264', 1920, 1080, 25, 50, 4096, uri='rtsp://cam/1')
        sub = EncoderProfile('profile2', 'subStream', 'H264', 640, 480, 25, 50, 1024, uri='rtsp://cam/2')
        third = EncoderProfile('profile3', 'third', 'H265', 640, 360, 15, 15, 256, uri='rtsp://cam/3')
        chosen = suggest([main, sub, third])
        self.assertIs(chosen[0], main)
        self.assertIs(chosen[1], sub)                      # H.264 beats a closer-sized H.265
        text = '\n'.join(report_lines([main, sub, third], 1500))
        self.assertIn('додатковий для водіння на слабкому зв\'язку: subStream', text)
        self.assertIn('ключовий кадр раз на 2.0 с', text)
        self.assertIn('кодек H.265', text)


class NumberParsingTest(WatchdogTestCase):
    def test_decimal_and_bad_numbers(self):
        """Review: '2048.0' is a number; a non-number is an OnvifError, not a traceback."""
        from tools.onvif_read import OnvifError, _int
        self.assertEqual((_int('2048.0'), _int(''), _int('25')), (2048, 0, 25))
        with self.assertRaises(ValueError):
            _int('fast')
        self.assertTrue(issubclass(OnvifError, RuntimeError))
