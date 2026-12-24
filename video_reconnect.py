"""S12 R1: make-before-break reopen of one RTSP stream (Qt-free; CaptureWorker drives it).

When the stream stops for longer than the stall timeout, the old session is kept (it may come back by itself: the
usual pauses of a weak link are 0.3-1.7 s, and a session that survives one costs nothing) and new sessions are tried
next to it:

- the link is probed first with a tiny RTSP OPTIONS request every PROBE_EVERY_S. A probe sent into an outage is lost
  like any SYN; the first probe that gets an answer (any answer, a refusal too) means the link is back, and only then
  does a full open start. So an outage costs a few small packets, not a stream of SETUPs, and the first open starts
  within PROBE_EVERY_S + one round trip after the return instead of after the TCP back-off of an open sent into the
  cut (1, 3, 7 s);
- at most MAX_ATTEMPTS full opens at once, started at least ATTEMPT_STAGGER_S apart; each still has the whole
  rtsp_open_timeout_s (a camera that answers in 7 s still connects);
- the first session that gives a clean frame wins; every other one is closed at once, in the background (its
  frames never reach the screen or the detector: only the winner's reader is handed to the worker);
- a refusal that says the camera has no room for one more session (453, 503, a reset) switches this camera to one
  session at a time until the program restarts: the worker then closes the old session first.

Without a probe (an SRT or other non-RTSP URL), opens are started on the stagger alone.
"""
import logging
import re
import socket
import threading
import time
from urllib.parse import urlsplit

LOG = logging.getLogger('app.reconnect')

PROBE_EVERY_S = 0.5          # [ПРИПУЩЕННЯ] a new OPTIONS probe this often while the link is silent
PROBE_TIMEOUT_S = 2.5        # [ПРИПУЩЕННЯ] a probe without an answer for this long is dropped (a new one is out)
ATTEMPT_STAGGER_S = 1.2      # [ПРИПУЩЕННЯ] the prompt's 1-1.5 s between full opens
MAX_ATTEMPTS = 2             # full opens at once, besides the old session
RTSP_DEFAULT_PORT = 554
EXTRA_WAIT_MAX_S = 10.0      # an extra camera waits for the main one's reconnect at most this long

# A camera that cannot take one more session says so with one of these (RTSP 453 Not Enough Bandwidth, 503
# Service Unavailable; FFmpeg reports any 5xx as «5XX Server Error»). A TCP reset is not one: on a weak link a NAT or
# relay resets connections while the link comes back (review 2026-12-24).
_SINGLE_SESSION = re.compile(r'\b(453|503)\b|not enough bandwidth|service unavailable|5xx server error',
                             re.IGNORECASE)

# Tests set this False: a probe then never leaves the machine (a non-loopback host counts as answered).
ALLOW_REMOTE_PROBE = True

_single_lock = threading.Lock()
_single_session_sources = set()

_main_lock = threading.Lock()
_main_reconnects = 0


def is_single_session_refusal(error_text):
    return bool(error_text) and _SINGLE_SESSION.search(str(error_text)) is not None


def remember_single_session(source):
    with _single_lock:
        _single_session_sources.add(str(source))


def single_session(source):
    with _single_lock:
        return str(source) in _single_session_sources


def forget_single_sessions():
    """Tests only: a fresh process."""
    with _single_lock:
        _single_session_sources.clear()


class MainReconnect:
    """The main camera's reconnect in progress: extra cameras start theirs after it (or after EXTRA_WAIT_MAX_S)."""

    def __enter__(self):
        global _main_reconnects
        with _main_lock:
            _main_reconnects += 1
        return self

    def __exit__(self, *exc):
        global _main_reconnects
        with _main_lock:
            _main_reconnects = max(0, _main_reconnects - 1)


def main_reconnecting():
    with _main_lock:
        return _main_reconnects > 0


def rtsp_endpoint(url):
    """(host, port, request URI without credentials) of an rtsp:// URL, else None."""
    try:
        parts = urlsplit(str(url))
        if parts.scheme.lower() not in ('rtsp', 'rtspt', 'rtspu'):
            return None
        host, port = parts.hostname, parts.port or RTSP_DEFAULT_PORT
    except ValueError:
        return None
    if not host:
        return None
    shown = '[{}]'.format(host) if ':' in host else host
    uri = 'rtsp://{}:{}{}'.format(shown, port, parts.path or '/')
    return host, port, uri


def _loopback(host):
    return host in ('localhost', '::1') or host.startswith('127.')


