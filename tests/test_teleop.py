"""S4.2: robot.teleop.Teleop: the MANUAL_CONTROL send loop, arm / disarm, estop, mode switch (Qt-free)."""
import dataclasses
import threading
import time
import types

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for
from robot.settings import TeleopSettings as _Defaults

RATE_HZ = _Defaults.control_rate_hz          # the default send rate (S12 T2: 40 Hz, was 25)


# --- stubs -----------------------------------------------------------------------------------------
class StubLink:
    """What Teleop uses of robot.link.MavLink: state, target, send(), command(), status(), subscribe()."""

    def __init__(self, profile=None, state=None):
        from robot import profiles
        from robot.link import Identity, LinkState
        from robot.mavlink_v2 import mavlink
        self.mavlink = mavlink
        self.state = state or LinkState.CONNECTED
        profile = profile or profiles.GENERIC
        self.target = Identity(1, 1, 0, mavlink.MAV_TYPE_GROUND_ROVER, 3, profile)
        self.sent = []                     # (t, MANUAL_CONTROL msg)
        self.commands = []                 # (t, cmd, params)
        self.results = {}                  # cmd -> list of MAV_RESULT to return in order (default ACCEPTED)
        self.command_delay_s = 0.0
        self.send_delay_once_s = 0.0
        self.custom_mode = profile.manual_mode            # S4.6.2: in MANUAL unless a test says otherwise
        self.armed = False
        self.listeners = {}
        self._lock = threading.Lock()

    def subscribe(self, event, fn):
        self.listeners.setdefault(event, []).append(fn)
        return lambda: None

    def target_ids(self):
        return self.target.sysid, self.target.compid

    def send(self, msg):
        if self.send_delay_once_s:
            delay, self.send_delay_once_s = self.send_delay_once_s, 0.0
            time.sleep(delay)
        with self._lock:
            self.sent.append((time.perf_counter(), msg))
        return True

    def command(self, cmd, *params, timeout=None, attempts=None, target=None):
        with self._lock:
            self.commands.append((time.perf_counter(), cmd, params))
            queue = self.results.get(cmd)
            result = queue.pop(0) if queue else self.mavlink.MAV_RESULT_ACCEPTED
        if self.command_delay_s:
            time.sleep(self.command_delay_s)
        if result is None:
            from robot.link import CommandTimeout
            raise CommandTimeout('stub: no ACK')
        return types.SimpleNamespace(command=cmd, result=result)

    def status(self):
        return types.SimpleNamespace(state=self.state, target=self.target, custom_mode=self.custom_mode,
                                     mode_name=self.target.profile.mode_name(self.custom_mode) if self.target else None,
                                     armed=self.armed,
                                     vehicle_state_stale=False, vehicle_state_age_s=0.1)

    def manual(self, since=0.0):
        with self._lock:
            return [m for t, m in self.sent if t >= since]

    def cmds(self, cmd=None):
        with self._lock:
            return [(c, p) for _t, c, p in self.commands if cmd is None or c == cmd]


class StubJournal:
    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def _rec(self, *call):
        with self._lock:
            self.calls.append(call)

    def command(self, name, result, text=None):
        self._rec('command', name, result)

    def expect_mode(self, custom_mode, within_s=5.0):
        self._rec('expect_mode', custom_mode, within_s)

    def expect_armed(self, armed, within_s=5.0):
        self._rec('expect_armed', armed, within_s)

    def add(self, level, source, text):
        self._rec('add', level, text, source)

    def texts(self):
        with self._lock:
            return [c[2] for c in self.calls if c[0] == 'add']

    def operator(self):
        """(level, text) of the operator's actions (S4.6.1)."""
        with self._lock:
            return [(c[1], c[2]) for c in self.calls if c[0] == 'add' and c[3] == 'operator']

    def of(self, kind):
        with self._lock:
            return [c[1:] for c in self.calls if c[0] == kind]


class StubTelemetry:
    def __init__(self):
        from robot.telemetry import TelemetrySnapshot
        self.snap = TelemetrySnapshot()

    def snapshot(self):
        return self.snap


class StubControl:
    """ControlMapper's consumer side: snapshot() and take_requests()."""

    def __init__(self, **fields):
        from robot.control_input import ControlInput
        fields = dict(dict(connected=True, device='TX12'), **fields)
        self.c = ControlInput(t=time.perf_counter(), **fields)
        self.requests = []
        self.takes = 0                     # how often the send loop asked: once per tick
        self._lock = threading.Lock()

    def set(self, **fields):
        with self._lock:
            self.c = dataclasses.replace(self.c, **fields)

    def request(self, kind, source=None, note=None):
        from robot.control_input import Request
        with self._lock:
            self.requests.append(Request(kind, time.perf_counter(), source, note))

    def snapshot(self):
        with self._lock:
            return self.c

    def take_requests(self):
        with self._lock:
            out, self.requests = self.requests, []
            self.takes += 1
            return out


def intervals(msgs_times):
    return [b - a for a, b in zip(msgs_times, msgs_times[1:])]


class Base(WatchdogTestCase):
    def rig(self, profile=None, control=None, no_target=False, **settings):
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        self.link = StubLink(profile)
        self.identity = self.link.target
        if no_target:
            self.link.target = None
        self.journal = StubJournal()
        self.control = control or StubControl()
        self.teleop = Teleop(self.link, StubTelemetry(), self.journal, self.control, TeleopSettings(**settings))
        self.addCleanup(self.teleop.close)
        return self.teleop.start()

    def last(self):
        msgs = self.link.manual()
        return msgs[-1] if msgs else None

    def fields(self, msg):
        return dict(x=msg.x, y=msg.y, z=msg.z, r=msg.r)


