"""Journal: one place for what the operator must be able to read later ("why did it not arm?").

    journal = Journal(link, streams=streams, settings=JournalSettings(journal_file='logs/robot/{date}_{robot}.jsonl'))
    journal.subscribe('entry', lambda entry: print(entry.line()))
    journal.entries()                           # the ring buffer (journal_size), oldest first
    journal.command('ARM', 'DENIED')            # stage 4; paired with STATUSTEXT around it
    journal.expect_mode(custom_mode)            # stage 4: the next change to it is ours, not external
    journal.close()

Entries: time, level (АВАРІЯ / ПОМИЛКА / ПОПЕРЕДЖЕННЯ / ІНФО / НАЛАГОДЖЕННЯ), source (autopilot, link,
vehicle, streams, command), text.
- STATUSTEXT of the target system, severity mapped to the levels; MAVLink 2 chunks (id, chunk_seq)
  reassembled; the text decoded from the raw bytes (UTF-8, bad bytes replaced, control chars dropped).
- Link: state changes, hints, reconnect attempts (the first REPEAT_FIRST, then one per REPEAT_EVERY_S).
- Vehicle: armed / disarmed, mode changes; a change nobody announced with expect_mode() is marked
  "змінено автопілотом" (every change, until stage 4 sends commands).
- Stream request results and missing messages (robot/streams.py).
- command(name, result, text): a DENIED / FAILED result is paired with the target's STATUSTEXT from
  PAIR_BEFORE_S before to PAIR_AFTER_S after it (ArduPilot sends "PreArm: ..." just before its
  COMMAND_ACK).
Optional JSON Lines file: `journal_file` with {date} / {robot} placeholders, a new file when the date
changes. File errors are logged rate-limited and never stop the journal.
"""
import collections
import dataclasses
import datetime
import json
import logging
import os
import threading
import time

from robot.link import LinkState, _RateLimitedLog
from robot.settings import JournalSettings

log = logging.getLogger(__name__)

EMERGENCY, ERROR, WARNING, INFO, DEBUG = 'АВАРІЯ', 'ПОМИЛКА', 'ПОПЕРЕДЖЕННЯ', 'ІНФО', 'НАЛАГОДЖЕННЯ'
# MAV_SEVERITY 0 EMERGENCY, 1 ALERT, 2 CRITICAL, 3 ERROR, 4 WARNING, 5 NOTICE, 6 INFO, 7 DEBUG
SEVERITY_LEVEL = {0: EMERGENCY, 1: EMERGENCY, 2: EMERGENCY, 3: ERROR, 4: WARNING, 5: INFO, 6: INFO, 7: DEBUG}
STATE_LEVEL = {LinkState.LOST: ERROR, LinkState.DEGRADED: WARNING, LinkState.CONNECTED: INFO}
FAILED_RESULTS = ('DENIED', 'FAILED')
PAIR_BEFORE_S = 1.0
PAIR_AFTER_S = 1.0
CHUNK_TIMEOUT_S = 2.0             # an unfinished chunked STATUSTEXT is flushed after this
EXPECT_MODE_S = 5.0               # expect_mode(): how long our mode change is awaited
REPEAT_FIRST = 3                  # reconnect attempts journaled one by one
REPEAT_EVERY_S = 30.0             # ... then one entry per this long
TEXT_LEN = 50                     # STATUSTEXT.text bytes
NUL = bytes(1)                    # the text terminator / padding byte
EVENTS = ('entry',)


@dataclasses.dataclass
class Entry:
    seq: int
    time: datetime.datetime           # wall clock (local)
    t: float                          # time.perf_counter()
    level: str
    source: str
    text: str
    related: list = dataclasses.field(default_factory=list)     # paired texts (command <-> STATUSTEXT)

    def line(self):
        extra = ' | ' + ' | '.join(self.related) if self.related else ''
        return '{} [{}] {}: {}{}'.format(self.time.strftime('%H:%M:%S.%f')[:-3], self.level, self.source,
                                         self.text, extra)

    def to_json(self):
        return json.dumps({'seq': self.seq, 'time': self.time.isoformat(timespec='milliseconds'),
                           'level': self.level, 'source': self.source, 'text': self.text,
                           'related': self.related}, ensure_ascii=False)


