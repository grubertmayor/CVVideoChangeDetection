"""ONVIF, read only: what the camera's encoder profiles really are, and which to use (S7 V1).

    pixi run video_link_check rtsp://user:pass@camera/stream --onvif         # adds this to the stream check
    python -m tools.onvif_read http://camera/onvif/device_service --user admin --password ...

Only Get* calls, never a Set*: GetSystemDateAndTime (no login; the camera's clock for the WS-Security time
stamp), GetCapabilities (the media service address), GetProfiles (each profile's video encoder: codec,
resolution, fps, GOP, bitrate, H.264 profile), GetStreamUri (its rtsp:// address), GetNetworkInterfaces (MTU).
Login: WS-Security UsernameToken (password digest); HTTP Digest when the camera asks for it. A camera without
ONVIF (or with it off) gives an OnvifError: the stream analysis alone still works.

suggest(profiles) picks the main profile (the most pixels, for the detector on a good link) and the sub profile
for driving on a weak link (H.264, the smallest above 320 px wide, lowest bitrate), and lists per profile what
docs/weak_link_setup.md would change (video_advice rules, without the key frame size which only the stream shows).
"""
import argparse
import base64
import dataclasses
import datetime
import hashlib
import os
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit, urlunsplit

TIMEOUT_S = 5.0
DEVICE = 'http://www.onvif.org/ver10/device/wsdl'
MEDIA = 'http://www.onvif.org/ver10/media/wsdl'
SCHEMA = 'http://www.onvif.org/ver10/schema'
WSSE = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd'
WSU = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd'
DIGEST = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest'
NONCE_TYPE = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary'


class OnvifError(RuntimeError):
    pass


@dataclasses.dataclass
class EncoderProfile:
    token: str
    name: str
    encoding: str = ''
    width: int = 0
    height: int = 0
    fps: float = 0.0
    gov: int = 0                      # frames between key frames (GovLength)
    bitrate_kbps: int = 0
    h264_profile: str = ''
    uri: str = ''

    @property
    def gop_s(self):
        return self.gov / self.fps if self.gov and self.fps else None

    def text(self):
        gop = '{:.1f} с'.format(self.gop_s) if self.gop_s else '?'
        return '{} ({}): {} {}x{} {} кадр/с, GOP {} ({} кадрів), {} кбіт/с{}'.format(
            self.name, self.token, self.encoding or '?', self.width, self.height, _num(self.fps), gop,
            self.gov or '?', self.bitrate_kbps or '?', ', ' + self.h264_profile if self.h264_profile else '')


def _num(value):
    return '{:g}'.format(value) if value else '?'


def _int(text):
    """'2048', '2048.0' or '' (0) as an int; ValueError for anything else."""
    return int(round(float(text))) if str(text).strip() else 0


def _local(tag):
    return tag.rsplit('}', 1)[-1]


def _first(elem, *names):
    """The first descendant along a path of local names, or None."""
    for name in names:
        if elem is None:
            return None
        elem = next((child for child in elem.iter() if child is not elem and _local(child.tag) == name), None)
    return elem


def _text(elem, *names, default=''):
    found = _first(elem, *names)
    return found.text.strip() if found is not None and found.text else default


def _envelope(body, security=''):
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:tds="{}" xmlns:trt="{}" '
            'xmlns:tt="{}"><s:Header>{}</s:Header><s:Body>{}</s:Body></s:Envelope>'
            .format(DEVICE, MEDIA, SCHEMA, security, body)).encode('utf-8')


def username_token(user, password, created, nonce):
    """WS-Security UsernameToken with a password digest: Base64(SHA1(nonce + created + password))."""
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    return ('<wsse:Security xmlns:wsse="{}" xmlns:wsu="{}" s:mustUnderstand="1"><wsse:UsernameToken>'
            '<wsse:Username>{}</wsse:Username><wsse:Password Type="{}">{}</wsse:Password>'
            '<wsse:Nonce EncodingType="{}">{}</wsse:Nonce><wsu:Created>{}</wsu:Created>'
            '</wsse:UsernameToken></wsse:Security>').format(
                WSSE, WSU, _xml(user), DIGEST, digest, NONCE_TYPE, base64.b64encode(nonce).decode(), created)


def _xml(text):
    return str(text).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