def options_probe(url, timeout_s=PROBE_TIMEOUT_S, cancel=None):
    """True when the camera side answered: a reply to RTSP OPTIONS (401 too), a refusal or a reset. False when
    nothing came within timeout_s (the request or its answer was lost: the link is still cut) or on cancel.
    About 150 bytes each way; no credentials are sent."""
    endpoint = rtsp_endpoint(url)
    if endpoint is None:
        return True
    host, port, uri = endpoint
    if not ALLOW_REMOTE_PROBE and not _loopback(host):
        return True
    deadline = time.monotonic() + timeout_s
    request = 'OPTIONS {} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: Frameguard\r\n\r\n'.format(uri).encode('ascii')
    try:
        with socket.create_connection((host, port), timeout=timeout_s) as sock:
            sock.sendall(request)
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or (cancel is not None and cancel.is_set()):
                    return False
                sock.settimeout(min(0.2, left))
                try:
                    data = sock.recv(64)
                except socket.timeout:
                    continue
                return True                     # an answer, or the camera closed the connection: it is there
    except (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError):
        return True
    except (socket.timeout, TimeoutError):
        return False
    except OSError as error:                    # no route, DNS: the link (or the name service) is not there yet
        LOG.debug('probe: %s', type(error).__name__)
        return False


class Attempt:
    """One full open on its own thread; once open, its reader runs until it wins or is closed."""

    def __init__(self, number, started_at):
        self.number = number
        self.started_at = started_at
        self.opened_at = None
        self.capture = None
        self.reader = None
        self.error = None
        self.done = threading.Event()
        self.closed = False
        self.counted_empty = False


