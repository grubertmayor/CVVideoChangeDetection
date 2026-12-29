"""Journal: one place for what the operator must be able to read later ("why did it not arm?").

    journal = Journal(link, streams=streams, settings=JournalSettings(journal_file='logs/robot/{date}_{time}_{robot}.jsonl'))
    journal.subscribe('entry', lambda entry: print(entry.line()))
    journal.entries()                           # the ring buffer (journal_size), oldest first
    journal.command('ARM', 'DENIED')            # stage 4; paired with STATUSTEXT around it
    journal.operator('Пульт: SF → ARM (запит)') # S4.6.1: an operator action (ІНФО, source 'operator')
    journal.expect_mode(custom_mode)            # stage 4: the next change to it is ours, not external
    journal.close()

Entries: time, level (АВАРІЯ / КРИТИЧНО / ПОМИЛКА / ПОПЕРЕДЖЕННЯ / ІНФО / НАЛАГОДЖЕННЯ), source (autopilot,
link, vehicle, streams, command), text; STATUSTEXT entries keep their MAV_SEVERITY.
- STATUSTEXT of the target system: EMERGENCY / ALERT АВАРІЯ, CRITICAL КРИТИЧНО, ERROR ПОМИЛКА, WARNING
  ПОПЕРЕДЖЕННЯ, NOTICE / INFO ІНФО, DEBUG НАЛАГОДЖЕННЯ; an arming refusal ("PreArm:" / "Arm:", any
  severity; ArduPilot sends them CRITICAL) is ПОМИЛКА. MAVLink 2 chunks (id, chunk_seq) reassembled; the
  text decoded from the raw bytes (UTF-8, bad bytes replaced, control chars dropped).
- Link: state changes, hints, reconnect attempts (the first REPEAT_FIRST, then one per REPEAT_EVERY_S).
  CONNECTED <-> DEGRADED is debounced (the link state itself is not): a state is journaled once it lasted
  STABLE_S; shorter flaps make one episode (S7 C1): one line when it starts, one summary with the count once
  no flap came for FLAP_WINDOW_S (or at LOST / close). LOST and leaving LOST at once.
- Vehicle: armed / disarmed, mode changes; one announced with expect_mode() / expect_armed() (stage 4) is
  "нашою командою", any other "змінено не нами" (the autopilot, e.g. a failsafe, or another GCS).
- Stream request results and missing messages (robot/streams.py).
- command(name, result, text): the robot's answer in words (S4.6.1): «ARM прийнято (нашою командою)»,
  «ARM відхилено автопілотом (DENIED): PreArm: …», «DISARM: немає відповіді робота (TIMEOUT)». A DENIED /
  FAILED result is paired with the target's STATUSTEXT from PAIR_BEFORE_S before to PAIR_AFTER_S after it
  (ArduPilot sends "PreArm: ..." just before its COMMAND_ACK; one already in is quoted in the text).
- operator(text): what the operator did, with the control it came from («Пульт: SB → РЕВЕРС увімкнено»,
  «Клавіатура: Пробіл → СТОП»); source 'operator', level ІНФО. Sticks are never journaled.
Optional JSON Lines file: `journal_file` with {date} / {time} (the run's start) and {robot} (the profile name, else
sysidN) placeholders. S6.10.9: a file per run, never appended to: an existing name gets _2, _3, ...
(robot.run_files). File errors are logged rate-limited and never stop the journal.
"""
import collections
import dataclasses
import datetime
import json
import logging
import os
import threading
import time

from robot import privacy, run_files
from robot.link import REFUSALS, LinkState, _RateLimitedLog
from robot.settings import METHOD_TITLES, JournalSettings

log = logging.getLogger(__name__)

EMERGENCY, CRITICAL, ERROR, WARNING, INFO, DEBUG = (
    'АВАРІЯ', 'КРИТИЧНО', 'ПОМИЛКА', 'ПОПЕРЕДЖЕННЯ', 'ІНФО', 'НАЛАГОДЖЕННЯ')
