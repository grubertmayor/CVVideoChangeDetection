"""Hide RTSP secrets (user:password@, token-like query values) in URLs and free text."""

import re
from urllib.parse import urlsplit

# query parameters that carry secrets (relays and cloud cameras put tokens there)
_SECRET_QUERY_KEYS = ('token', 'access_token', 'access-token', 'session_token', 'auth_token', 'jwt', 'tok',
                      'auth', 'key', 'apikey', 'api_key', 'password', 'passwd', 'pass', 'pwd', 'user',
                      'username', 'sig', 'signature', 'secret', 'passphrase', 'streamid')   # srt: S7 V7
# the value runs to the next parameter: base64 / JWT tokens may contain '/', so a path tail
# after the token is masked too (over-masking is accepted)
_SECRET_QUERY = re.compile(r'([?&;](?:{})=)[^&#\s]*'.format('|'.join(_SECRET_QUERY_KEYS)), re.IGNORECASE)
# a URL in free text runs to whitespace: a password may contain brackets or quotes
_RTSP_IN_TEXT = re.compile(r'(?:rtsps?|srt)://\S+', re.IGNORECASE)


def mask_rtsp_url(value):
    """Hide credentials (user:password@ and secret query values) before an RTSP URL is shown or logged."""
    text = _SECRET_QUERY.sub(r'\1***', str(value))
    try:
        parsed = urlsplit(text)
    except ValueError:
        return text
    if parsed.username is None or '@' not in parsed.netloc:
        return text
    credentials = parsed.netloc.rsplit('@', 1)[0]
    masked = '***:***' if ':' in credentials else '***'
    return text.replace(credentials + '@', masked + '@', 1)


def mask_rtsp_text(text):
    """Mask every RTSP URL inside free text (GStreamer / FFmpeg messages)."""
    return _RTSP_IN_TEXT.sub(lambda match: mask_rtsp_url(match.group(0)), str(text))