# --- the send loop ----------------------------------------------------------------------------------
class SendLoopTest(Base):
    def test_rate_fields_and_target(self):
        from robot import profiles
        self.rig(profiles.ARDUPILOT_ROVER)
        self.control.set(throttle=0.5, steering=-0.25)
        time.sleep(1.0)
        t0 = time.perf_counter()
        time.sleep(2.0)
        sent = [t for t, _m in self.link.sent if t >= t0]
        self.assertTrue(0.9 * 2 * RATE_HZ <= len(sent) <= 1.1 * 2 * RATE_HZ, len(sent))   # the rate +-10 %
        msg = self.last()
        self.assertEqual((msg.get_type(), msg.target), ('MANUAL_CONTROL', 1))
        self.assertEqual(self.fields(msg), dict(x=0, y=-250, z=500, r=0))
        st = self.teleop.status()
        self.assertTrue(st.sending)
        self.assertEqual(st.last_fields, dict(x=0, y=-250, z=500, r=0))
        self.assertAlmostEqual(st.rate_hz, RATE_HZ, delta=0.1 * RATE_HZ)
        self.assertLess(st.interval_p95_s, 1.5 / RATE_HZ)

    def test_generic_fields(self):
        self.rig()
        self.control.set(throttle=0.6, steering=0.3)
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().x == 600, 1))
        self.assertEqual(self.fields(self.last()), dict(x=600, y=300, z=0, r=0))

    def test_no_burst_after_a_stall(self):
        self.rig()
        time.sleep(0.3)
        self.link.send_delay_once_s = 0.25                              # the loop is late by ~6 slots
        time.sleep(1.0)
        times = [t for t, _m in self.link.sent]
        self.assertGreater(max(intervals(times)), 0.2)
        self.assertGreaterEqual(min(intervals(times)), 0.040 * 0.25)    # no catch-up burst
        self.assertGreater(self.teleop.status().skipped_slots, 0)

    def test_send_loop_not_blocked_by_a_slow_command(self):
        self.rig()
        self.link.command_delay_s = 1.0
        self.control.request('disarm')
        time.sleep(0.2)
        t0 = time.perf_counter()
        time.sleep(0.6)
        self.assertGreaterEqual(len(self.link.manual(t0)), 12)

    def test_no_target_no_sending(self):
        self.rig(no_target=True)
        time.sleep(0.3)
        self.assertEqual(self.link.sent, [])
        st = self.teleop.status()
        self.assertFalse(st.sending)
        self.assertIn('робот', st.not_sending)
        self.link.target = self.identity                                # the vehicle answers
        for fn in self.link.listeners['target']:
            fn(self.identity)
        self.assertTrue(wait_for(lambda: self.link.sent, 1))

    def test_joystick_never_connected_no_sending(self):
        self.rig(control=StubControl(connected=False))
        time.sleep(0.3)
        self.assertEqual(self.link.sent, [])
        self.assertIn('пульт', self.teleop.status().not_sending)

    def test_profile_without_manual_mapping_is_not_driven(self):
        from robot import profiles
        self.rig(profiles.ARDUPILOT_OTHER)
        time.sleep(0.3)
        self.assertEqual(self.link.sent, [])
        self.assertIn('MANUAL_CONTROL', self.teleop.status().not_sending)

    def test_joystick_lost_neutral_then_silence(self):
        self.rig(neutral_on_loss_s=0.5)
        self.control.set(throttle=0.8)
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().x == 800, 1))
        t_lost = time.perf_counter()
        self.control.set(connected=False, throttle=0.0)
        time.sleep(1.0)
        after = [(t, m) for t, m in self.link.sent if t > t_lost + 0.03]
        self.assertTrue(after)
        self.assertTrue(all(m.x == 0 and m.y == 0 for _t, m in after))
        self.assertLessEqual(after[-1][0] - t_lost, 0.5 + 0.05)
        self.assertGreaterEqual(after[-1][0] - t_lost, 0.5 - 0.06)
        st = self.teleop.status()
        self.assertFalse(st.sending)
        self.assertIn('пульт', st.not_sending)
        self.control.set(connected=True, throttle=0.5)                  # back: sending again
        self.assertTrue(wait_for(lambda: self.last().x == 500, 1))

    def test_failed_sends_not_counted_as_sent(self):
        self.rig()
        self.assertTrue(wait_for(lambda: self.teleop.status().sent > 0, 1))
        self.link.send = lambda msg: False
        time.sleep(0.2)
        st = self.teleop.status()
        time.sleep(0.2)
        st2 = self.teleop.status()
        self.assertEqual(st2.sent, st.sent)
        self.assertGreater(st2.send_failures, st.send_failures)

    def test_zero_neutral_on_loss_is_immediate_silence(self):
        self.rig(neutral_on_loss_s=0.0)
        self.control.set(throttle=0.5)
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().x == 500, 1))
        self.control.set(connected=False, throttle=0.0)
        time.sleep(0.1)
        t0 = time.perf_counter()
        time.sleep(0.2)
        self.assertEqual(self.link.manual(t0), [])
        xs = [m.x for m in self.link.manual()]
        self.assertTrue(all(x == 500 for x in xs[xs.index(500):]), xs)     # no neutral after the loss

    def test_link_lost_keeps_sending_and_journals_once(self):
        from robot.link import LinkState
        self.rig()
        self.control.set(throttle=0.4)
        self.link.state = LinkState.LOST
        time.sleep(0.2)
        t0 = time.perf_counter()
        time.sleep(0.4)
        self.assertGreaterEqual(len(self.link.manual(t0)), 8)
        self.assertEqual(self.last().x, 400)
        # teleop's own line once (the link grade «Зв'язок дуже поганий: зв'язок втрачено» is the quality watch's)
        lost = [t for t in self.journal.texts() if t.startswith('Зв’язок втрачено')]
        self.assertEqual(len(lost), 1, self.journal.texts())


