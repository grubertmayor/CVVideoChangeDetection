"""S17: which sender is the robot behind the typed address. One rule for the link (robot.link) and the search
(robot.autodetect); no sockets here, the caller sends what due() asks for and hands over what came.

    check = RobotCheck(('100.64.0.12', 14550), now)
    for kind, value, addr in check.due(now): ...      # 'heartbeat' or 'number' (a TIMESYNC request) to send to addr
    if check.admits(addr, data, now):                 # False: a stranger, the datagram is thrown away unread
        for msg in parse(data): check.feed(msg, addr, now)
    verdict = check.verdict(now)                      # None = not decided yet

**The robot is the device behind the typed address; a sysid never decides which robot it is.**

- Packets whose source IP is the typed one are the robot's. The typed IP:port goes before other ports of that IP: one
  server may forward several robots on several ports.
- Another source IP must prove itself. We send secret random numbers (TIMESYNC, tc1 = 0) to the typed address ONLY; who
  returns one of them received it there, so it is that device. Commands then go to the typed address, the proven path.
- Everybody else is dropped before any parser of the link and is never written to, no HEARTBEAT either: a robot that
  has heard a ground station and loses it may start its failsafe.
- Several autopilots behind the address: two system ids alive at once -> 'several' (the user picks one); one system id
  with two clocks -> 'several_same', refused, nobody can tell them apart. A robot's answer carries its own clock: every
  number fixes the clock's offset between «sent» and «received», so answers of one autopilot have one offset in common
  and those of two do not, whatever the network loses or delays. Offsets nearer than UNEVEN_S are no proof: the clock of
  a simulated autopilot falls behind and catches up; two robots switched on together are told by a number both answered and
  by packet numbers that go back while the clock goes on, which one autopilot never does.
  A doubled request (two answers of one clock, one right after the other) is no second robot, and three numbers must
  speak for two before anything is refused. A refusal stays: nothing more is sent and nobody is picked later, the user
  acts.
- One robot is chosen only when a second one is next to impossible (MISS): the numbers that got one answer and the packet
  numbers that nobody else used both speak against it. While the packets look like two streams nobody is chosen; when that
  goes on for STREAMS_S, they are two.
- After the choice the check goes on for a while, and longer while the packet numbers look like two streams. A proven
  second address that falls silent may have changed: it is proven anew, the same way.
- Another port of the typed IP heard before the choice, or together with the chosen robot, is another robot for good. One
  first heard while ours is silent may be ours: the board uid tells (robot.link), and where it is not known the clock
  does (ours()): it runs on, or it started after our robot's last packet. Any other clock is another robot.

TCP (stream=True): the connection itself is the typed address; only the several-robots rule applies, with numbers of its
own: a number goes out once, on one path, or one robot reachable both ways would look like two.
"""
import collections
import dataclasses
import logging
import math
import random
import secrets

from robot.mavlink_v2 import UdpParsers, mavlink

log = logging.getLogger(__name__)

LISTEN_S = 0.5               # a fixed local port: listen this long before our first packet
ASK_EVERY_S = 0.4            # HEARTBEAT and number to the typed address until the robot is found
NUMBER_EVERY_S = 0.03        # numbers once something is heard behind the address: the decision needs about ten
NUMBER_LIFE_S = 10.0         # an answer may come late: 60 % loss and an RTT over 1 s are normal here
EXACT_WAIT_S = 1.0           # another port of the typed IP is heard: this long the typed port may still answer
QUIET_S = 0.85               # no answer to any number (no TIMESYNC): how long a second robot may still show itself
MAX_CHECK_S = 20.0           # decide with what there is this long after the first contact
MAX_QUIET_S = 6.0            # the same for a robot that answers no number at all
NAMES_S = 2.0                # several robots: their HEARTBEATs (once a second) say what to call them; wait this long
MISS = 1e-6                  # the accepted chance that a second robot stayed unseen because its packets were lost
WATCH_S = 10.0               # after the choice: keep looking for a second robot this long
WATCH_EVERY_S = 0.5
ODD_S = 5.0                  # packet numbers that look like two streams: ask on for this long after the last one ...
ODD_EVERY_S = 0.1            # ... this often
MOVED_S = 1.0                # a proven second address silent this long: prove the one the robot answers from now
DECIDE_EVERY_S = 0.05        # the decision is worked out again at most this often ...
RECHECK_EVERY_S = 0.25       # ... and this often after the choice
TWICE = 3                    # different numbers that must speak for a second autopilot
DOUBLED_S = 1.0              # a doubled request: the second answer comes at most this much later on the same clock ...
BACK_S = 0.12                # one autopilot never sends 128 packets in this time: its packet number is seen to go back
STREAM_HZ = 400.0            # ... and follows the first within the packets one autopilot sends in that time
UNEVEN_S = 0.5               # ArduPilot SITL on a busy PC: its clock jumps there and back, 0.2 s measured
SLACK_S = 0.06               # answers of two autopilots to one number come this close together
GROUP_GAP = 64               # sequence steps above this are no loss (another stream, a restart)
LATE_SEQ = 40                # a packet the network delayed is at most this far behind
REUSE_S = 6.0                # a packet number used for two packets within this time: two streams, unless the numbers went round
ODD_MIN = 3                  # this many packets that do not fit one stream ...
ODD_NOW_S = 3.0              # ... within this time look like two streams
STREAMS_S = 8.0              # ... and are two when that goes on this long: a restart is over after REUSE_S
HEARD_S = 5.0                # a vehicle behind the address that spoke within this time is there
PORT_GONE_S = 3.0            # another port of the typed IP silent this long was given up by whoever had it
BOOT_SLACK_S = 2.0           # the last packet of our robot was on its way up to this long before its board restarted