class OnvifReader:
    def __init__(self, device_url, user='', password='', timeout_s=TIMEOUT_S, opener=None):
        self.device_url = device_url
        self.user, self.password = user or '', password or ''
        self.timeout_s = timeout_s
        self.clock_offset = datetime.timedelta(0)
        self._opener = opener or urllib.request.build_opener()
        self._http_digest = False

    # -- transport ------------------------------------------------------------------------------------------------
    def _security(self):
        if not self.user or self._http_digest:
            return ''
        created = (datetime.datetime.now(datetime.timezone.utc) + self.clock_offset).strftime('%Y-%m-%dT%H:%M:%SZ')
        return username_token(self.user, self.password, created, os.urandom(16))

    def call(self, url, body, auth=True):
        data = _envelope(body, self._security() if auth else '')
        request = urllib.request.Request(url, data=data, headers={
            'Content-Type': 'application/soap+xml; charset=utf-8'})
        try:
            with self._opener.open(request, timeout=self.timeout_s) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            challenge = exc.headers.get('WWW-Authenticate', '') if exc.headers else ''
            if exc.code == 401 and auth and 'digest' in challenge.lower() and not self._http_digest and self.user:
                self._use_http_digest(url)
                return self.call(url, body, auth)
            detail = exc.read(20000).decode('utf-8', 'replace') if hasattr(exc, 'read') else ''
            raise OnvifError('HTTP {}{}'.format(exc.code, ': ' + _fault(detail) if detail else '')) from None
        except (urllib.error.URLError, OSError) as exc:
            raise OnvifError('немає відповіді ONVIF ({})'.format(getattr(exc, 'reason', exc))) from None
        try:
            root = ET.fromstring(payload)
        except ET.ParseError as exc:
            raise OnvifError('відповідь не XML: {}'.format(exc)) from None
        fault = _first(root, 'Fault')
        if fault is not None:
            raise OnvifError('SOAP Fault: {}'.format(_fault_text(fault)))
        return root

    def _use_http_digest(self, url):
        manager = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        parts = urlsplit(url)
        manager.add_password(None, '{}://{}'.format(parts.scheme, parts.netloc), self.user, self.password)
        self._opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(manager))
        self._http_digest = True

    # -- calls ----------------------------------------------------------------------------------------------------
    def sync_clock(self):
        """The camera's UTC clock minus ours (WS-Security rejects a time stamp far off the camera's)."""
        root = self.call(self.device_url, '<tds:GetSystemDateAndTime/>', auth=False)
        utc = _first(root, 'UTCDateTime')
        if utc is None:
            return
        try:
            camera = datetime.datetime(int(_text(utc, 'Year')), int(_text(utc, 'Month')), int(_text(utc, 'Day')),
                                       int(_text(utc, 'Hour')), int(_text(utc, 'Minute')), int(_text(utc, 'Second')),
                                       tzinfo=datetime.timezone.utc)
        except ValueError:
            return
        self.clock_offset = camera - datetime.datetime.now(datetime.timezone.utc)

    def media_url(self):
        root = self.call(self.device_url, '<tds:GetCapabilities><tds:Category>Media</tds:Category>'
                                          '</tds:GetCapabilities>')
        xaddr = _text(root, 'Media', 'XAddr')
        if not xaddr:
            raise OnvifError('камера не назвала медіасервіс (GetCapabilities без Media)')
        return _same_host(xaddr, self.device_url)

    def profiles(self, media_url):
        root = self.call(media_url, '<trt:GetProfiles/>')
        out = []
        for elem in root.iter():
            if _local(elem.tag) != 'Profiles':
                continue
            encoder = _first(elem, 'VideoEncoderConfiguration')
            if encoder is None:
                continue
            try:
                out.append(EncoderProfile(
                    token=elem.get('token', ''), name=_text(elem, 'Name'), encoding=_text(encoder, 'Encoding'),
                    width=_int(_text(encoder, 'Resolution', 'Width')),
                    height=_int(_text(encoder, 'Resolution', 'Height')),
                    fps=float(_text(encoder, 'RateControl', 'FrameRateLimit') or 0),
                    gov=_int(_text(encoder, 'GovLength')),
                    bitrate_kbps=_int(_text(encoder, 'RateControl', 'BitrateLimit')),
                    h264_profile=_text(encoder, 'H264Profile')))
            except ValueError as exc:
                raise OnvifError('камера повернула нечисловий параметр профілю: {}'.format(exc)) from exc
        return out

    def stream_uri(self, media_url, token):
        root = self.call(media_url, '<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream>'
                                    '<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>'
                                    '<trt:ProfileToken>{}</trt:ProfileToken></trt:GetStreamUri>'.format(_xml(token)))
        return _text(root, 'MediaUri', 'Uri')

    def mtu(self):
        root = self.call(self.device_url, '<tds:GetNetworkInterfaces/>')
        values = [int(e.text) for e in root.iter() if _local(e.tag) == 'MTU' and e.text and e.text.strip().isdigit()]
        return values[0] if values else None

    def read_all(self):
        """(profiles with their URIs, MTU or None). Raises OnvifError."""
        try:
            self.sync_clock()
        except OnvifError:
            pass                              # some cameras want a login even here: our clock then
        media = self.media_url()
        profiles = self.profiles(media)
        for profile in profiles:
            try:
                profile.uri = self.stream_uri(media, profile.token)
            except OnvifError:
                profile.uri = ''
        try:
            mtu = self.mtu()
        except OnvifError:
            mtu = None
        return profiles, mtu