# MAV_SEVERITY 0 EMERGENCY, 1 ALERT, 2 CRITICAL, 3 ERROR, 4 WARNING, 5 NOTICE, 6 INFO, 7 DEBUG
SEVERITY_LEVEL = {0: EMERGENCY, 1: EMERGENCY, 2: CRITICAL, 3: ERROR, 4: WARNING, 5: INFO, 6: INFO, 7: DEBUG}
ARMING_REFUSAL = ('PreArm:', 'Arm:')     # ArduPilot / PX4 arming refusals: ПОМИЛКА whatever the severity
OURS, NOT_OURS = ' (нашою командою)', ' (змінено не нами)'
STABLE_S = 1.0                    # a DEGRADED / recovery is journaled once it lasted this long
JOURNAL_TIME_STEP = datetime.timedelta(milliseconds=1)      # S7 C1: the least step between two entries' times
FLAP_WINDOW_S = 30.0              # S7 C1: a flap episode ends after this long without a flap (was a 10 s window)
FLAPPING = (LinkState.CONNECTED, LinkState.DEGRADED)
STATE_LEVEL = {LinkState.LOST: ERROR, LinkState.DEGRADED: WARNING, LinkState.CONNECTED: INFO}
FAILED_RESULTS = ('DENIED', 'FAILED')
OPERATOR = 'operator'
REFUSAL_PREFIXES = ARMING_REFUSAL + ('Disarm', 'Arm', 'PreArm', 'Mode', 'Throttle')
PAIR_BEFORE_S = 1.0
PAIR_AFTER_S = 1.0
CHUNK_TIMEOUT_S = 2.0             # an unfinished chunked STATUSTEXT is flushed after this
PENDING_MAX_S = 15.0              # S7 C5: an unanswered ARM / DISARM counts as ours this long at most
EXPECT_MODE_S = 5.0               # expect_mode() / expect_armed(): how long our change is awaited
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
    severity: int = None              # MAV_SEVERITY of a STATUSTEXT entry
    quoted: str = None                # the related text quoted in `text` (shown once)

    def line(self):
        related = list(self.related)
        if self.quoted in related:
            related.remove(self.quoted)
        extra = ' | ' + ' | '.join(related) if related else ''
        return '{} [{}] {}: {}{}'.format(self.time.strftime('%H:%M:%S.%f')[:-3], self.level, self.source,
                                         self.text, extra)

    def to_json(self):
        return json.dumps({'seq': self.seq, 'time': self.time.isoformat(timespec='milliseconds'),
                           'level': self.level, 'source': self.source, 'text': self.text,
                           'related': self.related, 'severity': self.severity}, ensure_ascii=False)