# --- arm / disarm ---------------------------------------------------------------------------------
class ArmTest(Base):
    def arm_cmds(self):
        return self.link.cmds(self.link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM)

    def test_arm_with_neutral_sticks(self):
        self.rig(our_command_window_s=2.0)
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: self.journal.of('command'), 1))
        self.assertEqual(self.arm_cmds(), [(self.link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, (1,))])
        self.assertIn(('expect_armed', True, 2.0), [('expect_armed',) + c for c in self.journal.of('expect_armed')])
        self.assertEqual(self.journal.of('command'), [('ARM', 'ACCEPTED')])
        st = self.teleop.status()
        self.assertEqual((st.last_command, st.last_result), ('ARM', 'ACCEPTED'))

    def test_arm_rejected_locally(self):
        from robot.link import LinkState
        cases = [(dict(throttle=0.3), None, 'Арм відхилено: газ не в нулі'),
                 (dict(throttle_blocked='чекаю газ 0 після ARM'), None, 'Арм відхилено: газ не в нулі'),
                 (dict(reverse_pending=True, throttle_blocked='реверс зміниться, коли стіки будуть у центрі'), None,
                  'Арм відхилено: реверс змінюється: стіки в центр'),
                 (dict(steering_blocked='чекаю кермо 0 після підключення'), None, 'Арм відхилено: кермо не в нулі'),
                 (dict(steering=-0.3), None, 'Арм відхилено: кермо не в нулі'),
                 (dict(connected=False), None, 'Арм відхилено: пульт відключено'),
                 ({}, LinkState.LOST, 'Арм відхилено: немає зв’язку з роботом'),
                 ({}, LinkState.WAITING_HEARTBEAT, 'Арм відхилено: немає зв’язку з роботом')]
        for fields, state, reason in cases:
            with self.subTest(reason=reason, state=state):
                self.rig()
                self.control.set(**fields)
                if state:
                    self.link.state = state
                time.sleep(0.1)
                self.control.request('arm')
                self.assertTrue(wait_for(lambda: any(reason in t for t in self.journal.texts()), 1),
                                self.journal.texts())
                time.sleep(0.1)
                self.assertEqual([p for _c, p in self.arm_cmds() if p[:1] == (1,)], [])    # no ARM sent
                self.assertIn(reason, self.teleop.status().arm_blocked)
                self.teleop.close()

    def test_arm_rechecked_when_it_leaves_the_queue(self):
        # S4.5 (lossy_relay bad): ARM accepted locally with centred sticks waited behind a DISARM's retries;
        # by the time it was sent the throttle was up and ArduPilot refused it ("Throttle (RC3) is not neutral")
        self.rig()
        self.link.command_delay_s = 0.4
        self.control.request('disarm')
        time.sleep(0.1)
        self.control.request('arm')                                    # sticks centred: accepted locally
        time.sleep(0.1)
        self.control.set(throttle=0.5)                                 # ... then throttle up while it waits
        self.assertTrue(wait_for(lambda: any('черзі' in t for t in self.journal.texts()), 2), self.journal.texts())
        time.sleep(0.2)
        self.assertEqual([p for _c, p in self.arm_cmds() if p[:1] == (1,)], [])
        self.assertIn('Арм відхилено: газ не в нулі', self.teleop.status().arm_blocked)

    def test_arm_too_old_in_the_queue_is_dropped(self):
        self.rig()
        self.link.command_delay_s = 1.3
        self.control.request('disarm')
        time.sleep(0.1)
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: any('застарів' in t for t in self.journal.texts()), 3), self.journal.texts())
        self.assertEqual([p for _c, p in self.arm_cmds() if p[:1] == (1,)], [])

    def test_denied_arm_goes_to_the_journal(self):
        self.rig()
        m = self.link.mavlink
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [m.MAV_RESULT_DENIED]
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: self.journal.of('command') == [('ARM', 'DENIED')], 1))

    def test_command_timeout_is_journaled(self):
        self.rig()
        self.link.results[self.link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM] = [None]
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: self.journal.of('command') == [('ARM', 'TIMEOUT')], 1))

    def test_disarm_never_blocked(self):
        from robot.link import LinkState
        self.rig()
        self.control.set(throttle=0.9, steering=0.9, connected=False)
        self.link.state = LinkState.LOST
        self.control.request('disarm')
        self.assertTrue(wait_for(lambda: self.arm_cmds(), 1))
        self.assertEqual(self.arm_cmds(), [(self.link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, (0, 21196))])
        self.assertIn(('expect_armed', False), [('expect_armed',) + c[:1] for c in self.journal.of('expect_armed')])

    def test_close_does_not_disarm_and_sends_neutral_three_times(self):
        self.rig()
        self.control.set(throttle=0.7)
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().x == 700, 1))
        t0 = time.perf_counter()
        self.teleop.close()
        self.assertLess(time.perf_counter() - t0, 0.5)
        tail = [m for t, m in self.link.sent if t >= t0]
        self.assertEqual([(m.x, m.y) for m in tail], [(0, 0)] * 3)
        n = len(self.link.sent)
        time.sleep(0.2)
        self.assertEqual(len(self.link.sent), n)
        self.assertAlmostEqual(self.teleop.status().rate_hz, RATE_HZ, delta=0.1 * RATE_HZ)   # the burst is not in it
        self.assertEqual(self.arm_cmds(), [])
        self.assertEqual(self.link.cmds(), [])


# --- reverse (S4.6.4) ------------------------------------------------------------------------------
class ReverseRuleTest(WatchdogTestCase):
    """profiles.reverse_output: what teleop sends with REVERSE on (throttle, steering in -1..1)."""

    def test_rules(self):
        from robot import profiles
        from robot.profiles import reverse_output
        A, G, P = profiles.ARDUPILOT_ROVER, profiles.GENERIC, profiles.PX4
        cases = [
            # profile, rule, reverse, (thr, str) in -> out
            (A, 'camera', False, (0.5, 0.5), (0.5, 0.5)),      # normal: untouched
            (A, 'camera', True, (0.0, 0.5), (0.0, 0.5)),       # pivot: CW as in normal
            (A, 'camera', True, (0.5, 0.5), (-0.5, -0.5)),     # backing: ArduPilot flips its yaw, we flip back
            (A, 'camera', True, (0.05, 0.5), (0.0, 0.5)),      # tiny backing throttle snapped to 0 (z -20..-65 = 0)
            (A, 'camera', True, (0.1, 0.5), (-0.1, -0.5)),
            (A, 'camera', True, (-0.5, 0.5), (0.5, 0.5)),      # stick back in reverse = forward
            (A, 'camera', True, (-0.05, -0.5), (0.05, -0.5)),
            (G, 'camera', True, (0.5, 0.5), (-0.5, 0.5)),      # fake_robot: yaw sign independent of throttle
            (G, 'camera', True, (0.05, 0.5), (-0.05, 0.5)),
            (P, 'camera', True, (0.5, 0.5), (-0.5, 0.5)),      # PX4: unverified, as Generic
            (A, 'mirror', True, (0.5, 0.5), (-0.5, -0.5)),
            (A, 'mirror', True, (0.0, 0.5), (0.0, -0.5)),
            (G, 'mirror', True, (0.5, 0.5), (-0.5, -0.5)),
        ]
        for profile, rule, rev, given, expected in cases:
            with self.subTest(profile=profile.name, rule=rule, reverse=rev, given=given):
                out = reverse_output(profile, *given, reverse=rev, rule=rule)
                self.assertEqual(tuple(round(v, 6) for v in out), expected)
        self.assertTrue(A.yaw_flips_backing)
        self.assertFalse(G.yaw_flips_backing)
        with self.assertRaises(ValueError):
            reverse_output(A, 0.5, 0.5, reverse=True, rule='other')


class ReverseTest(Base):
    def test_sent_fields_follow_the_rule_and_status_shows_it(self):
        from robot import profiles
        for rule, expected in (('camera', (-500, -500)), ('mirror', (-500, -500))):
            with self.subTest(rule=rule):
                self.rig(profiles.ARDUPILOT_ROVER, reverse_steering=rule)
                self.control.set(throttle=0.5, steering=0.5, reverse=True)
                self.assertTrue(wait_for(lambda: self.last() is not None and self.last().z == expected[0], 1))
                self.assertEqual((self.last().z, self.last().y), expected)
                self.assertTrue(self.teleop.status().reverse)
                self.teleop.close()
        self.rig(profiles.ARDUPILOT_ROVER, reverse_steering='mirror')
        self.control.set(throttle=0.0, steering=0.5, reverse=True)
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().y == -500, 1))

    def test_reverse_journal_and_setting(self):
        from robot.settings import TELEOP_TOOLTIPS, TeleopSettings
        self.rig()
        self.control.request('reverse', 'Пульт: SB', 'РЕВЕРС увімкнено')
        self.assertTrue(wait_for(lambda: self.journal.operator(), 1))
        self.assertEqual(self.journal.operator(), [('ІНФО', 'Пульт: SB → РЕВЕРС увімкнено')])
        self.assertEqual(TeleopSettings().reverse_steering, 'camera')
        with self.assertRaises(ValueError):
            TeleopSettings(reverse_steering='flip').validate()
        tip = TELEOP_TOOLTIPS['reverse_steering']
        for word in ('NEW', 'camera', 'mirror', 'camera (за замовчуванням)'):
            self.assertIn(word, tip)


