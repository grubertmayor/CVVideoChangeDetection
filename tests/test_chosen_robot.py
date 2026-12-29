"""S17 A: robot.chosen_robot.RobotCheck, the one rule «which sender is the robot behind the typed address», with a
simulated clock and network: no sockets, no waiting. The link and the search both use it."""
import random
import unittest

from robot.mavlink_v2 import mavlink
from robot.chosen_robot import RobotCheck, same_autopilot

TYPED = ('100.64.0.12', 14550)


class Autopilot:
    """What a real one does with a number: its own clock in tc1, its own sequence counter."""

    def __init__(self, boot, sysid=1, compid=1, timesync=True, mav_type=mavlink.MAV_TYPE_GROUND_ROVER,
                 autopilot=mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, seq=0):
        self.boot, self.timesync = boot, timesync
        self.mav_type, self.autopilot = mav_type, autopilot
        self.tx = mavlink.MAVLink(None, srcSystem=sysid, srcComponent=compid)
        self.tx.seq = seq

    def pack(self, msg):
        data = msg.pack(self.tx)
        self.tx.seq = (self.tx.seq + 1) % 256
        return data

    def heartbeat(self):
        return self.pack(mavlink.MAVLink_heartbeat_message(self.mav_type, self.autopilot, 0, 0, 4, 3))

    def attitude(self):
        return self.pack(mavlink.MAVLink_attitude_message(int(-self.boot * 1000) & 0xFFFFFFFF, 0, 0, 0, 0, 0, 0))

    def answer(self, now, ts1):
        return self.pack(mavlink.MAVLink_timesync_message(int((now - self.boot) * 1e9), ts1))


class Simulated(Autopilot):
    """ArduPilot SITL on a busy PC, measured: its clock stops for up to 0.2 s and catches up; it never goes back."""

    def __init__(self, boot, seed, **more):
        super().__init__(boot, **more)
        rng = random.Random(seed)
        self.time = 0.0
        self.behind = [rng.choice((0.0, 0.0, 0.005, 0.015, 0.04, 0.12, 0.2)) for _i in range(997)]

    def answer(self, now, ts1):
        self.time = max(self.time + 1e-6, now - self.behind[int(now / 0.3) % 997])
        return super().answer(self.time, ts1)


class World:
    """The network between RobotCheck and some places. A place: address -> autopilots; pushes: it sends by itself;
    answers_from: another source address."""

    def __init__(self, check, rtt=0.02, loss=0.0, double=0.0, jitter=0.0, seed=1):
        self.check, self.rtt, self.loss, self.double, self.jitter = check, rtt, loss, double, jitter
        self.rng = random.Random(seed)
        self.places, self.flying, self.sent, self.now, self.n = {}, [], [], 0.0, 0

    def place(self, addr, *autopilots, pushes=False, answers_from=None, telemetry_s=0.1):
        self.places[addr] = dict(pilots=autopilots, on=pushes, source=answers_from or addr, next_hb=0.13, next_tm=0.0,
                                 every=telemetry_s)
        return self.places[addr]

    def fly(self, what, when):
        for _i in range(2 if self.rng.random() < self.double else 1):
            if self.rng.random() >= self.loss:
                self.n += 1
                self.flying.append((when + self.rtt / 2 + self.rng.random() * self.jitter, self.n, what))

    def run(self, until, stop=True):
        """Simulated time to `until`, or to the verdict; returns the verdict."""
        while self.now < until:
            self.now = round(self.now + 0.01, 4)
            for kind, value, addr in self.check.due(self.now):
                self.sent.append((self.now, kind, addr))
                self.fly(('up', kind, value, addr), self.now)
            due = sorted(x for x in self.flying if x[0] <= self.now)
            self.flying = [x for x in self.flying if x[0] > self.now]
            for _t, _n, what in due:
                if what[0] == 'down':
                    _d, data, source = what
                    if self.check.admits(source, data, self.now):
                        for msg in mavlink.MAVLink(None).parse_buffer(data):
                            self.check.feed(msg, source, self.now)
                    continue
                _u, kind, value, addr = what
                place = self.places.get(addr)
                if place is None:
                    continue
                if not place['on']:
                    place['on'], place['next_tm'] = True, self.now
                    place['next_hb'] = min(place['next_hb'], self.now) if place['next_hb'] < self.now else place['next_hb']
                if kind == 'number':
                    for pilot in place['pilots']:
                        if pilot.timesync:
                            self.fly(('down', pilot.answer(self.now, value), place['source']), self.now)
            for place in self.places.values():
                if place['on'] and self.now >= place['next_hb']:
                    place['next_hb'] += 1.0
                    for pilot in place['pilots']:
                        self.fly(('down', pilot.heartbeat(), place['source']), self.now)
                if place['on'] and self.now >= place['next_tm']:
                    place['next_tm'] = self.now + place['every']
                    for pilot in place['pilots']:
                        self.fly(('down', pilot.attitude(), place['source']), self.now)
            verdict = self.check.verdict(self.now)
            if verdict is not None and stop:
                return verdict
        return self.check.verdict(self.now)

    def written_to(self):
        return {addr for _t, _k, addr in self.sent}