# HEARTBEAT types that are never the vehicle we drive, even with an autopilot field set
NON_VEHICLE_TYPES = frozenset(
    getattr(mavlink, name) for name in (
        'MAV_TYPE_GCS', 'MAV_TYPE_ADSB', 'MAV_TYPE_ONBOARD_CONTROLLER', 'MAV_TYPE_GIMBAL', 'MAV_TYPE_CAMERA',
        'MAV_TYPE_ANTENNA_TRACKER', 'MAV_TYPE_FLARM', 'MAV_TYPE_SERVO', 'MAV_TYPE_ODID', 'MAV_TYPE_BATTERY',
        'MAV_TYPE_CHARGING_STATION', 'MAV_TYPE_LOG', 'MAV_TYPE_OSD', 'MAV_TYPE_IMU', 'MAV_TYPE_GPS',
        'MAV_TYPE_WINCH')
    if hasattr(mavlink, name))


def is_vehicle_heartbeat(msg):
    """A HEARTBEAT from an autopilot of a vehicle (not a GCS, companion, camera, gimbal, ...)."""
    return msg.autopilot != mavlink.MAV_AUTOPILOT_INVALID and msg.type not in NON_VEHICLE_TYPES


def vehicle_in(data):
    """The sysid of a vehicle HEARTBEAT in a raw datagram, else None. Only frame headers are read (no parser, no CRC):
    enough to count the strangers, cheap enough for a thousand packets a second."""
    i, end = 0, len(data)
    while i + 8 <= end:
        if data[i] == 0xFD and i + 12 <= end:
            size, payload = 12 + data[i + 1] + (13 if data[i + 2] & 1 else 0), i + 10
            heartbeat, sysid = data[i + 7] == 0 and data[i + 8] == 0 and data[i + 9] == 0, data[i + 5]
        elif data[i] == 0xFE:
            size, payload, heartbeat, sysid = 8 + data[i + 1], i + 6, data[i + 5] == 0, data[i + 3]
        else:
            return None
        if heartbeat and data[i + 1] == 9 and payload + 6 <= end:
            if data[payload + 5] != mavlink.MAV_AUTOPILOT_INVALID and data[payload + 4] not in NON_VEHICLE_TYPES:
                return sysid
        i += size
    return None


@dataclasses.dataclass(frozen=True)
class Verdict:
    kind: str                         # 'one', 'several' (different system ids), 'several_same'
    key: tuple = None                 # (sysid, compid) of the robot
    source: tuple = None              # where its packets come from (None on TCP)
    destination: tuple = None         # where the commands go
    proven: bool = False              # another address than the typed one, proven by our numbers
    heartbeat: object = None          # its last HEARTBEAT and when it came
    heartbeat_at: float = None
    vehicles: tuple = ()              # ((sysid, compid), HEARTBEAT or None) of every autopilot behind the address


@dataclasses.dataclass
class _Answer:
    sent: float
    came: float
    clock: float                      # the autopilot's clock, s
    seq: int
    addr: tuple
    key: tuple