def plural(n, one, few, many):
    """Ukrainian plural: 1 перемикання, 2 перемикання, 5 перемикань."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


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
    def __init__(self, link, streams=None, settings=None, robot_name=None, clock=datetime.datetime.now,
                 monotonic=time.perf_counter):
        self.link = link
        self.settings = (settings or JournalSettings()).validate()
        self.robot_name = robot_name
        self.clock = clock
        self._last_wall = None            # S7 C1: the time of the last entry (times only go forward)
        self._monotonic = monotonic       # the link-state debounce and expect_*() deadlines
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
        self._expected_armed = []         # S7 C5: [armed, until, pending, start, window] per ARM / DISARM we sent
        self._flaps = None                # (episode start, switches, max HB interval, last flap): S7 C1
        self._outage = None               # (start, tx at start, source, failsafe seen): S11 A2
        self._reconnects = (0, 0.0)       # (attempts journaled one by one, last entry t)
        self._file = None
        self._file_path = None
        self._started = clock()           # S6.10.9: {date} / {time} of this run
        self._paths = {}                  # the formatted name -> the file of this run (unique, never appended)
        self._outbox = []                 # entries to hand to listeners once the lock is released
        self._unwritten = collections.deque(maxlen=self.settings.journal_size)    # before {robot} is known
        self._closed = False
        status = link.status()
        self._target = status.target
        self._shown = status.state        # the link state the journal last showed
        self._actual = (status.state, status.state, monotonic())    # (state, previous, since)
        self._unsubscribe = [link.subscribe('message', self._on_message), link.subscribe('target', self._on_target),
                             link.subscribe('state', self._on_state), link.subscribe('hint', self._on_hint),
                             link.subscribe('reconnect', self._on_reconnect)]
        try:                                   # S6.7.6; a link without the event (a test stub) is fine
            self._unsubscribe.append(link.subscribe('bad_data', self._on_bad_data))
            self._unsubscribe.append(link.subscribe('foreign_heartbeat', self._on_foreign_heartbeat))
            self._unsubscribe.append(link.subscribe('foreign_control', self._on_foreign_control))
            self._unsubscribe.append(link.subscribe('udp_conflict', lambda: self.add(
                WARNING, 'link', 'На цьому порту є інший робот з таким самим sysid')))
            self._unsubscribe.append(link.subscribe('choice', self._on_choice))
        except ValueError:
            pass
        if streams is not None:
            unsubscribe = streams.subscribe('report', self._on_streams)
            if callable(unsubscribe):
                self._unsubscribe.append(unsubscribe)

    def close(self):
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        status = self.link.status()           # S11 A2: a LOST episode still open at close gets its summary
        with self._lock:
            self._flush_chunks(force=True)
            self._link_tick(self._monotonic())
            self._flush_flaps()
            if self._outage is not None:
                self._finish_outage(self._monotonic(), status)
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

    def flap_count(self):
        """S10 U4: switches in the open flap episode (0 = none open): the top bar's «нестабільний ×N»."""
        with self._lock:
            return self._flaps[1] if self._flaps is not None else 0

    # -- the API for later stages ------------------------------------------------------------------
    def command(self, name, result, text=None):
        """A command result (stage 4). DENIED / FAILED pairs with the target's STATUSTEXT around it."""
        now = time.perf_counter()
        with self._lock:
            failed = result in FAILED_RESULTS
            window = [e for t, e in self._texts if now - PAIR_BEFORE_S <= t <= now] if failed else []
            before = [e.text for e in window]
            # the reason quoted: the newest refusal from the autopilot itself, never another component's text
            reason = next((e.text for e in reversed(window) if e.source == 'autopilot'
                           and e.text.startswith(REFUSAL_PREFIXES)), None)
            if name in ('ARM', 'DISARM'):
                self._armed_answer(name, result)
            if result == 'ACCEPTED':
                words = '{} прийнято (нашою командою)'.format(name)
            elif failed:
                words = '{} відхилено автопілотом ({}){}'.format(name, result, ': ' + reason if reason else '')
            elif result == 'TIMEOUT':
                words = '{}: немає відповіді робота (TIMEOUT)'.format(name)
            else:
                words = '{}: {}'.format(name, result)
            entry = self._add(ERROR if failed or result == 'TIMEOUT' else INFO, 'command', '{}{}'.format(
                words, ' — ' + text if text else ''), now)
            if failed:
                entry.related.extend(before)
                entry.quoted = reason
                self._commands.append((now, entry))
        self._drain()
        return entry

    def operator(self, text):
        """An operator action (S4.6.1): «Пульт: SF → ARM (запит)», «Клавіатура: Пробіл → СТОП»."""
        return self.add(INFO, OPERATOR, text)

    def expect_mode(self, custom_mode, within_s=EXPECT_MODE_S):
        """Stage 4: we asked for this mode; the next change to it is "нашою командою"."""
        with self._lock:
            self._expected_mode = (custom_mode, self._monotonic() + within_s)

    def expect_armed(self, armed, within_s=EXPECT_MODE_S):
        """Stage 4: we sent ARM / DISARM; the next change to it is "нашою командою". S7 C5: each command is kept
        (a later one does not cancel it); while it is unanswered it stays valid (up to PENDING_MAX_S), and its ACK
        ACCEPTED starts the window again, so the HEARTBEAT and the ACK may come in either order."""
        now = self._monotonic()
        with self._lock:
            self._expected_armed = [e for e in self._expected_armed if self._expectation_alive(e, now)]
            self._expected_armed.append([bool(armed), now + within_s, True, now, within_s])

    @staticmethod
    def _expectation_alive(e, now):
        return now <= e[1] or (e[2] and now - e[3] <= PENDING_MAX_S)

    def _armed_answer(self, name, result):
        """S7 C5 (under the lock): the ACK of our ARM / DISARM: accepted restarts its window, else it is dropped."""
        armed = name == 'ARM'
        now = self._monotonic()
        for e in reversed(self._expected_armed):
            if e[0] == armed and e[2]:
                if result in FAILED_RESULTS or result == 'UNSUPPORTED':     # a refusal: nothing will change
                    self._expected_armed.remove(e)
                elif result in ('ACCEPTED', 'TIMEOUT'):         # TIMEOUT: the ACK may be the lost one
                    e[1], e[2] = now + e[4], False
                # IN_PROGRESS / TEMPORARILY_REJECTED (retried): still pending
                return

    def add(self, level, source, text):
        """Any other entry (tools)."""
        entry = self._add(level, source, text, time.perf_counter())
        self._drain()
        return entry

    # -- link events (link thread) ---------------------------------------------------------------
    def _on_target(self, ident):
        with self._lock:
            self._target = ident

    def _on_choice(self, code, info):
        """S17: how the robot was told from the others; never an address."""
        how, n = METHOD_TITLES.get(info['how'], info['how']), info['others']
        if info.get('auto'):
            how = 'Auto → ' + how
        with self._lock:
            if info.get('heartbeat') is not None and self._target is not None and self._vehicle is None:
                self._heartbeat(info['heartbeat'], time.perf_counter(), self._target)
        if code == 'typed_address':
            self.add(INFO, 'link', 'Відповідає введена адреса ({})'.format(how))
        elif code == 'other_address':
            self.add(INFO, 'link', 'Робот відповідає з іншої адреси, перевірено: це він ({})'.format(how))
        elif code == 'others':
            self.add(INFO, 'link', 'На цьому порту чути ще {} {}: програма їм нічого не надсилає'.format(
                n, plural(n, 'робота', 'роботи', 'роботів')))
        elif self._target is not None:                           # before the choice the hint says it
            self.add(ERROR, 'link', REFUSALS[code] + ': ARM заборонено')

    def _on_state(self, old, new, status):
        now = self._monotonic()
        with self._lock:
            if new == LinkState.CONNECTED:
                self._reconnects = (0, 0.0)
            if new == LinkState.LOST and old != LinkState.LOST and self._outage is None:
                self._outage = (now, getattr(status, 'tx_packets', 0) or 0, getattr(status, 'source', None), False)
            if old in FLAPPING and new in FLAPPING and self._shown in FLAPPING:
                self._flap_change(old, new, now, status)
            else:                                    # LOST, leaving LOST, connecting: at once
                self._flush_flaps()
                self._link_tick(now)
                extra = ' (перепідключення)' if status.reconnecting else ''
                self._add(STATE_LEVEL.get(new, INFO), 'link', "Зв'язок: {} → {}{}".format(
                    old.value, new.value, extra), now)
                self._shown, self._actual = new, (new, old, now)
                if old == LinkState.LOST and new != LinkState.LOST and self._outage is not None:
                    self._finish_outage(now, status)      # one summary when the episode ends
        self._drain()

    def _finish_outage(self, now, status):
        """S11 A2: one line per LOST episode: its duration, our TX, failsafe and a possible relay switch.
        Called with the lock held; addresses are masked by _add()."""
        start, tx_start, source_before, failsafe = self._outage
        self._outage = None
        tx = max(0, (getattr(status, 'tx_packets', 0) or 0) - tx_start)
        source_after = getattr(status, 'source', None)
        changed = bool(source_before and source_after and source_before != source_after)
        if changed:
            source = 'так ({} → {})'.format(source_before, source_after)
        else:
            source = 'ні ({})'.format(source_after or source_before or 'невідомо')
        self._add(WARNING, 'link', "Втрата зв'язку (підсумок): {:.1f} с, надіслано {} пакетів, "
                  'Radio Failsafe: {}, адреса робота змінилася: {}'.format(
                      max(0.0, now - start), tx, 'так' if failsafe else 'ні', source), now)

    # -- CONNECTED <-> DEGRADED debounce (under the lock) ------------------------------------------
    def _flap_change(self, old, new, now, status):
        self._link_tick(now)                          # the state that is ending may have lasted STABLE_S
        state, _from, since = self._actual
        if state != self._shown:                     # a deviation shorter than STABLE_S ended: a flap
            hb = status.hb_interval_max_window_s or status.heartbeat_age_s or 0.0
            if self._flaps is None:                  # S7 C1: the episode starts: one line, then the summary
                self._add(WARNING, 'link', "Зв'язок нестабільний: короткі перемикання {} ↔ {}, вік HB до {:.1f} с; "
                          'якщо триватимуть — підсумок після {:g} с без них'.format(
                              self._shown.value, state.value, hb, FLAP_WINDOW_S), since, back_s=max(0.0, now - since))
                self._flaps = (since, 0, 0.0, now)
            start, count, hb_max, _last = self._flaps
            self._flaps = (start, count + 2, max(hb_max, hb), now)
        self._actual = (new, old, now)

    def _link_tick(self, now):
        state, old, since = self._actual
        if state is not None and state != self._shown and now - since >= STABLE_S:
            self._add(STATE_LEVEL.get(state, INFO), 'link', "Зв'язок: {} → {}".format(old.value, state.value),
                      since, back_s=now - since)
            self._shown = state
        if self._flaps is not None and now - self._flaps[3] >= FLAP_WINDOW_S:
            self._flush_flaps()

    def _flush_flaps(self):
        if self._flaps is None:
            return
        now = self._monotonic()
        start, count, hb_max, last = self._flaps
        self._flaps = None
        if count <= 2:                     # one flap: its start line already said it all
            return
        self._add(WARNING, 'link', "Зв'язок нестабільний (підсумок): {} {} за {:.1f} с, макс. вік HB {:.1f} с".format(
            count, plural(count, 'перемикання', 'перемикання', 'перемикань'), max(0.0, last - start), hb_max),
            start, back_s=0.0)

    def _on_hint(self, code, text):
        if code is not None:
            self._add(WARNING, 'link', text, time.perf_counter())
            self._drain()

    def _on_bad_data(self, count, reason, source):
        """S6.7.6: pymavlink's reason and the source address (the link sends it at most once per 30 s)."""
        self._add(WARNING, 'link', 'Пошкоджені дані MAVLink (BAD_DATA) від {}: {}; усього {} (можливі причини: '
                  'docs/robot_sim.md, розділ BAD_DATA)'.format(source, reason, count), time.perf_counter())
        self._drain()

    def _on_foreign_control(self, sysid, compid, kind, source):
        """S6.9.3: another program sends control commands to the robot (once per source and kind)."""
        ours = ' — той самий sysid, що й у нас' if sysid == getattr(self.link.settings, 'gcs_sysid', None) else ''
        self._add(WARNING, 'link', 'Інша програма (sysid {} compid {}{}) теж керує роботом: надсилає {} (від {}); її '
                                   'команди можуть перекривати наші. Керувати має одна програма: закрийте іншу або '
                                   'вимкніть у ній керування'.format(sysid, compid, ours, kind, source),
                  time.perf_counter())
        self._drain()

    def _on_foreign_heartbeat(self, sysid, compid, source):
        """S6.8.6: once per (sysid, compid) — the link sends it once."""
        self._add(INFO, 'link', 'Від {}: на цьому порту ще одна програма шле HEARTBEAT з неправильним CRC (sysid {}, '
                                'compid {}), не автопілот; на керування не впливає'.format(source, sysid, compid),
                  time.perf_counter())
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
        with self._lock:
            self._link_tick(self._monotonic())
        if mtype not in ('STATUSTEXT', 'HEARTBEAT'):
            self._drain()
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
        level = ERROR if text.startswith(ARMING_REFUSAL) else SEVERITY_LEVEL.get(severity, INFO)
        entry = self._add(level, source, text, t, severity=severity)
        if self._outage is not None and 'radio failsafe' in text.lower():
            start, tx_start, source_before, _failsafe = self._outage
            self._outage = (start, tx_start, source_before, True)   # S11 A2: both directions were down
        self._texts.append((t, entry))
        for t_cmd, command in self._commands:          # a failed command just before: pair them
            if 0 <= t - t_cmd <= PAIR_AFTER_S:
                command.related.append(entry.text)       # the masked text (S6.10.2)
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
        mono = self._monotonic()
        if armed != previous[0]:
            match = next((e for e in self._expected_armed if e[0] == armed and self._expectation_alive(e, mono)),
                         None)
            ours = match is not None
            if ours:
                self._expected_armed.remove(match)
            self._add(WARNING if armed else INFO, 'vehicle', '{}{}'.format(
                'Озброєно' if armed else 'Роззброєно', OURS if ours else NOT_OURS), now)
        if mode != previous[1]:
            expected = self._expected_mode
            ours = expected is not None and expected[0] == mode and mono <= expected[1]
            if ours:
                self._expected_mode = None
            self._add(INFO if ours else WARNING, 'vehicle', 'Режим {} → {}{}'.format(
                target.profile.mode_name(previous[1]), name, OURS if ours else NOT_OURS), now)

    # -- entries and the file ---------------------------------------------------------------------
    def _add(self, level, source, text, t, severity=None, back_s=0.0):
        """A new entry; listeners get it from _drain(), after the caller released the lock. A debounced
        link state is journaled late: back_s moves its wall time back to when it happened."""
        text = privacy.mask(text)          # S6.10.2: no address or port in the journal, in any form
        with self._lock:
            wall = self.clock() - datetime.timedelta(seconds=back_s)
            # S7 C1: the file is read in order: a debounced entry dated back must not land before one already
            # written, and two entries never share a time (the line shows milliseconds)
            if self._last_wall is not None and wall <= self._last_wall:
                wall = self._last_wall + JOURNAL_TIME_STEP
            if self._closed:
                return Entry(0, wall, t, level, source, text, severity=severity)     # not kept, not written
            self._seq += 1
            self._last_wall = wall
            entry = Entry(self._seq, wall, t, level, source, text, severity=severity)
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
            name = run_files.robot_label(sysid=self._target.sysid)      # S6.10.9: a raw connection -> sysidN
        else:
            name = 'robot'
        return run_files.safe_name(name)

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
        name = self.settings.journal_file.format(robot=self._robot(), **run_files.stamp_fields(self._started))
        path = name
        try:
            path = self._paths.get(name)
            if path is None or path != self._file_path:
                self._close_file()
                if path is None:                # this run's own new file, created exclusively (S6.10.9)
                    self._file, path = run_files.open_new(name, encoding='utf-8')
                    self._paths[name] = path
                else:                           # back to a file of this run: its own lines only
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