def _same_host(xaddr, device_url):
    """A camera behind NAT / a tunnel often names its LAN address: keep its path, use the address we reached."""
    a, b = urlsplit(xaddr), urlsplit(device_url)
    return urlunsplit((b.scheme, b.netloc, a.path or '/', a.query, ''))


def _fault(text):
    try:
        root = ET.fromstring(text)
        fault = _first(root, 'Fault')
        return _fault_text(fault) if fault is not None else text[:120]
    except ET.ParseError:
        return text[:120]


def _fault_text(fault):
    reason = _text(fault, 'Reason', 'Text') or _text(fault, 'faultstring')
    subcode = _text(fault, 'Subcode', 'Value')
    return ' / '.join(t for t in (subcode, reason) if t) or 'без пояснення'


def device_url_for(rtsp_url):
    """The usual ONVIF device service address of a camera whose RTSP URL we know (port 80)."""
    parts = urlsplit(rtsp_url)
    return 'http://{}/onvif/device_service'.format(parts.hostname)


def credentials_from(rtsp_url):
    parts = urlsplit(rtsp_url)
    from urllib.parse import unquote
    return unquote(parts.username or ''), unquote(parts.password or '')


def profile_warnings(profile):
    import video_advice
    stream = {'codec': 'hevc' if profile.encoding.upper() in ('H265', 'HEVC') else profile.encoding.lower(),
              'width': profile.width, 'height': profile.height}
    packets = {'gop_s': profile.gop_s, 'bitrate_kbps': profile.bitrate_kbps or None}
    return video_advice.stream_warnings(stream, packets)


def suggest(profiles):
    """(main, sub) EncoderProfile or None: main = the most pixels; sub = the best for a weak link."""
    video = [p for p in profiles if p.width and p.height]
    if not video:
        return None, None
    main = max(video, key=lambda p: (p.width * p.height, p.bitrate_kbps))

    def weak_score(p):
        h264 = p.encoding.upper() == 'H264'
        return (not h264, p.width < 320, abs(p.width * p.height - 640 * 360), p.bitrate_kbps or 10 ** 6)
    candidates = [p for p in video if p is not main] or video
    return main, min(candidates, key=weak_score)


def report_lines(profiles, mtu, mask=str):
    lines = ['ONVIF (лише читання): профілів {}{}'.format(len(profiles), ', MTU камери {}'.format(mtu) if mtu else '')]
    for profile in profiles:
        lines.append('  ' + profile.text() + ('  ' + mask(profile.uri) if profile.uri else ''))
        for warning in profile_warnings(profile):
            lines.append('    ! ' + warning.text)
    main, sub = suggest(profiles)
    if main is not None:
        lines.append('основний потік (детектор, добрий зв\'язок): {}  {}'.format(main.name, mask(main.uri) or ''))
        lines.append('додатковий для водіння на слабкому зв\'язку: {}  {}'.format(sub.name, mask(sub.uri) or ''))
        if profile_warnings(sub):
            lines.append('  налаштуйте його за docs/weak_link_setup.md, розділ 1 (див. «!» вище)')
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description='ONVIF: профілі кодування камери (лише читання).')
    parser.add_argument('device', help='http://камера/onvif/device_service або rtsp:// URL камери '
                                       '(або env:ЗМІННА: адреса з пароля в змінній оточення)')
    parser.add_argument('--user', default=None)
    parser.add_argument('--password', default=None, help='пароль (або env:ЗМІННА — не в командному рядку)')
    parser.add_argument('--show-addresses', action='store_true', help='показати адреси в цій консолі')
    args = parser.parse_args(argv)
    from robot import privacy
    from robot.secret_arg import from_env
    from rtsp_secrets import mask_rtsp_text
    try:                                  # S10 U8: the window passes secrets by the environment
        url, user, password = from_env(args.device), args.user, from_env(args.password)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    if url.lower().startswith('rtsp'):
        user0, password0 = credentials_from(url)
        user, password = user or user0, password or password0
        url = device_url_for(url)
    privacy.register(urlsplit(url).hostname, urlsplit(url).port or 80, name='камера')
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')

    def mask(text):
        return privacy.mask(mask_rtsp_text(text), show=args.show_addresses)
    try:
        profiles, mtu = OnvifReader(url, user, password).read_all()
    except OnvifError as exc:
        print(mask('ONVIF недоступний: {} — лишається аналіз самого потоку (video_link_check).'.format(exc)))
        return 1
    for line in report_lines(profiles, mtu, mask):
        print(mask(line))
    return 0


if __name__ == '__main__':
    sys.exit(main())
