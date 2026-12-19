"""S10 U2: the window's journal (Qt-free): what the operator did and what the program did, with where it came from.

    journal = UiJournal()
    journal.subscribe(lambda entry: print(entry.line()))
    journal.operator(SOURCE_KEYBOARD, 'Пробіл → СТОП')     # «Клавіатура: Пробіл → СТОП», source 'operator'
    journal.add(WARNING, 'відео', 'камера front: перепідключення')

Entries are robot.journal.Entry, so the robot's journal (U4) and this one read the same. Sources of an operator
action (S10): «Консоль», «Екран», «Пульт», «Клавіатура». Addresses are masked (robot.privacy), as in the robot
journal.
"""
import collections
import datetime
import logging
import threading
import time

from robot import privacy
from robot.journal import ERROR, INFO, OPERATOR, WARNING, Entry  # noqa: F401  (levels re-exported)

log = logging.getLogger(__name__)

SOURCE_CONSOLE = 'Консоль'
SOURCE_SCREEN = 'Екран'
SOURCE_REMOTE = 'Пульт'
SOURCE_KEYBOARD = 'Клавіатура'
SIZE = 2000


class UiJournal:
    def __init__(self, size=SIZE, clock=datetime.datetime.now):
        self._clock = clock
        self._lock = threading.Lock()
        self._entries = collections.deque(maxlen=size)
        self._seq = 0
        self._listeners = []

    def subscribe(self, fn):
        with self._lock:
            self._listeners.append(fn)

        def unsubscribe():
            with self._lock:
                if fn in self._listeners:
                    self._listeners.remove(fn)
        return unsubscribe

    def entries(self):
        with self._lock:
            return list(self._entries)

    def add(self, level, source, text):
        with self._lock:
            self._seq += 1
            entry = Entry(self._seq, self._clock(), time.perf_counter(), level, source, privacy.mask(str(text)))
            self._entries.append(entry)
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(entry)
            except Exception as error:       # a listener never breaks the journal (the window may be closing)
                log.warning('journal listener failed: %s', error)
        return entry

    def operator(self, origin, text):
        """An operator action: «<origin>: <text>» (origin: SOURCE_KEYBOARD, SOURCE_SCREEN, ...)."""
        return self.add(INFO, OPERATOR, '{}: {}'.format(origin, text))