class RuleTest(unittest.TestCase):
    def world(self, seed=1, rtt=0.02, loss=0.0, double=0.0, jitter=0.0, **check):
        return World(RobotCheck(TYPED, 0.0, seed=seed, **check), rtt, loss, double, jitter, seed)

    def strangers(self, world, n):
        for i in range(n):
            world.place(('100.64.0.{}'.format(50 + i), 14550), Autopilot(-77 * i), pushes=True)

    def test_a_waiting_robot_is_found_and_nobody_else_is_written_to(self):
        world = self.world()
        self.strangers(world, 5)
        world.place(TYPED, Autopilot(-100))
        found = world.run(6)
        self.assertEqual((found.kind, found.source, found.destination, found.proven), ('one', TYPED, TYPED, False))
        self.assertEqual(found.key, (1, 1))
        self.assertLessEqual(world.now, 1.5)
        self.assertEqual(world.written_to(), {TYPED})
        self.assertGreaterEqual(min(t for t, _k, _a in world.sent), 0.5)           # it listens first
        self.assertEqual(world.check.strangers(world.now), 5)

    def test_the_typed_address_heard_by_itself_gets_no_search_heartbeat(self):
        world = self.world()
        world.place(TYPED, Autopilot(-100), pushes=True)
        self.assertEqual(world.run(6).kind, 'one')
        self.assertLessEqual(world.now, 0.6)
        self.assertEqual({k for _t, k, _a in world.sent}, {'number'})

    def test_another_address_is_the_robot_only_with_our_number(self):
        world = self.world()
        other = ('10.8.0.2', 14550)
        self.strangers(world, 5)
        world.place(TYPED, Autopilot(-100), answers_from=other)
        found = world.run(6)
        self.assertEqual((found.kind, found.source, found.destination, found.proven), ('one', other, TYPED, True))
        self.assertEqual(world.written_to(), {TYPED})
        self.assertLessEqual(world.now, 1.6)
        self.assertTrue(world.check.admits(other, b'', world.now))
        self.assertFalse(world.check.admits(('100.64.0.50', 14550), b'', world.now))

    def test_a_silent_address_finds_nobody_whoever_else_is_heard(self):
        world = self.world()
        self.strangers(world, 20)
        self.assertIsNone(world.run(20))
        self.assertEqual(world.written_to(), {TYPED})

    def test_a_stranger_that_answers_an_old_or_foreign_number_is_not_believed(self):
        world = self.world()
        liar = Autopilot(-5)
        source = ('100.64.0.66', 14550)
        world.run(1.0)
        old = next(iter(world.check.numbers))
        for ts1 in (12345, old):
            when = world.now if ts1 != old else 20.0
            self.assertFalse(world.check.admits(source, liar.answer(when, ts1), when))
            self.assertFalse(world.check.admits(source, liar.heartbeat(), when))
        self.assertIsNone(world.check.verdict(20.0))

    def test_twins_behind_one_address_are_refused(self):
        for seed in range(1, 25):
            with self.subTest(seed=seed):
                world = self.world(seed)
                world.place(TYPED, Autopilot(-100 - seed, seq=seed * 9), Autopilot(-100.3 * seed, seq=77))
                self.assertEqual(world.run(6).kind, 'several_same')
                self.assertLessEqual(world.now, 2.0)

    def test_twins_that_were_powered_together_are_refused_too(self):
        for seed in range(1, 25):
            with self.subTest(seed=seed):
                world = self.world(seed)
                world.place(TYPED, Autopilot(-100, seq=seed * 9), Autopilot(-100.002, seq=130 + seed * 3))
                self.assertEqual(world.run(6).kind, 'several_same')

    def test_twins_are_refused_on_a_bad_link_never_taken_for_one(self):
        for loss in (0.2, 0.4, 0.6):
            for seed in range(1, 11):
                with self.subTest(loss=loss, seed=seed):
                    world = self.world(seed, rtt=0.6, loss=loss, jitter=0.2)
                    world.place(TYPED, Autopilot(-100 - 7 * seed, seq=seed), Autopilot(-9000.5, seq=99))
                    self.assertEqual(world.run(20).kind, 'several_same')

    def test_lost_and_doubled_packets_never_make_two_robots_of_one(self):
        for loss, double, jitter in ((0.0, 1.0, 0.0), (0.0, 1.0, 0.3), (0.3, 0.5, 0.3), (0.6, 0.3, 0.5)):
            for seed in range(1, 9):
                with self.subTest(loss=loss, double=double, jitter=jitter, seed=seed):
                    world = self.world(seed, rtt=0.4, loss=loss, double=double, jitter=jitter)
                    world.place(TYPED, Autopilot(-100, seq=seed * 5))
                    self.assertEqual(world.run(20).kind, 'one')

    def test_one_robot_with_an_uneven_clock_is_one_robot(self):
        for seed in range(1, 41):
            with self.subTest(seed=seed):
                world = self.world(seed, rtt=0.01, double=0.1 if seed % 2 else 0.0)
                world.place(TYPED, Simulated(-100, seed, seq=seed * 6), pushes=seed % 3 == 0)
                self.assertEqual(world.run(6).kind, 'one')
                self.assertLessEqual(world.now, 1.5)
                self.assertEqual(world.run(world.now + 14, stop=False).kind, 'one')

    def test_two_ways_to_a_robot_with_an_uneven_clock_are_one_robot(self):
        for seed in range(1, 21):
            with self.subTest(seed=seed):
                ways = [self.world(seed + i, rtt=0.01) for i in (0, 50)]
                for world, until in zip(ways, (3.0, 3.8)):
                    world.place(TYPED, Simulated(-100, seed))
                    world.run(until, stop=False)
                self.assertTrue(same_autopilot(ways[0].check, ways[1].check, (1, 1)))

    def test_two_ways_to_two_robots_powered_together_are_two_robots(self):
        ways = [self.world(i, rtt=0.01) for i in (1, 2)]
        for world, boot in zip(ways, (-100, -100.2)):
            world.place(TYPED, Autopilot(boot))
            world.run(3, stop=False)
        self.assertIs(same_autopilot(ways[0].check, ways[1].check, (1, 1)), False)

    def test_twins_with_near_clocks_are_refused(self):
        for loss in (0.0, 0.2, 0.4):
            for seed in range(1, 25):
                with self.subTest(loss=loss, seed=seed):
                    world = self.world(seed, rtt=0.05, loss=loss, jitter=0.02)
                    world.place(TYPED, Autopilot(-100, seq=seed * 9), Autopilot(-100.02 * (1 + seed * 2e-4), seq=130 + seed * 3),
                                pushes=seed % 2 == 0)
                    self.assertEqual(world.run(15).kind, 'several_same')

    def test_one_doubled_answer_is_not_enough(self):
        """A single stray second answer (a robot that has just restarted) is no second robot."""
        world = self.world()
        world.place(TYPED, Autopilot(-100))
        ghost = Autopilot(-5000, seq=200)
        while not world.check.answers:
            world.run(world.now + 0.005)
        number = next(iter(world.check.answers))
        data = ghost.answer(world.now, number)
        self.assertTrue(world.check.admits(TYPED, data, world.now))
        for msg in mavlink.MAVLink(None).parse_buffer(data):
            world.check.feed(msg, TYPED, world.now)
        self.assertEqual(world.run(6).kind, 'one')

    def test_a_robot_that_is_heard_is_known_to_be_there_before_the_decision(self):
        """Whoever waits (the window, the search, the list) must not call it missing meanwhile."""
        world = self.world(loss=0.6, rtt=0.6, jitter=0.1)
        world.place(TYPED, Autopilot(-100))
        heard = []
        while world.run(world.now + 0.1) is None:
            heard.append(world.check.checking(world.now))
        self.assertGreater(world.now, 6.0)                                         # it is a slow one
        self.assertTrue(all(heard[heard.index(True):]), heard)
        self.assertLess(heard.index(True), 40)
        self.assertFalse(world.check.checking(world.now))                          # decided

    def test_an_autopilot_whose_heartbeats_were_all_lost_so_far_is_there_too(self):
        world = self.world()
        world.place(TYPED, Autopilot(-100))['next_hb'] = 1e9
        self.assertIsNone(world.run(8))
        self.assertTrue(world.check.checking(world.now))
        self.assertIsNone(world.run(30))
        self.assertFalse(world.check.checking(world.now))                          # no HEARTBEAT at all: that is the reason

    def test_nobody_else_counts_as_the_heard_robot(self):
        world = self.world()
        self.strangers(world, 3)
        station = Autopilot(-5, sysid=255, compid=190, mav_type=mavlink.MAV_TYPE_GCS, autopilot=mavlink.MAV_AUTOPILOT_INVALID)
        world.place(TYPED, station, pushes=True)
        self.assertIsNone(world.run(8))
        self.assertFalse(world.check.checking(world.now))

    def test_a_robot_that_fell_silent_before_the_decision_is_gone(self):
        world = self.world(loss=0.6, rtt=0.6, jitter=0.1)
        place = world.place(TYPED, Autopilot(-100), pushes=True)
        self.assertIsNone(world.run(2.5))
        self.assertTrue(world.check.checking(world.now))
        del world.places[TYPED]
        self.assertIsNone(world.run(9))
        self.assertFalse(world.check.checking(world.now), place)

    def test_a_bad_link_still_finds_the_robot(self):
        found = {0.2: 0, 0.4: 0, 0.6: 0}
        for loss in found:
            for seed in range(1, 21):
                world = self.world(seed, rtt=1.5, loss=loss)
                world.place(TYPED, Autopilot(-100))
                verdict = world.run(20)
                self.assertEqual(verdict.kind if verdict else None, 'one', (loss, seed))
                found[loss] += world.now <= 6
        self.assertGreaterEqual(found[0.2], 19)
        self.assertGreaterEqual(found[0.4], 16)

    def test_two_sysids_behind_one_address_are_shown_and_the_chosen_one_is_taken(self):
        for extra, kind, key in (({}, 'several', None), ({'expected': 2}, 'one', (2, 1)), ({'sysid': 2}, 'one', (2, 1)),
                                 ({'expected': 7}, 'several', None)):
            with self.subTest(**extra):
                world = self.world(**extra)
                world.place(TYPED, Autopilot(-100), Autopilot(-300, sysid=2))
                verdict = world.run(6)
                self.assertEqual((verdict.kind, verdict.key), (kind, key))
                self.assertEqual({k for k, _hb in verdict.vehicles}, {(1, 1), (2, 1)})

    def test_several_robots_are_refused_only_once_both_can_be_named(self):
        """The second one is known by its telemetry before its first HEARTBEAT says what it is."""
        for port in (14550, 14551):                       # both from the typed port, or one from the next port
            with self.subTest(port=port):
                world = self.world()
                first, second = Autopilot(-50, 1), Autopilot(-900, 2)
                verdict = None
                for i in range(300):
                    now = 0.01 * i
                    for pilot, source, beats_at in ((first, TYPED if port == 14550 else (TYPED[0], 14552), 0.0),
                                                    (second, (TYPED[0], port), 0.9)):
                        data = pilot.heartbeat() if abs(now - 0.6 - beats_at) < 0.005 else pilot.attitude()
                        if world.check.admits(source, data, now):
                            for msg in mavlink.MAVLink(None).parse_buffer(data):
                                world.check.feed(msg, source, now)
                    world.check.due(now)
                    verdict = world.check.verdict(now)
                    if verdict is not None:
                        break
                self.assertEqual(verdict.kind, 'several')
                self.assertTrue(all(msg is not None for _key, msg in verdict.vehicles), (now, verdict.vehicles))
                self.assertLess(now, 2.5)

    def test_an_old_sysid_filters_nothing_a_picked_one_does(self):
        world = self.world(expected=7)
        world.place(TYPED, Autopilot(-100))
        self.assertEqual(world.run(6).key, (1, 1))
        world = self.world(sysid=7)
        world.place(TYPED, Autopilot(-100))
        self.assertIsNone(world.run(8))

    def test_a_companion_that_answers_too_is_no_second_robot(self):
        world = self.world()
        world.place(TYPED, Autopilot(-100), Autopilot(-9, compid=191, mav_type=mavlink.MAV_TYPE_ONBOARD_CONTROLLER,
                                                      autopilot=mavlink.MAV_AUTOPILOT_INVALID))
        found = world.run(6)
        self.assertEqual((found.kind, found.key), ('one', (1, 1)))
        self.assertLessEqual(world.now, 1.5)

    def test_without_timesync_the_typed_address_connects_another_one_does_not(self):
        for pushes in (False, True):
            world = self.world()
            world.place(TYPED, Autopilot(-100, timesync=False), pushes=pushes)
            self.assertEqual(world.run(6).kind, 'one')
            self.assertLessEqual(world.now, 1.5)
        world = self.world()
        world.place(TYPED, Autopilot(-100, timesync=False), answers_from=('10.8.0.2', 14550))
        self.assertIsNone(world.run(8))

    def test_the_typed_port_goes_before_another_port_of_that_address(self):
        """One server, two robots on two ports: the neighbour is louder, the typed one is taken; the neighbour gets
        nothing, also on a slow link."""
        neighbour = (TYPED[0], 14551)
        for rtt in (0.02, 0.6, 0.9):
            with self.subTest(rtt=rtt):
                world = self.world(rtt=rtt)
                world.place(neighbour, Autopilot(-55), pushes=True)
                world.place(TYPED, Autopilot(-100))
                found = world.run(6)
                self.assertEqual((found.kind, found.source), ('one', TYPED))
                self.assertEqual(world.written_to(), {TYPED})
                world.run(world.now + 1.5, stop=False)
                self.assertEqual(world.written_to(), {TYPED})
                self.assertFalse(world.check.admits(neighbour, b'', world.now))

    def test_a_robot_that_sends_from_a_random_port_of_the_typed_address(self):
        source = (TYPED[0], 49152)
        world = self.world()
        world.place(source, Autopilot(-100), pushes=True)
        world.run(0.55)
        world.check.unreachable(world.now)                  # ICMP: nobody on the typed port
        found = world.run(6)
        self.assertEqual((found.kind, found.source, found.destination), ('one', source, source))
        self.assertLessEqual(world.now, 1.5)
        world = self.world()                                # no ICMP (a firewall): a second later, the same robot
        world.place(source, Autopilot(-100), pushes=True)
        self.assertEqual(world.run(6).source, source)
        self.assertLessEqual(world.now, 2.2)

    def test_two_robots_sending_from_two_ports_of_the_typed_address(self):
        for other, kind in ((1, 'several_same'), (2, 'several')):
            with self.subTest(other=other):
                world = self.world()
                sources = {(TYPED[0], 49152), (TYPED[0], 49153)}
                for i, source in enumerate(sorted(sources)):
                    world.place(source, Autopilot(-100 * (i + 1), sysid=other if i else 1), pushes=True)
                world.run(0.55)
                world.check.unreachable(world.now)
                self.assertEqual(world.run(6).kind, kind)
                self.assertFalse(world.written_to() & sources)

    def test_two_ports_with_two_sysids_and_a_picked_one(self):
        for extra in ({'expected': 2}, {'sysid': 2}):
            for write in (True, False):
                with self.subTest(write=write, **extra):
                    world = self.world(write=write, **extra)
                    for i, source in enumerate(((TYPED[0], 49152), (TYPED[0], 49153))):
                        world.place(source, Autopilot(-100 * (i + 1), sysid=i + 1), pushes=True)
                    verdict = world.run(6)
                    self.assertEqual((verdict.kind, verdict.key, verdict.source), ('one', (2, 1), (TYPED[0], 49153)))
                    self.assertNotIn((TYPED[0], 49152), world.written_to())

    def test_a_ground_station_on_another_port_of_the_address_is_no_neighbour(self):
        world = self.world()
        world.place(TYPED, Autopilot(-100))
        self.assertEqual(world.run(6).kind, 'one')
        gcs, robot = (TYPED[0], 40000), (TYPED[0], 40001)
        world.place(gcs, Autopilot(-5, sysid=255, compid=190, mav_type=mavlink.MAV_TYPE_GCS,
                                   autopilot=mavlink.MAV_AUTOPILOT_INVALID), pushes=True)
        world.place(robot, Autopilot(-50), pushes=True)
        world.run(world.now + 3, stop=False)
        self.assertTrue(world.check.admits(gcs, b'', world.now))
        self.assertFalse(world.check.admits(robot, b'', world.now))

    def test_a_neighbour_heard_before_the_choice_never_becomes_the_robot(self):
        """Soak, seed 716: the robot fell silent right after the choice, the neighbour port was heard for less than the
        second that makes two robots of two ports."""
        neighbour = (TYPED[0], 14551)
        world = self.world()
        world.place(neighbour, Autopilot(-55), pushes=True)
        ours = world.place(TYPED, Autopilot(-100), pushes=True)
        self.assertEqual(world.run(6).source, TYPED)
        self.assertLessEqual(world.now, 0.7)
        ours['on'], ours['pilots'] = False, ()
        self.assertFalse(world.check.admits(neighbour, b'', world.now))
        world.run(world.now + 5, stop=False)
        self.assertFalse(world.check.admits(neighbour, b'', world.now))
        self.assertEqual(world.written_to(), {TYPED})

    def port_after_silence(self, board, typed=None, rtt=0.02):
        """Another port of the typed IP speaks 2 s after our robot fell silent: is it ours, asked and not yet asked?"""
        world = self.world(rtt=rtt)
        ours = world.place(TYPED, typed or Autopilot(-100))
        self.assertEqual(world.run(9).kind, 'one')
        world.run(world.now + 1, stop=False)
        ours['on'], ours['pilots'] = False, ()
        world.run(world.now + 2, stop=False)
        port, check, key = (TYPED[0], 40001), world.check, (1, 1)
        before = check.ours(port, key)
        for _i in range(3):
            asked = world.now
            number = check.ask_port(port, asked)
            world.run(world.now + rtt, stop=False)
            self.assertTrue(check.admits(port, b'', world.now))
            if board.timesync:
                answer = mavlink.MAVLink(None).parse_buffer(board.answer(asked + rtt / 2, number))[0]
                check.feed(answer, port, world.now)
        return before, check.ours(port, key)

    def test_a_port_heard_after_the_silence_is_told_by_its_clock(self):
        for rtt in (0.02, 0.6):
            for name, board, answer in (('the same clock, a new port', Autopilot(-100), True),
                                        ('switched on after our robot fell silent', Autopilot(5.0 + 2 * rtt), True),
                                        ('it has been running all the time', Autopilot(-55), False),
                                        ('no TIMESYNC, ours has it', Autopilot(-55, timesync=False), None)):
                with self.subTest(name, rtt=rtt):
                    self.assertEqual(self.port_after_silence(board, rtt=rtt), (None, answer))

    def test_a_port_after_the_silence_of_a_robot_without_timesync(self):
        for board, answer in ((Autopilot(-55), False), (Autopilot(-55, timesync=False), True)):
            with self.subTest(timesync=board.timesync):
                self.assertEqual(self.port_after_silence(board, Autopilot(-100, timesync=False)), (True, answer))

    def test_only_the_port_that_was_asked_can_answer_for_itself(self):
        world = self.world()
        world.place(TYPED, Autopilot(-100))
        self.assertEqual(world.run(6).kind, 'one')
        port, other = (TYPED[0], 40001), (TYPED[0], 40002)
        number = world.check.ask_port(port, world.now)
        answer = mavlink.MAVLink(None).parse_buffer(Autopilot(-100).answer(world.now, number))[0]
        world.check.feed(answer, other, world.now)
        self.assertIsNone(world.check.ours(other, (1, 1)))
        self.assertIsNone(world.check.ours(port, (1, 1)))

    def test_the_robot_may_come_back_to_a_port_it_had_before(self):
        world = self.world()
        board = Autopilot(-100)
        ours = world.place(TYPED, board, pushes=True)
        self.assertEqual(world.run(6).source, TYPED)
        world.run(world.now + 2, stop=False)
        ours['pilots'] = ()
        second = world.place((TYPED[0], 40001), board, pushes=True)
        world.run(world.now + 1, stop=False)
        world.check.moved_to((TYPED[0], 40001))                      # the link checked the board there
        world.run(world.now + 5, stop=False)
        second['pilots'], ours['pilots'] = (), (board,)
        world.run(world.now + 2, stop=False)
        self.assertTrue(world.check.admits(TYPED, b'', world.now))
        self.assertFalse(world.check.neighbours)

    def test_an_answer_to_the_rtt_request_of_the_link_is_no_answer_for_a_port(self):
        for stream, source in ((False, TYPED), (True, None)):
            with self.subTest(stream=stream):
                check = RobotCheck(TYPED, 0.0, seed=1, stream=stream)
                board = Autopilot(-100)
                for data in (board.heartbeat(), board.answer(0.5, 12345)):       # a number the check never sent
                    check.feed(mavlink.MAVLink(None).parse_buffer(data)[0], source, 0.5)
                self.assertIsNone(check.verdict(0.6))

    def test_udp_listen_never_writes_first(self):
        world = self.world(write=False)
        self.strangers(world, 3)
        self.assertIsNone(world.run(8))
        self.assertEqual(world.sent, [])
        source = (TYPED[0], 49152)
        world.place(source, Autopilot(-100), pushes=True)
        found = world.run(20)
        self.assertEqual((found.kind, found.source, found.destination), ('one', source, source))
        self.assertEqual(world.written_to(), {source})

    def test_a_second_robot_that_shows_up_after_the_choice_is_noticed(self):
        world = self.world()
        place = world.place(TYPED, Autopilot(-100))
        self.assertEqual(world.run(6).kind, 'one')
        place['pilots'] += (Autopilot(-4000, seq=140),)
        world.run(world.now + 4, stop=False)
        self.assertEqual(world.check.verdict(world.now).kind, 'several_same')

    def test_twins_switched_on_together_are_never_taken_for_one_robot(self):
        """Seeds that got past the choice and were noticed only after 0.3-9.7 s of control: a number both had answered was
        put down to a network that doubles, their mixed packet numbers were not waited for."""
        for seed, rtt, loss, jitter, double in (
                (5078, .1, .05, .05, 0), (5073, .6, .2, .2, 0), (5166, .6, .4, .2, .1), (5299, .6, .4, .2, .1),
                (5391, .6, .4, .2, .1), (5095, .6, .6, .3, 0), (5122, .6, .6, .3, 0), (5439, .6, .6, .3, 0),
                (5121, 1.5, .6, .3, .2)):
            with self.subTest(seed=seed):
                world = self.world(seed, rtt=rtt, loss=loss, jitter=jitter, double=double)
                first = Autopilot(-100 - 7 * seed, seq=seed % 256)
                world.place(TYPED, first, Autopilot(first.boot - 0.02 * (1 + seed % 25), seq=seed * 37 % 256),
                            pushes=seed % 2 == 0)
                self.assertEqual(world.run(40).kind, 'several_same')

    def test_twins_that_answer_no_number_are_told_by_their_packet_numbers(self):
        world = self.world()
        world.place(TYPED, Autopilot(-100, seq=10, timesync=False), Autopilot(-300, seq=30, timesync=False), pushes=True)
        world.run(20, stop=False)
        self.assertEqual(world.check.verdict(world.now).kind, 'several_same')

    def test_fast_telemetry_is_one_robot(self):
        """200 packets a second: its packet numbers go round in 1.3 s and are no second stream."""
        for loss, jitter in ((0.0, 0.0), (0.4, 0.2)):
            with self.subTest(loss=loss):
                world = self.world(3, rtt=0.1, loss=loss, jitter=jitter)
                world.place(TYPED, Autopilot(-100), pushes=True, telemetry_s=0.005)
                self.assertEqual(world.run(6).kind, 'one')
                world.run(world.now + 12, stop=False)
                before = len(world.sent)
                world.run(world.now + 3, stop=False)
                self.assertEqual(len(world.sent), before)                        # nothing left to ask
                self.assertEqual(world.check.verdict(world.now).kind, 'one')

    def test_one_robot_is_not_asked_for_ever_and_a_restart_makes_no_second_robot(self):
        world = self.world(loss=0.1, jitter=0.05)
        place = world.place(TYPED, Autopilot(-100, seq=200))
        self.assertEqual(world.run(6).kind, 'one')
        world.run(world.now + 11, stop=False)
        sent = len(world.sent)
        world.run(world.now + 5, stop=False)
        self.assertEqual(len(world.sent), sent)
        place['pilots'] = (Autopilot(world.now, seq=0),)
        world.run(world.now + 20, stop=False)
        self.assertEqual(world.check.verdict(world.now).kind, 'one')
        self.assertLessEqual(len(world.sent) - sent, 60)

    def test_a_second_address_that_changes_must_prove_itself_again(self):
        old, new, liar = ('10.8.0.2', 14550), ('10.8.0.9', 14550), ('100.64.0.50', 14550)
        for changed in (new, (old[0], 40001)):
            with self.subTest(changed=changed):
                world = self.world(rtt=0.1)
                world.place(liar, Autopilot(-77), pushes=True)
                place = world.place(TYPED, Autopilot(-100), answers_from=old)
                self.assertEqual(world.run(6).source, old)
                world.run(world.now + 12, stop=False)
                self.assertFalse(world.check.admits(changed, b'', world.now))
                place['source'], cut = changed, world.now
                while world.check.verdict(world.now).source == old and world.now < cut + 6:
                    world.run(world.now + 0.05, stop=False)
                verdict = world.check.verdict(world.now)
                self.assertEqual((verdict.kind, verdict.source, verdict.destination, verdict.proven),
                                 ('one', changed, TYPED, True))
                self.assertLessEqual(world.now - cut, 2.5)
                self.assertEqual(world.written_to(), {TYPED})
                self.assertFalse(world.check.admits(old, b'', world.now))
                self.assertFalse(world.check.admits(liar, b'', world.now))

    def test_a_second_robot_noticed_while_driving_does_not_lose_the_first(self):
        """ARM is refused then, the control goes on: also when the robot begins to answer from another address."""
        world = self.world()
        place = world.place(TYPED, Autopilot(-100), answers_from=('10.8.0.2', 14550))
        self.assertTrue(world.run(6).proven)
        place['pilots'] += (Autopilot(-4000, seq=140),)
        world.run(world.now + 4, stop=False)
        self.assertEqual(world.check.verdict(world.now).kind, 'several_same')
        world.run(world.now + 8, stop=False)
        place['source'] = ('10.8.0.9', 14550)
        world.run(world.now + 6, stop=False)
        self.assertEqual(world.check.chosen.source, ('10.8.0.9', 14550))
        self.assertEqual(world.check.verdict(world.now).kind, 'several_same')
        self.assertEqual(world.written_to(), {TYPED})

    def test_after_a_refusal_nothing_more_is_sent_and_nobody_is_picked(self):
        for other in (1, 2):
            world = self.world()
            place = world.place(TYPED, Autopilot(-100), Autopilot(-300, sysid=other))
            kind = world.run(6).kind
            self.assertNotEqual(kind, 'one')
            sent = len(world.sent)
            place['pilots'] = place['pilots'][:1]                    # one of them is switched off
            world.run(world.now + 40, stop=False)
            self.assertEqual((world.check.verdict(world.now).kind, len(world.sent)), (kind, sent))


if __name__ == '__main__':
    unittest.main()