# --- slew limits (S4.6.5) ---------------------------------------------------------------------------
class SlewTest(Base):
    def xs(self, since):
        return [(t, m.x) for t, m in self.link.sent if t >= since and m.get_type() == 'MANUAL_CONTROL']

    def test_rise_is_limited_fall_is_not(self):
        self.rig(throttle_slew_per_s=2.0)                               # Generic: x = throttle
        t0 = time.perf_counter()
        self.control.set(throttle=1.0)
        self.assertTrue(wait_for(lambda: self.last().x == 1000, 2))
        rise = self.xs(t0)
        full_at = next(t for t, x in rise if x == 1000) - t0
        self.assertGreater(full_at, 0.4)                                # 1.0 at 2.0 /s: 0.5 s
        self.assertLess(full_at, 0.7)
        steps = [b - a for (_, a), (_, b) in zip(rise, rise[1:])]
        self.assertLessEqual(max(steps), 130)                           # 2.0/s x 40-60 ms
        t1 = time.perf_counter()
        self.control.set(throttle=0.0)
        self.assertTrue(wait_for(lambda: self.last().x == 0, 0.2))      # towards zero: at once
        self.assertEqual([x for t, x in self.xs(t1)][0], 0)

    def test_sign_change_goes_to_zero_at_once_then_rises(self):
        self.rig(throttle_slew_per_s=2.0, steering_slew_per_s=4.0)
        self.control.set(throttle=1.0, steering=1.0)
        self.assertTrue(wait_for(lambda: self.last().x == 1000 and self.last().y == 1000, 2))
        t1 = time.perf_counter()
        self.control.set(throttle=-1.0, steering=-1.0)
        self.assertTrue(wait_for(lambda: self.last().x == -1000, 2))
        first = [(m.x, m.y) for t, m in self.link.sent if t >= t1 and m.get_type() == 'MANUAL_CONTROL'][0]
        self.assertTrue(-130 <= first[0] <= 0 and -250 <= first[1] <= 0, first)

    def test_reverse_rule_holds_while_ramping(self):
        # review: the slew runs on the stick values, so the ArduPilot reverse rule (no backing throttle under
        # 0.10, steering flipped only while backing) holds for every message sent during the ramp
        from robot import profiles
        self.rig(profiles.ARDUPILOT_ROVER, throttle_slew_per_s=2.0)
        t0 = time.perf_counter()
        self.control.set(throttle=1.0, steering=0.5, reverse=True)
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().z == -1000, 2))
        sent = [(m.z, m.y) for t, m in self.link.sent if t >= t0 and m.get_type() == 'MANUAL_CONTROL']
        self.assertGreater(len(sent), 5)
        for z, y in sent:
            self.assertFalse(-100 < z < 0, sent)
            self.assertEqual(y, -500 if z < 0 else 500, sent)

    def test_unverified_check_uses_the_sent_throttle(self):
        # review: a slow slew keeps the sent throttle low; that is not "the robot ignores MANUAL_CONTROL"
        import dataclasses
        from robot import profiles
        from robot.telemetry import Field
        self.rig(profiles.PX4, throttle_slew_per_s=0.02)
        self.teleop.telemetry.snap = dataclasses.replace(self.teleop.telemetry.snap,
                                                         ground_speed=Field(0.0, 'm/s', stale=False))
        self.link.armed = True
        self.control.set(throttle=0.8)
        time.sleep(3.6)
        self.assertFalse([t for t in self.journal.texts() if 'ігнорує MANUAL_CONTROL' in t], self.journal.texts())

    def test_off_by_default(self):
        self.rig()
        self.control.set(throttle=1.0)
        t0 = time.perf_counter()
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().x == 1000, 0.15))
        self.assertLess(time.perf_counter() - t0, 0.15)

    def test_neutral_resets_the_ramp(self):
        self.rig(throttle_slew_per_s=2.0)
        self.control.set(throttle=1.0)
        self.assertTrue(wait_for(lambda: self.last().x == 1000, 2))
        self.control.request('disarm')                                  # neutral
        self.assertTrue(wait_for(lambda: self.last().x == 0, 0.5))
        self.control.set(throttle=0.0)
        self.control.request('arm')                                     # accepted by the stub at once
        self.assertTrue(wait_for(lambda: not self.teleop.status().neutral_until_arm, 1))
        t1 = time.perf_counter()
        self.control.set(throttle=1.0)
        self.assertTrue(wait_for(lambda: self.last().x == 1000, 2))
        self.assertGreater(time.perf_counter() - t1, 0.35)              # ramps again from 0

    def test_settings(self):
        from robot.settings import TELEOP_TOOLTIPS, TeleopSettings
        s = TeleopSettings()
        self.assertEqual((s.throttle_slew_per_s, s.steering_slew_per_s), (0.0, 0.0))
        for name in ('throttle_slew_per_s', 'steering_slew_per_s'):
            for bad in (-1.0, 21.0):
                with self.assertRaises(ValueError):
                    TeleopSettings(**{name: bad}).validate()
            self.assertIn('0..20', TELEOP_TOOLTIPS[name])
            self.assertIn('NEW.', TELEOP_TOOLTIPS[name])

    def test_status_shows_smoothing(self):
        self.rig()
        self.control.set(smoothing=0.4, expo=0.32)
        self.assertTrue(wait_for(lambda: self.teleop.status().smoothing == 0.4, 1))
        self.control.request('smoothing', 'Пульт: S1', 'згладжування 40 %')
        self.assertTrue(wait_for(lambda: self.journal.operator(), 1))
        self.assertEqual(self.journal.operator(), [('ІНФО', 'Пульт: S1 → згладжування 40 %')])
        self.control.set(smoothing_level=1, expo=0.4)                                  # S4.6.7: SB levels
        self.assertTrue(wait_for(lambda: self.teleop.status().smoothing_level == 1, 1))
        self.assertEqual(self.teleop.status().expo, 0.4)