class ReconnectRace:
    """Probes, staggered opens and the winner. ``open_capture()`` returns a capture or raises; ``make_reader(capture)``
    returns a reader with ``has_frame()`` and ``broken()``; ``release(reader, capture)`` closes one (the race calls
    it on a background thread). ``probe(url, timeout, cancel)`` is options_probe by default; None = no probes."""

    def __init__(self, url, open_capture, make_reader, release, open_timeout_s, probe=options_probe,
                 clock=time.perf_counter, stagger_s=ATTEMPT_STAGGER_S, probe_every_s=PROBE_EVERY_S,
                 probe_timeout_s=PROBE_TIMEOUT_S, max_attempts=MAX_ATTEMPTS, backoff=None, first_open_wait_s=0.0,
                 empty_after_s=None):
        self.url = url
        self._open_capture = open_capture
        self._make_reader = make_reader
        self._release = release
        self.open_timeout_s = max(0.5, float(open_timeout_s))
        self._probe = probe if rtsp_endpoint(url) is not None else None
        self._clock = clock
        self.stagger_s = stagger_s
        self.probe_every_s = probe_every_s
        self.probe_timeout_s = probe_timeout_s
        self.max_attempts = max_attempts
        self._backoff = backoff or (lambda failures: 0.0)
        self.first_open_wait_s = max(0.0, float(first_open_wait_s))   # no new open earlier: the old one may return
        self._failures = 0               # failed opens in a row: their pause grows (rtsp_reconnect_backoff_max_s)
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._attempts = []
        self._started_at = clock()
        self._last_start = None
        self._last_probe = None
        self._probes_out = 0
        self._link_answered = False
        self.refusal = None
        self.attempts_started = 0
        self.empty_sessions = 0         # attempts that opened but brought no clean frame in time (S7 V4 MTU hint)
        self.empty_after_s = open_timeout_s if empty_after_s is None else empty_after_s
        self.probes_sent = 0
        self.threads = []

    # -- the schedule -------------------------------------------------------------------------------------------
    def step(self, now=None, allowed=True):
        """Start what is due; returns the Attempt started now, or None. ``allowed=False`` starts nothing."""
        now = self._clock() if now is None else now
        self._expire(now)
        if not allowed or self.refusal is not None or self._cancel.is_set():
            return None
        if now - self._started_at < self.first_open_wait_s:
            return None
        with self._lock:
            in_flight = sum(1 for a in self._attempts if not a.closed)
            gap = max(self.stagger_s, self._backoff(self._failures))
            staggered = self._last_start is None or now - self._last_start >= gap
            answered = self._link_answered
        if in_flight >= self.max_attempts:
            return None
        # without a probe, or once one was answered, or when nothing was tried for a whole open timeout (a server
        # that never answers OPTIONS must still get a full open, and its error text)
        quiet = now - (self._last_start if self._last_start is not None else self._started_at)
        if self._probe is None or answered or quiet >= self.open_timeout_s:
            if staggered:
                return self._start_attempt(now)
            return None
        due = self._last_probe is None or now - self._last_probe >= self.probe_every_s
        if due and self._probes_out < int(self.probe_timeout_s / self.probe_every_s) + 1:
            self._start_probe(now)
        return None

    def _start_probe(self, now):
        self._last_probe = now
        self.probes_sent += 1
        with self._lock:
            self._probes_out += 1

        def run():
            try:
                answered = self._probe(self.url, self.probe_timeout_s, self._cancel)
            except Exception as error:           # a probe must never end the race: count it as no answer
                LOG.debug('probe failed: %s', type(error).__name__)
                answered = False
            with self._lock:
                self._probes_out -= 1
                if answered:
                    self._link_answered = True

        thread = threading.Thread(target=run, name='rtsp-probe', daemon=True)
        self.threads.append(thread)
        thread.start()

    def _start_attempt(self, now):
        self.attempts_started += 1
        attempt = Attempt(self.attempts_started, now)
        with self._lock:
            self._attempts.append(attempt)
            self._last_start = now
            self._link_answered = False        # the next open waits for a fresh answer

        def run():
            try:
                capture = self._open_capture()
                if capture is None or not capture.isOpened():
                    raise OSError('not opened')
            except Exception as error:          # one failed attempt: the caller logs the text
                attempt.error = str(error) or type(error).__name__
                if is_single_session_refusal(attempt.error):
                    self.refusal = attempt.error
                with self._lock:
                    attempt.closed = True
                    self._failures += 1
                attempt.done.set()
                return
            with self._lock:
                late = attempt.closed or self._cancel.is_set()
                if not late:
                    self._failures = 0
                    attempt.capture = capture
                    attempt.opened_at = self._clock()
            if late:
                self._release(None, capture)
            else:
                try:
                    reader = self._make_reader(capture)
                except Exception as error:      # the reader could not start: this attempt failed
                    attempt.error = str(error) or type(error).__name__
                    self._close(attempt)
                else:
                    with self._lock:
                        orphan = attempt.closed     # closed while the reader was made: _close released the capture
                        if not orphan:
                            attempt.reader = reader
                    if orphan:
                        release_in_background(self._release, reader, None, self.threads)
            attempt.done.set()

        thread = threading.Thread(target=run, name='rtsp-attempt', daemon=True)
        self.threads.append(thread)
        thread.start()
        return attempt

    def _expire(self, now):
        """An opened session that brings no clean frame within the open timeout, or whose reader broke, is closed."""
        for attempt in list(self._attempts):
            if attempt.closed or attempt.reader is None:
                continue
            expired = attempt.reader.broken() or now - attempt.opened_at >= self.open_timeout_s
            if (not attempt.counted_empty and not attempt.reader.has_frame()
                    and (expired or now - attempt.opened_at >= self.empty_after_s)):
                attempt.counted_empty = True      # open this long without a frame: an empty session (kept open)
                self.empty_sessions += 1
            if expired:
                self._close(attempt)

    # -- the result ---------------------------------------------------------------------------------------------
    def winner(self):
        """The first attempt with a clean frame (it is taken out of the race), or None."""
        with self._lock:
            for attempt in self._attempts:
                if not attempt.closed and attempt.reader is not None and attempt.reader.has_frame():
                    attempt.closed = True              # ours now: close_all leaves it
                    self._attempts.remove(attempt)
                    return attempt
        return None

    def in_flight(self):
        with self._lock:
            return sum(1 for a in self._attempts if not a.closed)

    def errors(self):
        return [a.error for a in self._attempts if a.error]

    def _close(self, attempt):
        with self._lock:
            if attempt.closed and attempt.capture is None:
                return
            attempt.closed = True
            reader, capture = attempt.reader, attempt.capture
            attempt.reader = attempt.capture = None
        if capture is not None:
            release_in_background(self._release, reader, capture, self.threads)

    def close_all(self):
        """Stop probes and close every attempt; an open still running is released when it returns."""
        self._cancel.set()
        for attempt in list(self._attempts):
            self._close(attempt)


def release_in_background(release, reader, capture, threads=None):
    """Close a session without blocking the caller (a PyAV reader may wait out its read; a TEARDOWN takes an RTT)."""
    def run():
        try:
            release(reader, capture)
        except Exception as error:              # closing a broken session may raise: nothing left to do
            LOG.debug('release: %s', type(error).__name__)

    thread = threading.Thread(target=run, name='rtsp-close', daemon=True)
    if threads is not None:
        threads.append(thread)
    thread.start()
    return thread