def clean_text(raw):
    """STATUSTEXT bytes -> str: up to the first NUL, UTF-8 with bad bytes replaced, no control chars."""
    raw = bytes(raw).split(NUL, 1)[0]
    text = raw.decode('utf-8', errors='replace')
    return ''.join(ch for ch in text if ch >= ' ' or ch == '\t').strip()


def statustext_bytes(msg):
    """The 50 text bytes of a STATUSTEXT as sent (pymavlink's `text` str replaces non-ASCII bytes;
    it keeps the bytes in `_text_raw`)."""
    raw = getattr(msg, '_text_raw', None)
    if not isinstance(raw, (bytes, bytearray)):
        text = msg.text
        raw = text if isinstance(text, (bytes, bytearray)) else str(text).encode('utf-8', 'replace')
    raw = bytes(raw[:TEXT_LEN])
    return raw.ljust(TEXT_LEN, NUL)                # MAVLink 2 trims trailing zeros


class Journal:
    def __init__(self, link, streams=None, settings=None, robot_name=None, clock=datetime.datetime.now):
        self.link = link
        self.settings = (settings or JournalSettings()).validate()
        self.robot_name = robot_name
        self.clock = clock
        self._lock = threading.RLock()
        self._entries = collections.deque(maxlen=self.settings.journal_size)
        self._seq = 0
        self._listeners = {name: [] for name in EVENTS}
        self._errors = _RateLimitedLog()
        self._chunks = {}                 # (sysid, compid, id) -> (raw chunks by seq, severity, first t)
        self._texts = collections.deque(maxlen=64)       # (t, entry) STATUSTEXT entries, for pairing
        self._commands = collections.deque(maxlen=16)    # (t, entry) failed commands awaiting texts
        self._vehicle = None              # (armed, custom_mode) last seen
        self._expected_mode = None        # (custom_mode, until)
        self._reconnects = (0, 0.0)       # (attempts journaled one by one, last entry t)
        self._file = None
        self._file_path = None
        self._outbox = []                 # entries to hand to listeners once the lock is released
        self._unwritten = collections.deque(maxlen=self.settings.journal_size)    # before {robot} is known
        self._closed = False
        status = link.status()
        self._target = status.target
        self._unsubscribe = [link.subscribe('message', self._on_message), link.subscribe('target', self._on_target),
                             link.subscribe('state', self._on_state), link.subscribe('hint', self._on_hint),
                             link.subscribe('reconnect', self._on_reconnect)]
        if streams is not None:
            unsubscribe = streams.subscribe('report', self._on_streams)
            if callable(unsubscribe):
                self._unsubscribe.append(unsubscribe)

    def close(self):
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        with self._lock:
            self._flush_chunks(force=True)
        self._drain()
        with self._lock:
            self._closed = True                   # late events (a source without unsubscribe) are ignored
            self._write_held()                    # the vehicle was never found: under the generic name
            self._close_file()

    def _close_file(self):
        if self._file is None:
            return
        try:
            self._file.close()
        except OSError as exc:
            self._errors('file', 'journal file close failed: %s', exc)
        finally:
            self._file = None
            self._file_path = None

    def subscribe(self, event, fn):
        if event not in self._listeners:
            raise ValueError('unknown event {!r}; one of {}'.format(event, ', '.join(EVENTS)))
        self._listeners[event].append(fn)

    def entries(self):
        with self._lock:
            return list(self._entries)

    @property
    def file_path(self):
        return self._file_path

    # -- the API for later stages ------------------------------------------------------------------
    def command(self, name, result, text=None):
        """A command result (stage 4). DENIED / FAILED pairs with the target's STATUSTEXT around it."""
        now = time.perf_counter()
        with self._lock:
            failed = result in FAILED_RESULTS
            entry = self._add(ERROR if failed else INFO, 'command', 'Команда {}: {}{}'.format(
                name, result, ' — ' + text if text else ''), now)
            if failed:
                for t, text_entry in self._texts:
                    if now - PAIR_BEFORE_S <= t <= now:
                        entry.related.append(text_entry.text)
                self._commands.append((now, entry))
        self._drain()
        return entry

    def expect_mode(self, custom_mode, within_s=EXPECT_MODE_S):
        """Stage 4: we asked for this mode; the next change to it is not "змінено автопілотом"."""
        with self._lock:
            self._expected_mode = (custom_mode, time.perf_counter() + within_s)

    def add(self, level, source, text):
        """Any other entry (tools)."""
        entry = self._add(level, source, text, time.perf_counter())
        self._drain()
        return entry

    # -- link events (link thread) ---------------------------------------------------------------
    def _on_target(self, ident):
        with self._lock:
            self._target = ident

    def _on_state(self, old, new, status):
        level = STATE_LEVEL.get(new, INFO)
        extra = ''
        if status.reconnecting:
            extra = ' (перепідключення)'
        self._add(level, 'link', "Зв'язок: {} → {}{}".format(old.value, new.value, extra), time.perf_counter())
        if new == LinkState.CONNECTED:
            with self._lock:
                self._reconnects = (0, 0.0)
        self._drain()

    def _on_hint(self, code, text):
        if code is not None:
            self._add(WARNING, 'link', text, time.perf_counter())
            self._drain()

    def _on_reconnect(self, attempt, error):
        now = time.perf_counter()
        with self._lock:
            one_by_one, last = self._reconnects
            if one_by_one < REPEAT_FIRST:
                self._reconnects = (one_by_one + 1, now)
            elif now - last >= REPEAT_EVERY_S:
                self._reconnects = (one_by_one, now)
            else:
                return
        self._add(WARNING, 'link', 'Повторне підключення, спроба {}: {}'.format(attempt, error), now)
        self._drain()

    def _on_streams(self, report):
        if not report.checked:
            return
        now = time.perf_counter()
        how = report.method + (' (замість SET_MESSAGE_INTERVAL: {})'.format(report.fallback_reason)
                               if report.fallback_reason else '')
        self._add(INFO, 'streams', 'Запит телеметрії ({}): {}; {}{}'.format(
            report.reason, how, ', '.join('{} {:g} Гц'.format(k, v) for k, v in report.requested.items()),
            '; вимкнено {}'.format(len(report.trimmed)) if report.trimmed else ''), now)
        for problem in report.problems:
            self._add(WARNING, 'streams', 'Не надходить як запитано: ' + problem, now)
        self._drain()

    def _on_message(self, msg, now):
        mtype = msg.get_type()
        if mtype not in ('STATUSTEXT', 'HEARTBEAT'):
            return
        with self._lock:
            target = self._target
            if target is None or msg.get_srcSystem() != target.sysid:
                return
            if mtype == 'STATUSTEXT':
                self._statustext(msg, now)
            elif msg.get_srcComponent() == target.compid:
                self._heartbeat(msg, now, target)
        self._drain()

    # -- STATUSTEXT --------------------------------------------------------------------------------
    def _statustext(self, msg, now):
        self._flush_chunks(now=now)
        raw = statustext_bytes(msg)
        text_id = getattr(msg, 'id', 0) or 0
        if text_id == 0:
            self._text_entry(msg.severity, raw, now, (msg.get_srcSystem(), msg.get_srcComponent()))
            return
        key = (msg.get_srcSystem(), msg.get_srcComponent(), text_id)
        chunks, severity, first = self._chunks.get(key, ({}, msg.severity, now))
        chunks[getattr(msg, 'chunk_seq', 0) or 0] = raw
        self._chunks[key] = (chunks, severity, first)
        if self._complete(chunks):
            self._finish_chunks(key)

    @staticmethod
    def _complete(chunks):
        """The NUL-terminated (last) chunk has come, and every chunk before it."""
        last = next((seq for seq, raw in chunks.items() if NUL in raw), None)
        return last is not None and all(seq in chunks for seq in range(last + 1))

    def _finish_chunks(self, key):
        chunks, severity, first = self._chunks.pop(key)
        seqs = sorted(chunks)
        raw = b''.join(chunks[s].split(NUL, 1)[0] for s in seqs)
        missing = not self._complete(chunks)
        self._text_entry(severity, raw, first, key[:2], suffix=' […частину втрачено]' if missing else '')

    def _flush_chunks(self, now=None, force=False):
        now = time.perf_counter() if now is None else now
        for key in [k for k, (_c, _s, first) in self._chunks.items() if force or now - first > CHUNK_TIMEOUT_S]:
            self._finish_chunks(key)

    def _text_entry(self, severity, raw, t, src, suffix=''):
        text = clean_text(raw) + suffix
        source = 'autopilot' if self._target and src == (self._target.sysid, self._target.compid) else \
            'компонент {}/{}'.format(*src)
        entry = self._add(SEVERITY_LEVEL.get(severity, INFO), source, text, t)
        self._texts.append((t, entry))
        for t_cmd, command in self._commands:          # a failed command just before: pair them
            if 0 <= t - t_cmd <= PAIR_AFTER_S:
                command.related.append(text)
                entry.related.append(command.text)

    # -- vehicle state -----------------------------------------------------------------------------
    def _heartbeat(self, msg, now, target):
        from robot.profiles import is_armed
        armed, mode = is_armed(msg.base_mode), msg.custom_mode
        name = target.profile.mode_name(mode)
        previous, self._vehicle = self._vehicle, (armed, mode)
        if previous is None:
            self._add(INFO, 'vehicle', 'Стан: {}, режим {}'.format('озброєно' if armed else 'не озброєно', name),
                      now)
            return
        if armed != previous[0]:
            self._add(WARNING if armed else INFO, 'vehicle', 'Озброєно' if armed else 'Роззброєно', now)
        if mode != previous[1]:
            expected = self._expected_mode
            ours = expected is not None and expected[0] == mode and now <= expected[1]
            if ours:
                self._expected_mode = None
            self._add(INFO if ours else WARNING, 'vehicle', 'Режим {} → {}{}'.format(
                target.profile.mode_name(previous[1]), name, '' if ours else ' (змінено автопілотом)'), now)

    # -- entries and the file ---------------------------------------------------------------------
    def _add(self, level, source, text, t):
        """A new entry; listeners get it from _drain(), after the caller released the lock."""
        with self._lock:
            if self._closed:
                return Entry(0, self.clock(), t, level, source, text)     # not kept, not written
            self._seq += 1
            entry = Entry(self._seq, self.clock(), t, level, source, text)
            self._entries.append(entry)
            self._outbox.append(entry)
        return entry

    def _drain(self):
        """Write the new entries to the file and hand them to the listeners (without the lock held for
        the listeners; a paired text added meanwhile is in `related` already)."""
        with self._lock:
            entries, self._outbox = self._outbox, []
            for entry in entries:
                self._write(entry)
        for entry in entries:
            self._notify(entry)

    def _robot(self):
        if self.robot_name:
            name = self.robot_name
        elif self._target is not None:
            name = '{}-{}'.format(self._target.profile.name, self._target.sysid)
        else:
            name = 'robot'
        return ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in name)

    def _robot_unknown(self):
        return '{robot}' in self.settings.journal_file and not self.robot_name and self._target is None

    def _write(self, entry):
        if not self.settings.journal_file:
            return
        if self._robot_unknown() and not self._closed:
            self._unwritten.append(entry)       # its file is named after the vehicle: wait for it
            return
        self._write_held()
        self._write_file(entry)

    def _write_held(self):
        while self._unwritten:
            self._write_file(self._unwritten.popleft())

    def _write_file(self, entry):
        path = self.settings.journal_file.format(date=entry.time.strftime('%Y-%m-%d'), robot=self._robot())
        try:
            if path != self._file_path:
                self._close_file()
                directory = os.path.dirname(path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                self._file = open(path, 'a', encoding='utf-8')
                self._file_path = path
            self._file.write(entry.to_json() + '\n')
            self._file.flush()
        except OSError as exc:
            self._errors('file', 'journal file %s: %s', path, exc)

    def _notify(self, entry):
        for fn in list(self._listeners['entry']):
            try:
                fn(entry)
            except Exception as exc:          # a consumer's bug must not stop the link thread
                self._errors('listener', 'journal listener %r failed: %s', fn, exc)