# --- DISARM is the stop (S4.6.3) ------------------------------------------------------------------
class DisarmTest(Base):
    FORCED = (0, 21196)

    def disarms(self):
        m = self.link.mavlink
        return [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM)]

    def test_every_disarm_is_sent_forced_and_nothing_else(self):
        from robot import profiles
        for profile in (profiles.ARDUPILOT_ROVER, profiles.PX4, profiles.GENERIC):
            with self.subTest(profile=profile.name):
                self.rig(profile)
                self.control.request('disarm', 'Пульт: SF')
                self.assertTrue(wait_for(lambda: self.journal.of('command'), 1))
                time.sleep(0.2)
                self.assertEqual(self.link.cmds(), [(self.link.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, self.FORCED)])
                self.assertEqual(self.journal.of('command'), [('DISARM', 'ACCEPTED')])     # no "примусово"
                self.assertEqual(self.journal.operator(), [('ІНФО', 'Пульт: SF → DISARM')])
                self.teleop.close()

    def test_software_stop_disarms(self):
        self.rig()
        self.control.request('stop', 'Клавіатура: Пробіл', 'СТОП')
        self.assertTrue(wait_for(lambda: self.disarms() == [self.FORCED], 1), self.link.cmds())
        self.assertEqual(self.journal.operator(), [('ІНФО', 'Клавіатура: Пробіл → СТОП')])

    def test_neutral_until_the_disarm_is_answered(self):
        self.rig()
        self.control.set(throttle=0.8, steering=0.5)                  # a stub: does not block by itself
        self.assertTrue(wait_for(lambda: self.last() is not None and self.last().x == 800, 1))
        self.link.command_delay_s = 0.4
        t0 = time.perf_counter()
        self.control.request('disarm')
        self.assertTrue(wait_for(lambda: self.last().x == 0, 1))
        first_neutral = next(t for t, msg in self.link.sent if t >= t0 and msg.x == 0)
        self.assertLess(first_neutral - t0, 0.06)
        time.sleep(0.25)                                               # the DISARM is still waiting for its ACK
        during = [(m.x, m.y) for t, m in self.link.sent if first_neutral <= t <= time.perf_counter()]
        self.assertEqual(set(during), {(0, 0)})

    def test_denied_disarm_is_journaled_not_retried(self):
        m = StubLink().mavlink
        self.rig()
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [m.MAV_RESULT_DENIED]
        self.control.request('disarm')
        self.assertTrue(wait_for(lambda: self.journal.of('command') == [('DISARM', 'DENIED')], 1))
        time.sleep(0.3)
        self.assertEqual(self.disarms(), [self.FORCED])

    def test_pending_arm_dropped_by_a_stop(self):
        self.rig()
        self.link.command_delay_s = 0.3
        self.control.request('disarm')                                 # occupies the command thread
        time.sleep(0.1)
        self.control.request('arm')
        time.sleep(0.05)
        self.control.request('stop', 'Клавіатура: Пробіл', 'СТОП')
        time.sleep(1.0)
        self.assertEqual([p for p in self.disarms() if p[:1] == (1,)], [])

    def test_rejected_arm_keeps_the_neutral(self):
        # review: neutral after a DISARM ends only when an ARM is ACCEPTED, not when it is requested
        from robot import profiles
        m = StubLink().mavlink
        self.rig(profiles.ARDUPILOT_ROVER)
        self.control.request('disarm')
        self.assertTrue(wait_for(lambda: self.disarms(), 1))
        self.link.custom_mode = 4
        self.link.results[m.MAV_CMD_DO_SET_MODE] = [m.MAV_RESULT_DENIED]
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: any('режим MANUAL не встановлено' in t for t in self.journal.texts()), 1))
        self.control.set(throttle=0.8)
        time.sleep(0.2)
        self.assertEqual((self.last().z, self.teleop.status().neutral_until_arm), (0, True))
        self.link.results[m.MAV_CMD_DO_SET_MODE] = []
        self.control.set(throttle=0.0)
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: not self.teleop.status().neutral_until_arm, 1))
        self.control.set(throttle=0.8)
        self.assertTrue(wait_for(lambda: self.last().z > 0, 1))

    def test_failed_disarm_shows_the_robot_still_armed(self):
        # review: no retry (S4.6.3), but the status must say the STOP did not take
        m = StubLink().mavlink
        self.rig()
        self.link.armed = True
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [m.MAV_RESULT_DENIED]
        self.control.request('stop', 'Клавіатура: Пробіл', 'СТОП')
        self.assertTrue(wait_for(lambda: self.teleop.status().robot_blocked, 1))
        self.assertIn('DISARM не виконано (DENIED)', self.teleop.status().robot_blocked)
        self.assertIn('Пробіл', self.teleop.status().robot_blocked)
        self.link.armed = False
        self.assertIsNone(self.teleop.status().robot_blocked)

    def test_close_sends_a_requested_disarm_once(self):
        m = StubLink().mavlink
        self.rig()
        self.link.command_delay_s = 0.4                                 # an ARM is waiting for its ACK
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: self.link.cmds(), 1))
        self.control.request('disarm')
        time.sleep(0.1)
        t0 = time.perf_counter()
        self.teleop.close()
        self.assertLess(time.perf_counter() - t0, 0.5)
        longs = [msg for t, msg in self.link.sent if t >= t0 and msg.get_type() == 'COMMAND_LONG']
        self.assertEqual([(c.command, c.param1, c.param2) for c in longs],
                         [(m.MAV_CMD_COMPONENT_ARM_DISARM, 0, 21196)])


