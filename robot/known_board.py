"""S17 D: the robot a profile is for: which board answered, and what to do when another one does.

    memory = KnownRobots()                                 # robot_known/<profile id>.json in the robot settings folder
    memory.get(profile.ident)                              # Known(uid, sysid, mav_type, method) or None
    memory.update(profile.ident, uid='...', sysid=1)       # only the teleop process writes it while it drives
    guard = BoardGuard(known.uid if known else '')
    guard.refused(now) / guard.question(now)               # why ARM is refused / what to ask the operator, or None

The profiles' own file (cameras, layout, control values) is written by the window; what the teleop process learns goes to
a file of its own per profile, so neither overwrites the other's data. The address says which robot it is; the board only
makes the program stop and ask when the address leads somewhere else than last time. Qt-free, no sockets.
"""
import dataclasses
import json
import logging
import os
import re
import threading
import uuid

from robot.settings import METHODS, default_robot_settings_dir

log = logging.getLogger(__name__)

FOLDER = 'robot_known'
IDENT_RE = re.compile(r'^[0-9a-zA-Z_-]{1,64}$')
UNREAD_AFTER_S = 10.0              # a known board that does not answer: then the operator is asked

YES_LABEL = 'Так, це мій робот'
OTHER_BOARD = 'за цією адресою інший робот (інша плата)'
UNREAD_BOARD = 'не вдалося перевірити плату робота'
WAIT_BOARD = 'перевіряю плату робота'
PROMPTS = {
    OTHER_BOARD: 'За цією адресою інший робот (інша плата). Керування заблоковано: робот отримує лише нейтраль. Якщо це '
                 'справді ваш робот (наприклад, ви замінили плату), підтвердіть — введіть «так» і Enter.',
    UNREAD_BOARD: 'Не вдалося перевірити плату: робот не відповів, яка в нього плата (слабкий зв’язок?). Програма не може '
                  'впевнитися, що це той самий робот. Якщо це справді він, підтвердіть — введіть «так» і Enter; програма '
                  'питатиме плату далі.',
}


def new_ident():
    return uuid.uuid4().hex


@dataclasses.dataclass(frozen=True)
class Known:
    uid: str = ''
    sysid: int = 0
    mav_type: int = None
    method: str = ''               # how it was reached (robot.settings.METHODS), for type Auto

    @classmethod
    def from_json(cls, data):
        uid, sysid, mav_type, method = (data.get(k) for k in ('uid', 'sysid', 'mav_type', 'method'))

        def number(value, low, high):
            return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
        return cls(uid if isinstance(uid, str) else '', sysid if number(sysid, 0, 255) else 0,
                   mav_type if number(mav_type, 0, 255) else None, method if method in METHODS else '')


class KnownRobots:
    """One small file per profile, replaced as a whole: two programs that drive two robots never meet. A file that cannot
    be read or written is logged; then the board is learned anew."""

    def __init__(self, directory=None):
        self.folder = os.path.join(directory or default_robot_settings_dir(), FOLDER)
        self._lock = threading.Lock()

    def path(self, ident):
        if not isinstance(ident, str) or not IDENT_RE.match(ident):
            return None
        return os.path.join(self.folder, ident + '.json')

    def get(self, ident):
        path = self.path(ident)
        if path is None:
            return None
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning('known robot %s unreadable: %s', ident, exc)
            return None
        return Known.from_json(data) if isinstance(data, dict) else None

    def update(self, ident, **values):
        """Store these fields, keep the others. The Known as it is now."""
        path = self.path(ident)
        if path is None:
            return None
        with self._lock:
            old = self.get(ident)
            new = dataclasses.replace(old or Known(), **values)
            if new == old:
                return old
            try:
                os.makedirs(self.folder, exist_ok=True)
                tmp = '{}.{}.tmp'.format(path, os.getpid())
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(dataclasses.asdict(new), f)
                os.replace(tmp, path)
            except OSError as exc:
                log.warning('known robot %s not saved: %s', ident, exc)
        return new

    def forget(self, ident):
        path = self.path(ident)
        if path is None:
            return
        try:
            os.remove(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning('known robot %s not removed: %s', ident, exc)


class BoardGuard:
    """May the board that answers be driven? One per session of a profile; times are perf_counter seconds.

    A known board is waited for (WAIT_BOARD), another one is refused (OTHER_BOARD), one that cannot be read may be
    confirmed by the operator once per session (UNREAD_BOARD). Without a known board nothing is ever refused. A reconnect
    changes nothing until a board is read (S12: the robot is driven at once, its board is checked meanwhile)."""

    def __init__(self, uid):
        self.known = uid or ''
        self.read = ''                  # the board that answered last
        self.trusted = False            # «Так, це мій робот» without a board that could be read
        self._since = None              # the first connection of the session
        self._quiet = None              # the question the operator declined: not again before the next ARM

    def connected(self, now):
        if self._since is None:
            self._since = now

    def board(self, uid, _now):
        """A board answered. True when it is the first one of this profile: to be stored."""
        if not uid:
            return False
        self.read = uid
        if not self.known:
            self.known = uid
            return True
        return False

    @property
    def verified(self):
        return self.read != '' and self.read == self.known

    @property
    def wanted(self):
        """The board is still to be read: keep asking for it."""
        return self.known != '' and self.read == ''

    def refused(self, now):
        if not self.known or self.verified:
            return None
        if self.read:
            return OTHER_BOARD
        if self.trusted:
            return None
        return UNREAD_BOARD if self._late(now) else WAIT_BOARD

    def question(self, now):
        why = self.refused(now)
        return why if why in PROMPTS and why != self._quiet else None

    def _late(self, now):
        return self._since is not None and now - self._since >= UNREAD_AFTER_S

    def confirmed(self):
        """«Так, це мій робот»: the uid to store, '' when it could not be read."""
        self._quiet = None
        if self.read:
            self.known = self.read
            return self.read
        self.trusted = True
        return ''

    def declined(self):
        self._quiet = OTHER_BOARD if self.read else UNREAD_BOARD

    def asked_to_arm(self):
        """The operator wants to drive: a declined question may come back."""
        self._quiet = None