class _Source:
    """What came from one address:port behind the typed address."""

    def __init__(self, now):
        self.first = self.last = now
        self.times = collections.deque(maxlen=64)
        self.keys = {}                # (sysid, compid) -> [first, last, count] of autopilots
        self.heartbeats = {}          # (sysid, compid) -> (time, message)
        self.seqs = {}                # (sysid, compid) -> last sequence number
        self.recent = {}              # (key, sequence number) -> (time, the packet)
        self.received = self.lost = 0
        self.flows = {}               # (sysid, compid) -> [highest sequence number, how far they went, different ones heard]
        self.odd = 0                  # packets that do not fit one stream: a number used twice, far jumps back
        self.odd_at = self.odd_since = None
        self.odd_times = collections.deque(maxlen=ODD_MIN)

    def count(self, msg, key, now):
        self.last = now
        self.times.append(now)
        self.received += 1
        seq, last, data = msg.get_seq(), self.seqs.get(key), bytes(msg.get_msgbuf() or b'')
        old = self.recent.get((key, seq))
        if old is not None and (now - old[0] >= REUSE_S or self._round(key, seq, old[0])):
            old = None
        self.seqs[key] = seq
        self.recent[(key, seq)] = (now, data)
        gap = (seq - last - 1) % 256 if last is not None else 0
        if gap < GROUP_GAP:
            self.lost += gap
        if old is None:
            flow = self.flows.setdefault(key, [(seq - 1) % 256, 0, 0])
            ahead = (seq - flow[0]) % 256
            if ahead < 128:
                flow[0], flow[1] = seq, flow[1] + ahead
            if ahead < 128 or flow[1] > 256 - ahead:                  # not from before the first one
                flow[2] += 1
        if old[1] != data if old is not None else 128 <= gap < 255 - LATE_SEQ:
            self.odd += 1
            if self.odd_at is None or now - self.odd_at > ODD_NOW_S:
                self.odd_since = now
            self.odd_at = now
            self.odd_times.append(now)

    def _round(self, key, seq, since):
        """Did the numbers of this stream go round since then? It passed the opposite ones."""
        return any(self.recent.get((key, (seq + k) % 256), (0.0,))[0] > since for k in range(96, 161))

    def two_streams(self, now):
        """The packets look like two streams now."""
        return len(self.odd_times) == ODD_MIN and now - self.odd_times[0] <= ODD_NOW_S

    def unseen(self, key):
        """If two autopilots sent under this name, with packet numbers nearer than LATE_SEQ (others jump and are odd at
        once): the chance that no number was heard from both. They pass the same ones, one a little later."""
        _top, far, heard = self.flows.get(key, (0, 0, 0))
        if far <= LATE_SEQ:
            return 1.0
        u = 1.0 - math.sqrt(max(0.0, 1.0 - heard / (far + 2.0)))       # heard = from one of them or from both
        return ((2.0 - 2.0 * u) / (2.0 - u)) ** (heard * (far - LATE_SEQ) / far)

    @property
    def loss(self):
        total = self.lost + self.received
        return self.lost / total if total else 0.0