# --- MANUAL is set by the program (S4.6.2) ---------------------------------------------------------
class ManualModeTest(Base):
    def mode_and_arm(self):
        m = self.link.mavlink
        return [(c, p) for c, p in self.link.cmds() if c in (m.MAV_CMD_DO_SET_MODE, m.MAV_CMD_COMPONENT_ARM_DISARM)]

    def test_arm_sets_manual_first(self):
        from robot import profiles
        m = StubLink().mavlink
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.custom_mode = 4                                        # HOLD
        self.control.request('arm', 'Пульт: SF')
        self.assertTrue(wait_for(lambda: len(self.mode_and_arm()) == 2, 1), self.link.cmds())
        self.assertEqual(self.mode_and_arm(), [(m.MAV_CMD_DO_SET_MODE, (m.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 0)),
                                               (m.MAV_CMD_COMPONENT_ARM_DISARM, (1,))])
        self.assertEqual([c[0] for c in self.journal.of('expect_mode')], [0])
        self.assertTrue(wait_for(lambda: self.journal.of('command') == [('MODE MANUAL', 'ACCEPTED'),
                                                                        ('ARM', 'ACCEPTED')], 1))

    def test_already_in_manual_only_arms(self):
        from robot import profiles
        m = StubLink().mavlink
        self.rig(profiles.ARDUPILOT_ROVER)                               # custom_mode 0 = MANUAL
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: self.mode_and_arm(), 1))
        time.sleep(0.2)
        self.assertEqual(self.mode_and_arm(), [(m.MAV_CMD_COMPONENT_ARM_DISARM, (1,))])

    def test_unknown_mode_is_set_too(self):
        from robot import profiles
        m = StubLink().mavlink
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.custom_mode = None
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: len(self.mode_and_arm()) == 2, 1))
        self.assertEqual(self.mode_and_arm()[0][0], m.MAV_CMD_DO_SET_MODE)

    def test_mode_refused_no_arm(self):
        from robot import profiles
        m = StubLink().mavlink
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.custom_mode = 4
        self.link.results[m.MAV_CMD_DO_SET_MODE] = [m.MAV_RESULT_DENIED]
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: any('режим MANUAL не встановлено (DENIED)' in t
                                             for t in self.journal.texts()), 1), self.journal.texts())
        time.sleep(0.2)
        self.assertEqual([p for c, p in self.mode_and_arm() if c == m.MAV_CMD_COMPONENT_ARM_DISARM], [])
        self.assertIn('режим MANUAL не встановлено', self.teleop.status().arm_blocked)

    def test_disarm_while_the_mode_is_set_cancels_the_arm(self):
        from robot import profiles
        m = StubLink().mavlink
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.custom_mode = 4
        self.link.command_delay_s = 0.3
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: self.link.cmds(), 1))
        self.control.request('disarm')
        self.assertTrue(wait_for(lambda: len(self.link.cmds()) >= 2, 2))
        time.sleep(0.5)
        self.assertEqual([p for c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM)], [(0, 21196)])

    def test_sticks_moved_while_the_mode_is_set_reject_the_arm(self):
        from robot import profiles
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.custom_mode = 4
        self.link.command_delay_s = 0.3
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: self.link.cmds(), 1))
        self.control.set(throttle=0.5)
        self.assertTrue(wait_for(lambda: any('Арм відхилено: газ не в нулі' in t for t in self.journal.texts()), 2))
        m = self.link.mavlink
        self.assertEqual([p for c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM)], [])

    def test_external_hold_is_not_overridden(self):
        from robot import profiles
        control = StubControl(labels={'arm': 'SF'})
        self.rig(profiles.ARDUPILOT_ROVER, control=control)
        self.link.armed = True
        control.set(throttle=0.5)
        time.sleep(0.3)
        self.link.custom_mode = 4                                         # a failsafe / another GCS: HOLD
        hint = 'Режим HOLD змінено не нами; щоб їхати: SF: DISARM → ARM'
        self.assertTrue(wait_for(lambda: hint in self.journal.texts(), 1), self.journal.texts())
        time.sleep(0.5)
        self.assertEqual(self.journal.texts().count(hint), 1)
        self.assertEqual(self.link.cmds(), [])                              # never switched back by itself
        self.assertEqual(self.last().z, 500)                                # MANUAL_CONTROL still sent
        st = self.teleop.status()
        self.assertEqual(st.robot_blocked, 'робот у режимі HOLD, не MANUAL: щоб їхати, SF: DISARM → ARM')
        self.link.custom_mode = 0
        self.assertIsNone(self.teleop.status().robot_blocked)

    def test_same_tick_disarm_cancels_an_arm_waiting_for_its_mode(self):
        # review: [arm, disarm] in one tick; the ARM was already taken by the command thread
        from robot import profiles
        m = StubLink().mavlink
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.custom_mode = 4
        self.link.command_delay_s = 0.2
        self.control.request('arm')
        self.control.request('disarm')
        time.sleep(1.0)
        self.assertNotIn((1,), [p for c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM)])

    def test_slow_mode_ack_drops_the_arm(self):
        from robot import profiles
        m = StubLink().mavlink
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.custom_mode = 4
        self.link.command_delay_s = 2.2                                  # MANUAL accepted after 2.2 s
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: any('надто пізно' in t for t in self.journal.texts()), 4),
                        self.journal.texts())
        self.assertEqual([p for c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM)], [])

    def test_failsafe_right_after_our_manual_is_not_ours(self):
        from robot import profiles
        self.rig(profiles.ARDUPILOT_ROVER)
        self.link.custom_mode = 4
        self.control.request('arm')
        self.assertTrue(wait_for(lambda: len(self.link.cmds()) == 2, 1))
        self.link.custom_mode, self.link.armed = 0, True                  # MANUAL, armed (ours)
        time.sleep(0.5)
        self.link.custom_mode = 4                                         # failsafe HOLD 0.5 s later
        self.assertTrue(wait_for(lambda: any(t.startswith('Режим HOLD змінено не нами')
                                             for t in self.journal.texts()), 1), self.journal.texts())

    def test_old_mapping_note_is_journaled(self):
        self.rig()
        self.control.request('note', None, 'Файл пульта: функція РЕЖИМ більше не використовується')
        self.assertTrue(wait_for(lambda: 'Файл пульта: функція РЕЖИМ більше не використовується'
                                 in self.journal.texts(), 1))
        self.assertEqual(self.journal.operator(), [])


# --- the operator's actions in the journal (S4.6.1) ---------------------------------------------------
class OperatorJournalTest(Base):
    def test_each_action_names_its_control_and_the_robot_result_follows(self):
        self.rig()
        self.control.request('arm', 'Пульт: SF')
        self.assertTrue(wait_for(lambda: self.journal.of('command') == [('ARM', 'ACCEPTED')], 1))
        self.control.request('camera_swap_request', 'Пульт: SA')
        self.control.request('disarm', 'Пульт: SF')
        self.assertTrue(wait_for(lambda: len(self.journal.of('command')) == 2, 1))
        self.assertEqual(self.journal.operator(), [('ІНФО', 'Пульт: SF → ARM (запит)'),
                                                   ('ІНФО', 'Пульт: SF → DISARM')])

    def test_local_rejection_stays_after_the_request(self):
        self.rig()
        self.control.set(throttle=0.4)
        time.sleep(0.1)
        self.control.request('arm', 'Пульт: SF')
        self.assertTrue(wait_for(lambda: any('Арм відхилено: газ не в нулі' in t for t in self.journal.texts()), 1))
        texts = self.journal.texts()
        self.assertLess(texts.index('Пульт: SF → ARM (запит)'),
                        next(i for i, t in enumerate(texts) if t.startswith('Арм відхилено')))

    def test_sticks_are_never_journaled(self):
        self.rig()
        for value in (0.2, 0.9, -0.5, 0.0):
            self.control.set(throttle=value, steering=-value)
            time.sleep(0.05)
        self.assertEqual(self.journal.operator(), [])

    def test_unlabelled_request_still_journaled(self):
        self.rig()
        self.control.request('disarm')
        self.assertTrue(wait_for(lambda: self.journal.operator() == [('ІНФО', 'Пульт → DISARM')], 1),
                        self.journal.texts())


