"""S17 F: who sends to our port now, for the window «Показати роботів» (ui.robot_list). Qt-free, a thread of its own.

    found = RobotList(14550, 'auto', store=ProfileStore(), current='robot1')
    found.rows          # Row: address, robot, ARM, the profile it is already in
    found.note          # why nobody is heard, or ''
    found.close()       # ends the thread and frees the port

The list opens the port itself, so the link must be closed before and may open only after close(). It listens to UDP, and
for the types Auto and TCP listen to TCP calls, too. Nothing is sent to anybody but the question for the board uid (twice
at most, only to a robot in DISARM: robot.heard). typed: the LinkSettings of a robot that was looked for in vain or has
several robots behind its address; only that typed address is still asked, for `typed_s` seconds.
"""
import dataclasses
import logging
import threading
import time

from robot import reasons
from robot.heard import HeardRobots
from robot.mapping_transfer import known_keys
from robot.search import NOT_FOUND_S, PREFER_UDP_S, RobotSearch, is_ip, look_up
from robot.settings import LinkSettings

log = logging.getLogger(__name__)
STEP_S = 0.05
PUBLISH_S = 0.2
QUIET_CODES = ('others', 'off', 'port')          # the list itself says who is there


@dataclasses.dataclass(frozen=True)
class Row:
    ip: str
    sysid: int
    robot: str                        # «ArduRover, №1»
    armed: bool
    twins: bool                       # two robots with one address and one number: nobody can pick one of them
    path: str                         # 'udp' or 'tcp'
    uid: str = None
    names: tuple = ()                 # the profiles it is already in
    mine: bool = False                # the robot of the profile the list was opened for

    @property
    def key(self):
        return self.ip, self.sysid


class Owners:
    """Which profile a heard robot belongs to: by the board uid, else by the address."""

    def __init__(self, store, current=''):
        self.current, self.profiles, self._names = current, [], []
        directory = store.known_directory
        for name, profile in store.all().items():
            if profile.type == 'serial':
                continue
            known = store.known.get(profile.ident)
            uids = {known.uid} if known is not None and known.uid else {key.split('-', 1)[1] for key in
                                                                       known_keys(profile.settings(), directory)
                                                                       if ':' not in key and '-' in key}
            self.profiles.append((name, profile.host.lower(), uids))
            if profile.host and not is_ip(profile.host):
                out = {}
                self._names.append((name, out))
                threading.Thread(target=look_up, args=(profile.host, out), name='robot-list-name', daemon=True).start()

    def of(self, row):
        """(names, is it the robot of the current profile)."""
        ips = {name: out['ip'] for name, out in self._names if 'ip' in out}
        by_board = [name for name, _host, uids in self.profiles if row.uid and row.uid in uids]
        names = list(by_board)
        for name, host, uids in self.profiles:
            if row.ip in (host, ips.get(name)) and name not in by_board:
                other = bool(row.uid and uids)
                names.append(name + ' (інша плата)' if other else name)
        return tuple(names), self.current in names


class RobotList:
    def __init__(self, port, kind='auto', bind_host='0.0.0.0', store=None, current='', typed=None, typed_s=0.0):
        """port: ours. kind: the type of the profile. store: robot_profiles.ProfileStore for «Уже в профілі»."""
        self.port, self.kind = port, kind
        self.rows, self.note = (), ''
        self.answered = ''                      # the method by which the typed address answered meanwhile
        self._owners = Owners(store, current) if store is not None else None
        self._stop = threading.Event()
        if typed is not None and typed.host:
            settings = dataclasses.replace(typed, local_port=port)
            methods = list(settings.search_methods)
        else:
            settings, methods, typed_s = LinkSettings('udp_listen', '', port, bind_host=bind_host), ['udp_listen'], 0.0
            if kind in ('auto', 'tcp_listen'):
                methods.append('tcp_listen')
        if not any(m.startswith('udp') for m in methods):
            methods.append('udp_listen')
        self._thread = threading.Thread(target=self._run, args=(settings, methods, typed_s), name='robot-list', daemon=True)
        self._thread.start()

    @property
    def alive(self):
        return self._thread.is_alive()

    def close(self, wait_s=1.0):
        """True once the port is free."""
        self._stop.set()
        self._thread.join(wait_s)
        return not self.alive

    # -- the thread --------------------------------------------------------------------------------------------
    def _run(self, settings, methods, typed_s):
        search = None
        try:
            heard = HeardRobots()
            search = RobotSearch(settings, methods, heard=heard, asking=True, keep=True)
            published, first = 0.0, None
            while not self._stop.is_set():
                search.step(STEP_S)
                now = time.perf_counter()
                proven = bool(search.verdicts) and search.refusal is None and not self.answered       # about to be told
                if typed_s and now - search.opened > typed_s and not (proven or search.checking(now)):
                    typed_s = 0.0
                    search.leave_typed_alone()
                if now - published >= PUBLISH_S:
                    published = now
                    self.rows = tuple(self._row(r) for r in heard.rows(now))
                    self.note = self._why_nobody(search, now)
                if typed_s and search.verdicts and search.refusal is None:
                    first = first or now
                    udp = next((m for m in search.verdicts if m.startswith('udp')), None)
                    if udp or now - first > PREFER_UDP_S:
                        self.answered = udp or next(iter(search.verdicts))
        except Exception as exc:
            log.exception('the list of robots stopped')
            self.note = 'Список зупинився: {}'.format(exc)
        finally:
            if search is not None:
                search.close()

    def _row(self, r):
        row = Row(r.ip, r.sysid, r.robot, r.armed, r.twins, r.path, r.uid)
        if self._owners is None:
            return row
        names, mine = self._owners.of(row)
        return dataclasses.replace(row, names=names, mine=mine)

    def _why_nobody(self, search, now):
        """What hinders the list for certain (a busy port, the firewall)."""
        for code, fmt, _when in search.failures.values():
            if code == 'listen_busy':
                return search.busy_text(fmt) + '.'
        if self.rows or now - search.opened < NOT_FOUND_S:
            return ''
        return reasons.text([r for r in reasons.reasons(search.evidence(now, ended=True)) if r.code not in QUIET_CODES])