class RobotCheck:
    def __init__(self, address, now, listen_s=LISTEN_S, sysid=0, expected=0, write=True, stream=False, seed=None):
        """address: (ip, port) typed. write=False (UDP listen): never write first, so every port of the typed IP is
        equal and nobody else can prove itself. sysid: only this one is taken (picked by the user); expected: which one
        of several behind the address (an old profile), it filters nothing else."""
        self.address, self.write, self.stream = address, write, stream
        self.sysid, self.expected = sysid, expected
        self.opened = now
        self.ask_from = now + (listen_s if write else 0.0)
        self._random = (random.Random(seed) if seed is not None else secrets.SystemRandom())
        self.asked_at = None          # our first packet to the typed address
        self._next_ask = self.ask_from
        self._next_number = now
        self.closed_at = None         # ICMP: nobody listens on the typed port
        self.numbers = collections.OrderedDict()     # number -> (sent, addr)
        self.answers = {}             # number -> [_Answer]
        self.sources = {}             # address -> _Source behind the typed address
        self.proven = set()           # addresses (ip, port) a number came back from
        self.neighbours = set()       # other ports of the typed IP that are other robots
        self._typed_answered = False  # a number sent to the typed address came back
        self._found = {}              # strangers' HEARTBEATs that may turn out to be the robot's: addr -> [(t, msg)]
        self._candidates = UdpParsers()
        self._strangers = {}          # (ip, sysid) -> last HEARTBEAT
        self.dropped = 0              # datagrams of strangers thrown away
        self._not_before = 0.0
        self.uneven = set()           # (sysid, compid) whose clock was seen to jump (a simulated autopilot)
        self._clock_seen = {}         # (sysid, compid) -> its last known clock offset: the numbers themselves expire
        self._clock_now = {}          # the same from one later RTT request: wider, but a restart of the board is in it
        self._port_numbers = collections.OrderedDict()    # number -> (sent, another port of the typed IP), see ours()
        self._port_clocks = {}        # (address, key) -> its clock offset
        self._verdict = None
        self.refused = None           # Verdict: a second robot noticed after the choice; the chosen one is still followed
        self._decided_at = None
        self._decide_at = now         # not worked out again before

    # -- UDP: who may come in ---------------------------------------------------------------------------
    @property
    def chosen(self):
        """The Verdict 'one' (its source may change while driving), also after a second robot was noticed; else None."""
        return self._verdict if self._verdict is not None and self._verdict.kind == 'one' else None

    @property
    def deciding(self):
        return self._verdict is None or self._verdict.kind != 'one'

    @property
    def vehicle_at(self):
        """When a vehicle (its HEARTBEAT is known) spoke last behind the address, chosen or not; None: never."""
        return max((s.keys[k][1] for s in self.sources.values() for k in s.heartbeats if k in s.keys), default=None)

    def checking(self, now):
        """The robot is heard, but it is not sure yet that it is the only one: over a lossy link that takes long. Whoever
        waits for a robot goes on waiting; the decision has an end of its own (MAX_CHECK_S). An autopilot that speaks
        without a HEARTBEAT counts for that long as well: they may all have been lost."""
        if self._verdict is not None:
            return False
        at = self.vehicle_at
        if at is None:
            at = max((last for s in self.sources.values() for first, last, _n in s.keys.values()
                      if now - first <= MAX_CHECK_S), default=None)
        return at is not None and now - at <= HEARD_S

    def admits(self, addr, data, now):
        """True: this datagram is from behind the typed address, parse it and feed() it. False: a stranger."""
        if addr[0] == self.address[0]:
            return not self._neighbour(addr, now)
        if addr in self.proven:
            return True
        self.dropped += 1
        sysid = vehicle_in(data)
        if sysid is not None:
            self._strangers[(addr[0], sysid)] = now
            if len(self._strangers) > 4096:                       # never grows without end
                self._strangers = {k: t for k, t in self._strangers.items() if now - t < 5.0}
        if self.numbers and self.write and (self._verdict is None or self._moved(now)):
            return self._candidate(addr, data, now)
        return False

    def _neighbour(self, addr, now):
        """Another port of the typed IP that is another robot: heard while the chosen one was still speaking. (A robot
        that restarts or whose router renumbers it comes from a new port only once the old one is silent.)"""
        if addr in self.neighbours:
            return True
        verdict = self._verdict
        if verdict is None or verdict.kind != 'one' or verdict.source is None or addr == verdict.source \
                or verdict.source[0] != addr[0] and addr == self.address:
            return False
        main = self.sources.get(verdict.source)
        other = self.sources.get(addr)
        if other is not None and now - other.last > PORT_GONE_S:
            del self.sources[addr]                # it was away: judged anew, it may be a port our robot had before
            return False
        if main is not None and other is not None and other.keys and main.last > other.first + 1.0:
            self.neighbours.add(addr)
            return True
        return False

    def _heard_before(self):
        """The robot was just chosen: every other port of the typed IP a vehicle was heard from is another robot."""
        for addr, source in self.sources.items():
            if addr[0] == self.address[0] and addr not in (self.address, self._verdict.source) and source.keys:
                self.neighbours.add(addr)

    # another port of the typed IP, first heard while the chosen robot is silent
    def ask_port(self, addr, now):
        """A number for this port; the caller sends it there and nothing else but the question for the board uid."""
        number = self._random.getrandbits(62) | 1
        self._port_numbers[number] = (now, addr)
        while now - next(iter(self._port_numbers.values()))[0] > NUMBER_LIFE_S or len(self._port_numbers) > 256:
            self._port_numbers.popitem(last=False)
        return number

    def ours(self, addr, key):
        """Is it the chosen robot, by the clocks alone? None: it has not answered yet. A robot without TIMESYNC on both
        sides cannot be told from another one: True."""
        mine, other = self._our_clock(key), self._port_clocks.get((addr, key))
        if other is None:
            return None if mine is not None else True
        if mine is None:
            return False                          # ours never answered a number
        if self._one_clock(mine, other, key):
            return True                           # the router gave it another port
        main = self.sources.get(self._verdict.source) if self._verdict is not None else None
        return main is not None and -other[0] >= main.last - BOOT_SLACK_S      # it was switched on after that packet

    def _our_clock(self, key):
        old, new = self.clock(key), self._clock_now.get(key)
        if old is None or new is None:
            return old or new
        return old if new[2] <= old[2] or self._one_clock(old, new, key) else new

    def _one_clock(self, one, two, key):
        slack = UNEVEN_S if key in self.uneven else CLOCK_SLACK_S
        return max(one[0], two[0]) <= min(one[1], two[1]) + slack + CLOCK_DRIFT * abs(one[2] - two[2])

    def clock_answer(self, key, clock, sent, now):
        """The chosen robot answered an RTT request of the link."""
        self._clock_now[key] = (clock - now, clock - sent, now)

    def _port_answer(self, msg, addr, now):
        sent, asked = self._port_numbers.get(msg.ts1, (None, None))
        if sent is None or msg.tc1 == 0 or asked != addr or now - sent > NUMBER_LIFE_S:
            return
        key, clock = (msg.get_srcSystem(), msg.get_srcComponent()), msg.tc1 / 1e9
        low, high, old = clock - now, clock - sent, self._port_clocks.get((addr, key))
        if old is not None and max(low, old[0]) <= min(high, old[1]):
            low, high = max(low, old[0]), min(high, old[1])
        if len(self._port_clocks) < 256 or old is not None:
            self._port_clocks[(addr, key)] = (low, high, now)

    def _candidate(self, addr, data, now):
        """A stranger during the search: only a number of ours sent to the typed address makes it the robot."""
        proof = False
        try:
            messages = self._candidates.feed(addr, data, now)
        except mavlink.MAVError as exc:
            log.debug('not MAVLink from a stranger: %s', exc)
            return False
        for msg in messages:
            kind = msg.get_type()
            if kind == 'HEARTBEAT' and is_vehicle_heartbeat(msg):
                self._found.setdefault(addr, collections.deque(maxlen=4)).append((now, msg))
                if len(self._found) > 256:
                    del self._found[next(iter(self._found))]
            elif kind == 'TIMESYNC' and self._known(msg, now):
                proof = True
                self._answer(msg, addr, now)
        if proof:
            self.proven.add(addr)
            source = self.sources.setdefault(addr, _Source(now))
            for when, msg in self._found.pop(addr, ()):
                self._vehicle(source, msg, when)
        return False                      # what this datagram held was read here

    def moved_to(self, addr):
        """The link follows the robot to another port of the typed address (the board was checked there)."""
        if self._verdict is not None and self._verdict.kind == 'one':
            self._verdict = dataclasses.replace(self._verdict, source=addr, destination=addr, proven=False)

    def _moved(self, now):
        """The proven second address of the chosen robot is silent: it may have changed."""
        verdict = self._verdict
        if verdict is None or verdict.kind != 'one' or not verdict.proven:
            return False
        source = self.sources.get(verdict.source)
        return source is None or now - source.last > MOVED_S

    def _follow(self, now):
        """The robot answers from a new address, proven, and its HEARTBEAT came from there: the old one is a stranger."""
        verdict = self._verdict
        for addr in self.proven - {verdict.source}:
            source = self.sources.get(addr)
            if source is not None and verdict.key in source.heartbeats:
                when, msg = source.heartbeats[verdict.key]
                self._verdict = dataclasses.replace(verdict, source=addr, heartbeat=msg, heartbeat_at=when)
                self.proven = {addr}
                self.sources.pop(verdict.source, None)
                return

    def strangers(self, now, within_s=5.0):
        """How many other robots (address and system id) were heard in the last seconds."""
        return sum(1 for t in self._strangers.values() if now - t <= within_s)

    # -- what came from behind the address ----------------------------------------------------------------
    def feed(self, msg, addr, now):
        """One parsed message of an admitted sender (addr None on TCP)."""
        if msg.get_type() == 'BAD_DATA' or msg.get_type().startswith('UNKNOWN'):
            return
        key = (msg.get_srcSystem(), msg.get_srcComponent())
        source = self.sources.get(addr)
        if source is None:
            if len(self.sources) >= 64:                           # noise from many ports: forget the oldest
                del self.sources[min(self.sources, key=lambda a: self.sources[a].last)]
            source = self.sources[addr] = _Source(now)
        source.count(msg, key, now)
        kind = msg.get_type()
        if kind == 'HEARTBEAT':
            if is_vehicle_heartbeat(msg):
                self._vehicle(source, msg, now)
            return
        if kind == 'TIMESYNC' and self._known(msg, now):
            self._answer(msg, addr, now)
        elif kind == 'TIMESYNC':
            self._port_answer(msg, addr, now)
        if key[1] == mavlink.MAV_COMP_ID_AUTOPILOT1:
            self._seen(source, key, now)

    @staticmethod
    def _seen(source, key, now):
        seen = source.keys.setdefault(key, [now, now, 0])
        seen[1], seen[2] = now, seen[2] + 1

    def _vehicle(self, source, msg, now):
        key = (msg.get_srcSystem(), msg.get_srcComponent())
        source.heartbeats[key] = (now, msg)
        self._seen(source, key, now)

    def _known(self, msg, now):
        """An answer (tc1 not 0) to a number of ours that is not too old."""
        sent = self.numbers.get(msg.ts1)
        return msg.tc1 != 0 and sent is not None and now - sent[0] <= NUMBER_LIFE_S

    def _answer(self, msg, addr, now):
        answers = self.answers.setdefault(msg.ts1, [])
        clock = msg.tc1 / 1e9
        if any(a.clock == clock for a in answers) or len(answers) >= 8:
            return                        # the same answer once more: the network doubled it
        if self.numbers[msg.ts1][1] == self.address:
            self._typed_answered = True
        answers.append(_Answer(self.numbers[msg.ts1][0], now, clock, msg.get_seq(), addr,
                               (msg.get_srcSystem(), msg.get_srcComponent())))

    def unreachable(self, now):
        """ICMP «port unreachable» came: until another port is written to, it can only mean the typed one."""
        if self.asked_at is not None and self.closed_at is None and all(
                addr == self.address for _t, addr in self.numbers.values()):
            self.closed_at = now

    # -- what to send -------------------------------------------------------------------------------------
    def due(self, now):
        """[('heartbeat' | 'number', number or None, address)] to send now; address None on TCP."""
        out = []
        if self._verdict is not None:
            if self._verdict.kind != 'one':
                return out
            if self._moved(now):
                if now >= self._next_ask:
                    self._next_ask = now + ASK_EVERY_S
                    out.append(('heartbeat', None, self.address))
                    out.append(self._number(self.address, now))
            elif now >= self._next_number and self._watching(now):
                self._next_number = now + (ODD_EVERY_S if self._odd(now) else WATCH_EVERY_S)
                out.append(self._number(self._verdict.destination, now))
            return out
        contact = self._contact(now)
        exact = self.sources.get(self.address)
        heard_first = exact is not None and self.asked_at is None
        if self.write and not self.stream and now >= self._next_ask and not heard_first:
            self._next_ask = now + ASK_EVERY_S
            self._next_number = now + NUMBER_EVERY_S
            if self.asked_at is None:
                self.asked_at = now
            out.append(('heartbeat', None, self.address))
            out.append(self._number(self.address, now))
        elif contact is not None and now >= self._next_number:
            self._next_number = now + NUMBER_EVERY_S
            out.append(self._number(contact, now))
        return out

    def _watching(self, now):
        return self.refused is None and (now - self._decided_at < WATCH_S or self._odd(now))

    def _odd(self, now):
        """The packets of the chosen robot look like two streams (or it has just restarted)."""
        source = self.sources.get(self._verdict.source)
        return source is not None and source.odd_at is not None and now - source.odd_at < ODD_S

    def _number(self, addr, now):
        number = self._random.getrandbits(62) | 1
        self.numbers[number] = (now, addr)
        while self.numbers and now - next(iter(self.numbers.values()))[0] > NUMBER_LIFE_S:
            old, _sent = self.numbers.popitem(last=False)
            self.answers.pop(old, None)
        return 'number', number, addr

    def _contact(self, now):
        """The address numbers go to, None before anything was heard (or while the typed port may still answer).
        On TCP: () once anything was heard, sent without an address."""
        if self.stream:
            return () if self.sources else None
        if self.address in self.sources and self.write:
            return self.address
        if self._typed_answered:
            return self.address
        ports = self._ports(now)
        if len(ports) > 1 and self.expected:
            ports = [a for a in ports if any(k[0] == self.expected for k in self.sources[a].keys)]
        return ports[0] if len(ports) == 1 else None

    def _ports(self, now):
        """The other ports of the typed IP a vehicle sends from, once the typed port has had its chance."""
        ports = [a for a, s in self.sources.items() if a[0] == self.address[0] and now - s.last < 3.0
                 and (any(k[0] == self.sysid for k in s.keys) if self.sysid else s.keys)]
        if self.write:
            if self.asked_at is None:
                return []
            if self.closed_at is None and now - self.asked_at < EXACT_WAIT_S:
                return []
        return sorted(ports, key=lambda a: self.sources[a].first)

    # -- the decision -------------------------------------------------------------------------------------
    def verdict(self, now):
        if self._verdict is None:
            if now >= self._decide_at:
                self._decide_at = now + DECIDE_EVERY_S
                self._verdict = self._decide(now)
                self._decided_at = now
                if self.chosen is not None and not self.stream:
                    self._heard_before()
        elif self._verdict.kind == 'one' and now >= self._decide_at:
            self._decide_at = now + RECHECK_EVERY_S
            if self._moved(now):
                self._follow(now)
            elif self._watching(now):
                new = self._decide(now)
                if new is not None and new.kind != 'one':
                    self.refused = new
        return self.refused or self._verdict

    def _decide(self, now):
        if self.stream:
            main = [s for s in self.sources.values()]
            contact = None
        else:
            contact = self._contact(now)
            if contact is None:
                return self._two_ports(now)
            main = [self.sources[a] for a in self._behind(contact) if a in self.sources]
        if not main:
            return None
        heartbeats = {}
        for source in main:
            for key, (when, msg) in source.heartbeats.items():
                if key not in heartbeats or heartbeats[key][0] < when:
                    heartbeats[key] = (when, msg)
        alive = self._alive(main, now)
        names = {k: heartbeats.get(k, (None, None))[1] for k in alive}
        vehicles = tuple(sorted(names.items(), key=lambda kv: kv[0]))
        hint = None
        for key in alive:
            two, seen = self._two_clocks(key, now)
            if two:
                return Verdict('several_same', vehicles=vehicles)
            hint = max(hint or 0.0, seen) if seen is not None else hint
        if any(s.two_streams(now) and now - s.odd_since >= STREAMS_S for s in main):
            return Verdict('several_same', vehicles=vehicles)
        wanted = self._wanted(alive)
        if wanted is None and len(alive) > 1:
            return self._several(vehicles, min(s.first for s in main), now)
        if self.deciding and (now < self._not_before or not self._enough(main, now, hint, alive)):
            return None
        if wanted is None or wanted not in heartbeats:
            return None
        when, msg = heartbeats[wanted]
        if now - when > 5.0:
            return None
        source = next((a for a in self._behind(contact) if a in self.sources
                       and wanted in self.sources[a].heartbeats), None) if not self.stream else None
        return Verdict('one', wanted, source, contact or None, source is not None and source[0] != self.address[0],
                       msg, when, vehicles)

    def _behind(self, contact):
        """The addresses whose packets count for the robot reached through `contact`."""
        if contact != self.address:
            return [contact]
        out = [self.address] if self.address in self.sources else []
        answered = {a.addr for answers in self.answers.values() for a in answers}
        return out or [a for a in self.sources if a in answered or a in self.proven]

    def _two_ports(self, now):
        """No answer from the typed port, but two others of that IP speak at the same time: two robots."""
        ports = self._ports(now)
        if len(ports) < 2:
            return None
        for i, a in enumerate(ports):
            for b in ports[i + 1:]:
                first, second = self.sources[a], self.sources[b]
                if first.last < now - 1.5 or second.last < now - 1.5:
                    continue
                if sum(1 for t in first.times if t > second.first) < 3:
                    continue                                       # one robot that changed its port: late packets
                vehicles = {}
                for source in (first, second):
                    vehicles.update({k: source.heartbeats.get(k, (None, None))[1] for k in source.keys})
                listed = tuple(sorted(vehicles.items(), key=lambda kv: kv[0]))
                if set(first.keys) != set(second.keys):
                    return self._several(listed, min(first.first, second.first), now)
                return Verdict('several_same', vehicles=listed)
        return None

    @staticmethod
    def _several(vehicles, since, now):
        """The user picks one of them, so each needs its HEARTBEAT; not decided while one is still to come."""
        if now - since < NAMES_S and any(msg is None for _key, msg in vehicles):
            return None
        return Verdict('several', vehicles=vehicles)

    @staticmethod
    def _alive(main, now):
        """The autopilots heard at the same time: one that was replaced by another (a changed system id) is not."""
        keys = {}
        for source in main:
            for key, (first, last, count) in source.keys.items():
                old = keys.get(key)
                keys[key] = (min(first, old[0]), max(last, old[1]), count + old[2]) if old else (first, last, count)
        newest = max((last for _f, last, _c in keys.values()), default=0.0)
        return sorted(k for k, (_f, last, _c) in keys.items() if last >= newest - 3.0)

    def _wanted(self, alive):
        if self.sysid:
            return next((k for k in alive if k[0] == self.sysid), None) or (None if len(alive) > 1 else ())
        if len(alive) == 1:
            return alive[0]
        return next((k for k in alive if k[0] == self.expected), None) if self.expected else None

    def _two_clocks(self, key, now):
        """(do two autopilots answer under this one name, when a first hint of a second one came or None). See the
        module text."""
        twice, hint = 0, None
        answers, first, apart = [], None, 0.0
        for number, found in self.answers.items():
            own = sorted((a for a in found if a.key == key), key=lambda a: a.clock)
            answers += [(number, a) for a in own]
            if any(not self._doubled(x, y) for x, y in zip(own, own[1:])):
                twice += 1
                hint = max(hint or 0.0, own[-1].came)
            elif len(own) > 1 and own[-1].clock - own[0].clock > CLOCK_SLACK_S:
                first, apart = min(first or now, own[-1].came), max(apart, own[-1].clock - own[0].clock)
        if twice >= TWICE:
            return True, hint
        if first is not None:                       # doubled requests, or two robots switched on together: their answers
            self._not_before = first + 2 * apart + 0.2   # must have had the time to meet
        points = sorted((a for _n, a in answers), key=lambda a: a.clock)
        back = [y.came for x, y in zip(points, points[1:])
                if 0 < y.clock - x.clock <= BACK_S and not 1 <= (y.seq - x.seq) % 256 < 128]
        if len(back) >= TWICE:
            return True, max(back)
        if back:
            hint = max(hint or 0.0, *back)
        groups = self._clocks(answers)
        for i, one in enumerate(groups):
            for two in groups[i + 1:]:
                if self._gap(one, two) <= UNEVEN_S:
                    continue
                hint = max(hint or 0.0, two[4] if len(two[2]) < len(one[2]) else two[3])
                together = one[4] > two[3]          # the first clock still answers after the second one appeared
                if together and len(one[2]) >= 2 and len(two[2]) >= 2 and len(one[2] | two[2]) >= TWICE:
                    return True, hint
        return False, hint

    @staticmethod
    def _clocks(answers):
        """[low, high, numbers, first came, last came] of every clock in the answers: one autopilot has one."""
        groups = []
        for number, a in sorted(answers, key=lambda na: na[1].came):
            low, high = a.clock - a.came, a.clock - a.sent
            for group in groups:
                if max(low, group[0]) <= min(high, group[1]) + 0.001:
                    group[0], group[1] = max(low, group[0]), min(high, group[1])
                    group[2].add(number)
                    group[4] = a.came
                    break
            else:
                groups.append([low, high, {number}, a.came, a.came])
        return groups

    @staticmethod
    def _gap(one, two):
        return max(one[0], two[0]) - min(one[1], two[1])

    def clock(self, key):
        """(low, high, when): the offset between the clock of this autopilot and ours, None before two numbers gave it.
        Two paths to one autopilot have one offset, whatever the paths do to the packets."""
        groups = self._clocks([(n, a) for n, found in self.answers.items() for a in found if a.key == key])
        if any(self._gap(one, two) <= UNEVEN_S for i, one in enumerate(groups) for two in groups[i + 1:]):
            self.uneven.add(key)
        known = [g for g in groups if len(g[2]) >= 2]
        if known:
            last = max(known, key=lambda g: g[4])
            self._clock_seen[key] = (last[0], last[1], last[4])
        return self._clock_seen.get(key)

    def look_again(self, now):
        """Something new showed up (another connection): ask the chosen robot for its clock again for a while."""
        self._decided_at = max(self._decided_at or now, now)

    def rtt(self):
        """The shortest round trip of our numbers, s, or None."""
        return min((a.came - a.sent for found in self.answers.values() for a in found), default=None)

    @staticmethod
    def _doubled(first, second):
        """Two answers of one autopilot to a request the network doubled: its next packets, its own clock, which goes on
        by no more than the time that has passed since the request."""
        later = second.clock - first.clock
        return (first.addr == second.addr and 0 <= later <= min(DOUBLED_S, second.came - second.sent + CLOCK_SLACK_S)
                and 1 <= (second.seq - first.seq) % 256 <= 2 + later * STREAM_HZ)

    def _enough(self, main, now, hint, alive):
        """Has a second robot had a fair chance to show itself, with the loss this link has? hint: when something
        looked like a second one: it gets a whole new chance from then on."""
        contact = min(s.first for s in main)
        since = max(contact - 2.0, hint or 0.0)
        if any(s.two_streams(now) for s in main):
            return False
        odd = any(s.odd for s in main)
        sent = [(n, t) for n, (t, _a) in self.numbers.items() if t >= since]
        delays = [min(a.came for a in self.answers[n]) - t for n, t in sent if self.answers.get(n)]
        if delays:
            old = [n for n, t in sent if now - t >= max(delays) + SLACK_S]
            answered = sum(1 for n in old if self.answers.get(n))
            if answered < TWICE:
                return False
            if now - max(contact, hint or 0.0) > MAX_CHECK_S:
                return True
            both = sum(1 for n in old                             # two robots, or the network doubled the request
                       if any(sum(1 for a in self.answers.get(n, ()) if a.key == k) > 1 for k in alive))
            # + 2: a few lucky answers prove no lossless link
            unseen = self._unseen(answered / (len(old) + 2.0), answered, both)
            return unseen * math.prod(s.unseen(k) for s in main for k in alive) <= MISS
        if hint is not None or now - contact < QUIET_S or odd and now - contact < MAX_QUIET_S:
            return False
        first = min((t for _n, t in sent), default=None)
        if first is None:
            return False
        if now - contact > MAX_QUIET_S:
            return True
        lost, received = sum(s.lost for s in main), sum(s.received for s in main)
        if self.stream:
            wait = 0.5
        elif contact > first:                                     # we wrote first: the first packet took an RTT
            wait = min(2.0, contact - first + 0.3)
        else:                                                     # it sends by itself: its RTT is not known
            wait = 0.9 if not lost and received >= 5 else 2.0
        old = [n for n, t in sent if now - t >= wait]
        loss = (lost + 1.0) / (lost + received + 2.0) if lost or received < 5 else 0.0
        return len(old) >= TWICE and (1.0 - (1.0 - loss) ** 2) ** len(old) <= MISS

    @staticmethod
    def _unseen(share, answered, both):
        """If two autopilots were there and `share` of the numbers got any answer: the chance that at most `both` of the
        `answered` ones were answered by the two of them. With u = the chance one way, share = u * (1 - (1 - u) ** 2) and a
        number is answered by both with u ** 3. Their clocks may have been started together: nothing else tells."""
        low, high = 0.0, 1.0
        for _i in range(12):
            u = (low + high) / 2
            low, high = (u, high) if u * u * (2 - u) < share else (low, u)
        two = min(1.0, high ** 3 / share)
        return sum(math.comb(answered, k) * two ** k * (1.0 - two) ** (answered - k) for k in range(both + 1))


CLOCK_SLACK_S = 0.02
CLOCK_DRIFT = 1e-4           # two clocks drift apart by up to this share (100 ppm) since the offset was measured


def same_autopilot(one, two, key):
    """Do two paths (their RobotChecks) lead to one autopilot of this name? None: at least one of them does not answer
    numbers, nobody can tell."""
    a, b = one.clock(key), two.clock(key)
    if a is None or b is None:
        return None
    slack = UNEVEN_S if key in one.uneven or key in two.uneven else CLOCK_SLACK_S
    return max(a[0], b[0]) <= min(a[1], b[1]) + slack + CLOCK_DRIFT * abs(a[2] - b[2])