# --- settings -------------------------------------------------------------------------------------
class BatteryWarningTest(Base):
    """S5.3: the battery level is journaled and shown; nothing is sent to the robot for it."""

    def battery(self, cell, remaining, stale=False):
        from robot.telemetry import Field, TelemetrySnapshot
        f = lambda v, u: Field(v, u, 0.0, 'BATTERY_STATUS', 0.0, stale)       # noqa: E731
        self.teleop.telemetry.snap = TelemetrySnapshot(
            battery_voltage=f(cell * 3, 'V'), battery_cell_min=f(cell, 'V'), battery_cell_avg=f(cell, 'V'),
            battery_remaining=f(remaining, '%'), battery_cells=f(3, ''), battery_cells_from='estimated')

    def test_low_then_recovered_after_the_hold(self):
        self.rig()
        self.battery(3.45, 40)
        time.sleep(2.0)
        self.assertIsNone(self.teleop.status().battery_level)       # held 3 s first
        self.assertTrue(wait_for(lambda: self.teleop.status().battery_level == 'low', 2))
        st = self.teleop.status()
        self.assertEqual(st.battery_warning, 'БАТАРЕЯ НИЗЬКА: 10.35 В (3S оцінка, 3.45 В на банку), 40 %')
        adds = [c for c in self.journal.calls if c[0] == 'add' and c[3] == 'vehicle']
        self.assertEqual(adds, [('add', 'ПОПЕРЕДЖЕННЯ', 'Батарея низька: 10.35 В (3S оцінка, 3.45 В на банку), 40 %',
                                 'vehicle')])
        self.battery(3.7, 60)
        self.assertTrue(wait_for(lambda: self.teleop.status().battery_level == 'ok', 4))
        self.assertIsNone(self.teleop.status().battery_warning)
        self.assertIn('Батарея: заряд відновився: 11.10 В (3S оцінка, 3.70 В на банку), 60 %', self.journal.texts())
        self.battery(3.45, 40)
        self.assertTrue(wait_for(lambda: self.teleop.status().battery_level == 'low', 5))
        self.battery(3.45, 40, stale=True)                  # review S5.3: never a level from old data
        self.assertTrue(wait_for(lambda: self.teleop.status().battery_level is None, 1))
        self.assertTrue(self.teleop.status().battery_warning.endswith('(дані застарілі)'))
        # warnings only: no command to the robot (only MANUAL_CONTROL went out)
        self.assertEqual(self.link.commands, [])
        self.assertEqual(self.journal.of('command'), [])

    def test_a_failing_battery_check_costs_no_control_message(self):
        self.rig()
        def broken(*_a):
            raise ValueError('bad battery data')
        self.teleop.battery.update = broken
        time.sleep(3.0)             # over 1 s one pause of the PC of 75 ms was already more than the 6 %
        self.assertAlmostEqual(self.teleop.status().rate_hz, RATE_HZ, delta=0.06 * RATE_HZ)


class SettingsTest(WatchdogTestCase):
    def test_defaults_ranges_and_tooltips(self):
        from robot.settings import TELEOP_TOOLTIPS, TeleopSettings
        s = TeleopSettings().validate()
        # S12 T2: 40 Hz (was 25): command age p50 -10 ms on starlink-heavy, not worse on any other link
        self.assertEqual((s.control_rate_hz, s.neutral_on_loss_s, s.our_command_window_s), (40.0, 0.5, 2.0))
        self.assertFalse(hasattr(s, 'mode_mismatch_warn'))               # S4.6.2: no mode switch
        self.assertFalse(hasattr(s, 'estop_force_disarm'))               # S4.6.3: every DISARM is forced
        for bad in (dict(control_rate_hz=9), dict(control_rate_hz=51), dict(neutral_on_loss_s=-0.1),
                    dict(our_command_window_s=0.1)):
            with self.assertRaises(ValueError):
                TeleopSettings(**bad).validate()
        self.assertEqual(set(TELEOP_TOOLTIPS), {f.name for f in dataclasses.fields(TeleopSettings)})
        self.assertTrue(all(t.startswith('NEW.') for t in TELEOP_TOOLTIPS.values()))


# --- with fake_robot ------------------------------------------------------------------------------
class FakeRobotTest(WatchdogTestCase):
    def test_drives_fake_robot_and_journal_marks_our_commands(self):
        from robot.journal import Journal
        from robot.link import MavLink
        from robot.settings import LinkSettings, TeleopSettings
        from robot.telemetry import Telemetry
        from robot.teleop import Teleop
        from tests.robot_helpers import start_robot
        robot = start_robot('--prearm-seconds', '0')
        self.addCleanup(robot.stop)
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=robot.port)).start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.status().target is not None, 3))
        telemetry = Telemetry(link)
        journal = Journal(link)
        texts = lambda: [e.text for e in journal.entries()]  # noqa: E731
        self.assertTrue(wait_for(lambda: any(t.startswith('Стан:') for t in texts()), 3))    # its first HEARTBEAT
        robot._set_mode(1, time.perf_counter())                       # HOLD: ARM sets MANUAL first (S4.6.2)
        self.assertTrue(wait_for(lambda: link.status().custom_mode == 1, 3))       # its HEARTBEAT (1 Hz)
        control = StubControl()
        teleop = Teleop(link, telemetry, journal, control, TeleopSettings()).start()
        self.addCleanup(teleop.close)
        control.request('arm')
        self.assertTrue(wait_for(lambda: robot.armed, 3))
        control.set(throttle=0.6, steering=0.0)
        self.assertTrue(wait_for(lambda: robot.speed > 0.3 and robot.manual_x == 600, 3), (robot.speed,))
        control.set(throttle=0.0, steering=0.5)
        self.assertTrue(wait_for(lambda: robot.yaw_rate > 0.1, 3))               # turns right
        self.assertTrue(wait_for(lambda: any(t.startswith('Озброєно') and 'нашою командою' in t for t in texts())
                                 and any('HOLD → MANUAL' in t and 'нашою командою' in t for t in texts()), 3),
                        texts())
        teleop.close()
        self.assertTrue(robot.armed)                                  # close() does not disarm
        journal.close()
        telemetry.close()

    def test_rate_and_jitter_under_cpu_load(self):
        """An OpenCV load thread (the detector's image work releases the GIL): the rate +-10 %, p95 < 1.5 periods."""
        import numpy as np
        import cv2
        from robot.settings import TeleopSettings
        from robot.teleop import Teleop
        link = StubLink()
        stop = threading.Event()

        def detector():
            img = np.random.randint(0, 255, (480, 640, 3), np.uint8)
            while not stop.is_set():
                cv2.GaussianBlur(img, (21, 21), 0)
        worker = threading.Thread(target=detector, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(stop.set)
        teleop = Teleop(link, StubTelemetry(), StubJournal(), StubControl(), TeleopSettings()).start()
        self.addCleanup(teleop.close)
        time.sleep(3.0)
        st = teleop.status()
        stop.set()
        self.assertAlmostEqual(st.rate_hz, RATE_HZ, delta=0.1 * RATE_HZ)
        self.assertLess(st.interval_p95_s, 1.5 / RATE_HZ)

class DisarmIntentSurvivesLossTest(Base):
    """S11 A1: DISARM intent survives link loss; only current switch position matters."""

    def disarms(self):
        m = self.link.mavlink
        return [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (0,)]

    def arms(self):
        m = self.link.mavlink
        return [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (1,)]

    def wait_until_handled(self):
        """Every press so far is handled: the tick that took the last one has ended (a later tick has begun) and the
        command thread has nothing left to send."""
        takes = self.control.takes
        self.assertTrue(wait_for(lambda: self.control.takes >= takes + 2, 3))
        self.assertTrue(wait_for(lambda: self.teleop.status().command_pending is None, 3))

    def test_disarm_retried_after_reconnect_until_confirmed(self):
        # F2: DISARM during LOST timed out and was never retried -> robot stayed armed.
        from robot.link import LinkState
        self.rig()
        m = self.link.mavlink
        self.link.armed = True
        self.control.request('disarm', 'пульт: SF')
        self.assertTrue(wait_for(lambda: self.disarms(), 1))
        # link drops both directions: command times out, robot stays armed
        self.link.state = LinkState.LOST
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [None]  # TIMEOUT
        self.control.request('disarm', 'пульт: SF')   # intent stays (only current position matters)
        time.sleep(0.3)  # cannot be delivered while LOST
        # no automatic ARM, no burst; disarm may have been attempted once but timed out
        # reconnect: robot still reports armed until a DISARM is actually confirmed
        self.link.state = LinkState.CONNECTED
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [m.MAV_RESULT_ACCEPTED]
        self.assertTrue(wait_for(lambda: len(self.disarms()) >= 3, 3), self.link.cmds())
        self.assertIn('DISARM повторюю: робот ще озброєний', self.journal.texts())
        # once confirmed disarmed, no more DISARM spam
        self.link.armed = False
        n = len(self.disarms())
        time.sleep(1.5)
        self.assertLessEqual(len(self.disarms()), n + 1)

    def test_100_toggles_end_disarm_one_disarm_no_burst(self):
        from robot.link import LinkState
        self.rig()
        m = self.link.mavlink
        self.link.armed = True
        # 100 toggles ending on DISARM while link is LOST
        self.link.state = LinkState.LOST
        for i in range(100):
            self.control.request('arm' if i % 2 == 0 else 'disarm', 'pult: SF')
            time.sleep(0.01)
        # toggles happened with a dead link: the stub still records commands, so count only after the final
        # position is set. No ARM command may be sent at any point.
        arms = [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (1,)]
        self.assertEqual(arms, [])
        self.wait_until_handled()          # else the DISARM of press 100 is counted together with the final one
        baseline = len(self.disarms())
        self.control.request('disarm', 'pult: SF')
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [None] * 200
        time.sleep(0.2)
        # a dead link: one attempt is still sent (DISARM is never blocked), but with no blind retries
        self.assertEqual(len(self.disarms()) - baseline, 1, self.link.cmds())
        # reconnect: one DISARM, then rate-limited retries until confirmed, not a burst of 100
        self.link.state = LinkState.CONNECTED
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [m.MAV_RESULT_ACCEPTED] * 50
        self.assertTrue(wait_for(lambda: len(self.disarms()) - baseline >= 1, 3))
        self.link.armed = False
        time.sleep(1.5)
        n = len(self.disarms())
        self.assertLessEqual(n - baseline, 3, self.link.cmds())
        total = len(self.disarms())
        time.sleep(1.0)
        self.assertLessEqual(len(self.disarms()), total + 1)

    def test_100_toggles_end_arm_robot_armed_zero_commands(self):
        from robot.link import LinkState
        self.rig()
        m = self.link.mavlink
        self.link.armed = True
        self.link.state = LinkState.LOST
        for i in range(100):
            self.control.request('disarm' if i % 2 == 0 else 'arm', 'pult: SF')
            time.sleep(0.01)
        # end on ARM
        self.control.request('arm', 'pult: SF')
        time.sleep(0.5)
        cmds = self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM)
        arms = [p for _c, p in cmds if p[:1] == (1,)]
        disarms = [p for _c, p in cmds if p[:1] == (0,)]
        self.assertEqual(arms, [])
        # disarms may have been attempted while disarm-intent was active during toggles, but final position is ARM
        # so no disarm should continue after final ARM
        n = len(disarms)
        self.link.state = LinkState.CONNECTED
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [m.MAV_RESULT_ACCEPTED] * 50
        time.sleep(1.5)
        arms2 = [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (1,)]
        disarms2 = [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (0,)]
        self.assertEqual(arms2, [])
        self.assertEqual(len(disarms2), n)  # no new disarms after final ARM

    def test_disarm_then_arm_during_outage_robot_armed_zero_commands_after(self):
        from robot.link import LinkState
        self.rig()
        m = self.link.mavlink
        self.link.armed = True
        self.link.state = LinkState.LOST
        self.control.request('disarm', 'pult: SF')
        time.sleep(0.1)
        self.control.request('arm', 'pult: SF')
        time.sleep(0.5)
        # the later ARM cancels DISARM intent; robot was armed -> 0 commands total effect
        # (disarm may have been enqueued once before arm cancelled; but ARM must not be sent)
        arms = [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (1,)]
        self.assertEqual(arms, [])
        n = len(self.disarms())
        self.link.state = LinkState.CONNECTED
        self.link.results[m.MAV_CMD_COMPONENT_ARM_DISARM] = [m.MAV_RESULT_ACCEPTED] * 20
        time.sleep(1.5)
        self.assertEqual([p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (1,)], [])
        self.assertEqual(len(self.disarms()), n)

    def test_arm_during_outage_robot_disarmed_no_auto_arm(self):
        from robot.link import LinkState
        self.rig()
        m = self.link.mavlink
        self.link.armed = False
        self.link.state = LinkState.LOST
        self.control.request('arm', 'pult: SF')
        time.sleep(0.5)
        arms = [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (1,)]
        self.assertEqual(arms, [])
        # reconnect: still no ARM until a NEW arm toggle with live link
        self.link.state = LinkState.CONNECTED
        time.sleep(1.0)
        arms = [p for _c, p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1] == (1,)]
        self.assertEqual(arms, [])
        # new ARM toggle while live -> now it can arm
        self.control.request('arm', 'pult: SF')
        self.assertTrue(wait_for(lambda: len([p for _c,p in self.link.cmds(m.MAV_CMD_COMPONENT_ARM_DISARM) if p[:1]==(1,)]) >= 1, 2))
