"""S6.7.1: robot.vehicle_config — read the robot's parameters on connect, classify its motor outputs."""
import tempfile
import threading
import time
import types

from tests import WatchdogTestCase
from tests import robot_param_sets as sets


class ClassifyTest(WatchdogTestCase):
    def setUp(self):
        from robot import vehicle_config as vc
        self.vc = vc

    def test_each_kind_of_robot(self):
        vc = self.vc
        cases = {
            'classic skid': (sets.classic_skid(), vc.MANUAL_CONTROL, (), ((1, 'ThrottleLeft'), (3, 'ThrottleRight'))),
            'classic steer': (sets.classic_steer(), vc.MANUAL_CONTROL, (), ((1, 'GroundSteering'), (3, 'Throttle'))),
            'pass-through 2': (sets.passthrough2(), vc.RC_OVERRIDE, (1, 3), ()),
            'pass-through 4': (sets.passthrough4(), vc.RC_OVERRIDE, (1, 3, 5, 6), ()),
            'scaled': (sets.scaled2(), vc.RC_OVERRIDE, (1, 3), ()),
            'scaled + mask': (sets.scaled2(mask=5), vc.RC_OVERRIDE, (1, 3), ()),
            'RCPassThru': (sets.rcpassthru(), vc.RC_OVERRIDE, (1, 3), ()),
            'mixed': (sets.mixed(), vc.MANUAL_CONTROL, (5,), ((1, 'ThrottleLeft'), (3, 'ThrottleRight'))),
            'nothing': (sets.nothing(), vc.UNKNOWN, (), ()),
            'needs arm': (sets.needs_arm(), vc.RC_OVERRIDE, (1, 3), ()),
        }
        for name, (params, method, rc, motors) in cases.items():
            with self.subTest(name):
                out = vc.classify(params)
                self.assertEqual(out.method, method)
                self.assertEqual(out.rc_channels, rc)
                self.assertEqual(out.motors, motors)
                self.assertTrue(out.complete and out.readable)
        scaled = vc.classify(sets.scaled2()).passthrough
        self.assertEqual([(p.output, p.rc, p.scaled) for p in scaled], [(1, 1, True), (3, 3, True)])
        raw = vc.classify(sets.rcpassthru()).passthrough
        self.assertEqual([(p.output, p.rc, p.scaled, p.function) for p in raw], [(1, 1, False, 1), (3, 3, False, 1)])

    def test_robot1_file(self):
        vc = self.vc
        params = vc.load_param_file(sets.ROBOT1_PARAM)
        self.assertEqual(params['SERVO2_FUNCTION'], 53)
        self.assertEqual(params['RC_OVERRIDE_TIME'], 3.0)
        out = vc.classify(params)
        self.assertEqual(out.method, vc.RC_OVERRIDE)
        self.assertEqual([(p.output, p.rc, p.scaled) for p in out.passthrough],
                         [(1, 1, False), (2, 3, False), (3, 5, False), (4, 6, False)])
        self.assertEqual(vc.summary_text('ArduRover 4.7.3', out),
                         'Робот: ArduRover 4.7.3; мотори: прохідні канали RC1 (вихід 1), RC3 (вихід 2), RC5 (вихід 3), '
                         'RC6 (вихід 4); спосіб керування: RC override')

    def test_partial_and_unreadable(self):
        vc = self.vc
        params = sets.passthrough2()
        del params['SERVO3_FUNCTION'], params['SERVO7_FUNCTION']
        out = vc.classify(params)
        self.assertEqual((out.method, out.rc_channels, out.complete), (vc.RC_OVERRIDE, (1,), False))
        self.assertIn('прочитано 14 з 16', out.reason)
        self.assertIn('прочитано 14 з 16', vc.summary_text('ArduRover 4.7.3', out))
        none = vc.classify({}, readable=False)
        self.assertEqual((none.method, none.readable), (vc.MANUAL_CONTROL, False))
        self.assertIn('параметри не читаються', vc.summary_text('Generic', none))
        self.assertEqual(vc.classify({}).method, vc.UNKNOWN)          # readable, but nothing read: no guess

    def test_mixed_summary_lists_auxiliary(self):
        vc = self.vc
        text = vc.summary_text('ArduRover 4.7.3', vc.classify(sets.mixed()))
        self.assertIn('мотори: ThrottleLeft (вихід 1), ThrottleRight (вихід 3)', text)
        self.assertIn('додаткові прохідні канали: RC5 (вихід 5)', text)
        self.assertIn('MANUAL_CONTROL', text)

    def test_prearm_hints(self):
        vc = self.vc
        self.assertIn('Accel Calibration', vc.prearm_hint('Arm: 3D Accel calibration needed'))
        self.assertIn('BATT_CURR_PIN', vc.prearm_hint('Arm: Battery 1 unhealthy'))
        self.assertIn('RC override', vc.prearm_hint('PreArm: no motor, sail or scripting outputs defined'))
        self.assertIn('RC_FS_TIMEOUT', vc.prearm_hint('PreArm: Radio failsafe on'))
        self.assertIsNone(vc.prearm_hint('EKF3 IMU0 is using GPS'))
        self.assertIsNone(vc.prearm_hint('Arm: something new'))

    def test_firmware_text(self):
        from robot.mavlink_v2 import mavlink
        vc = self.vc
        self.assertEqual(vc.firmware_text('ArduPilot', mavlink.MAV_TYPE_GROUND_ROVER, (4 << 24) | (7 << 16) | (3 << 8)),
                         'ArduRover 4.7.3')
        self.assertEqual(vc.firmware_text('Generic', mavlink.MAV_TYPE_GROUND_ROVER, None), 'Generic')


class ParamLink:
    """A stub MavLink that answers PARAM_REQUEST_READ from `params` (unknown names: PARAM_ERROR), may drop
    the first request of some names, and counts the requests in flight."""

    def __init__(self, params, drop_first=(), silent=False, answers_version=True, generic=False):
        from robot import profiles
        from robot.link import Identity, LinkState
        from robot.mavlink_v2 import mavlink
        self.mavlink = mavlink
        self.params = params
        self.drop = set(drop_first)
        self.silent = silent
        self.answers_version = answers_version
        self.uid = 0xABCDEF                     # the board uid AUTOPILOT_VERSION reports
        self.state = LinkState.CONNECTED
        self.target = (Identity(1, 1, mavlink.MAV_AUTOPILOT_GENERIC, mavlink.MAV_TYPE_GROUND_ROVER, 2, profiles.GENERIC)
                       if generic else Identity(1, 1, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                                mavlink.MAV_TYPE_GROUND_ROVER, 2, profiles.ARDUPILOT_ROVER))
        self.listeners = {}
        self.requests = []
        self.max_inflight = 0
        self._pending = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._answer, daemon=True)
        self._stop = threading.Event()
        self._thread.start()

    def close(self):
        self._stop.set()

    def subscribe(self, event, fn):
        self.listeners.setdefault(event, []).append(fn)

        def unsubscribe():
            self.listeners[event] = [f for f in self.listeners[event] if f is not fn]
        return unsubscribe

    def emit(self, event, *args):
        for fn in list(self.listeners.get(event, [])):
            fn(*args)

    def target_ids(self):
        return 1, 1

    def status(self):
        return types.SimpleNamespace(target=self.target, address='tcp 127.0.0.1:5762', state=self.state)

    def command(self, cmd, *params, timeout=None, attempts=None, target=None):
        if cmd == self.mavlink.MAV_CMD_REQUEST_MESSAGE and self.answers_version:
            msg = self.mavlink.MAVLink_autopilot_version_message(
                capabilities=0, flight_sw_version=(4 << 24) | (7 << 16) | (3 << 8), middleware_sw_version=0,
                os_sw_version=0, board_version=0, flight_custom_version=b'\0' * 8,
                middleware_custom_version=b'\0' * 8, os_custom_version=b'\0' * 8, vendor_id=0, product_id=0,
                uid=self.uid)
            self.emit('message', msg, time.perf_counter())
            return types.SimpleNamespace(command=cmd, result=0)
        from robot.link import CommandTimeout
        raise CommandTimeout('stub')

    def send(self, msg):
        if msg.get_type() != 'PARAM_REQUEST_READ':
            return True
        name = msg.param_id if isinstance(msg.param_id, str) else msg.param_id.decode()
        with self._lock:
            self.requests.append(name)
            self._pending.append((time.perf_counter() + 0.01, name))
            self.max_inflight = max(self.max_inflight, len(self._pending))
        return True

    def _answer(self):
        while not self._stop.is_set():
            with self._lock:
                due = [p for p in self._pending if p[0] <= time.perf_counter()]
                self._pending = [p for p in self._pending if p not in due]
            for _t, name in due:
                if self.silent:
                    continue
                if name in self.drop:
                    self.drop.discard(name)
                    continue
                if name in self.params:
                    msg = self.mavlink.MAVLink_param_value_message(name.encode(), float(self.params[name]), 9, 900, -1)
                else:
                    msg = self.mavlink.MAVLink_param_error_message(1, 1, name.encode(), -1, 1)
                self.emit('message', msg, time.perf_counter())
            time.sleep(0.003)


class ReaderTest(WatchdogTestCase):
    def test_reads_with_window_retries_and_unknown_names(self):
        from robot import vehicle_config as vc
        link = ParamLink(sets.passthrough2(), drop_first=('SERVO3_FUNCTION', 'RC1_MIN'))
        self.addCleanup(link.close)
        reader = vc.ParamReader(link, window=4, timeout_s=0.2)
        values, failed = reader.read(['SERVO1_FUNCTION', 'SERVO3_FUNCTION', 'RC1_MIN', 'SYSID_MYGCS', 'FS_ACTION'])
        reader.close()
        self.assertEqual(values, {'SERVO1_FUNCTION': 51.0, 'SERVO3_FUNCTION': 53.0, 'RC1_MIN': 1100.0,
                                  'FS_ACTION': 2.0})
        self.assertEqual(failed, {'SYSID_MYGCS': 'не існує'})
        self.assertLessEqual(link.max_inflight, 4)
        self.assertEqual(link.requests.count('SERVO3_FUNCTION'), 2)      # retried once after the lost reply

    def test_silent_target_gives_up(self):
        from robot import vehicle_config as vc
        link = ParamLink({}, silent=True)
        self.addCleanup(link.close)
        t0 = time.perf_counter()
        values, failed = vc.ParamReader(link, timeout_s=0.1, attempts=2).read(vc.PROBE_PARAMS)
        self.assertEqual(values, {})
        self.assertEqual(set(failed.values()), {'немає відповіді'})
        self.assertLess(time.perf_counter() - t0, 1.0)


class WatchTest(WatchdogTestCase):
    def _watch(self, link, directory):
        from robot import vehicle_config as vc
        from tests.test_teleop import StubJournal
        journal = StubJournal()
        cache = vc.ConfigCache(directory)
        factory = lambda lk: vc.ParamReader(lk, timeout_s=0.15, attempts=2)     # noqa: E731
        watch = vc.VehicleConfigWatch(link, journal, cache=cache, reader_factory=factory)
        got = []
        watch.subscribe(got.append)
        watch.start()
        self.addCleanup(watch.close)
        return watch, journal, got

    def _wait(self, got, n, timeout=10):
        deadline = time.perf_counter() + timeout
        while len(got) < n and time.perf_counter() < deadline:
            time.sleep(0.02)
        self.assertGreaterEqual(len(got), n)

    def test_connect_cache_and_reboot(self):
        from robot import vehicle_config as vc
        from robot.link import LinkState
        directory = tempfile.mkdtemp()
        link = ParamLink(vc.load_param_file(sets.ROBOT1_PARAM))
        self.addCleanup(link.close)
        watch, journal, got = self._watch(link, directory)
        self._wait(got, 1)
        config = got[0]
        self.assertEqual(config.outputs.method, vc.RC_OVERRIDE)
        self.assertEqual(config.key, 'sysid1-0000000000abcdef')
        self.assertEqual(config.firmware, 'ArduRover 4.7.3')
        self.assertFalse(config.from_cache)
        self.assertIn('SYSID_MYGCS', config.missing)             # not in 4.7.3: skipped, not an error
        self.assertEqual(config.params['RC_OVERRIDE_TIME'], 3.0)
        summaries = [t for t in journal.texts() if t.startswith('Робот:')]
        self.assertEqual(len(summaries), 1)
        self.assertIn('RC override', summaries[0])
        n_full = len(link.requests)
        # a reconnect: the cache plus the key parameters only, no second summary
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        self._wait(got, 2)
        self.assertTrue(got[1].from_cache)
        reread = link.requests[n_full:]
        self.assertTrue(set(reread) <= set(vc.PROBE_PARAMS + vc.KEY_PARAMS), reread)
        self.assertEqual(len([t for t in journal.texts() if t.startswith('Робот:')]), 1)
        # a reboot reads everything again
        n_before = len(link.requests)
        watch._request('reboot')
        self._wait(got, 3)
        self.assertFalse(got[2].from_cache)
        self.assertIn('RC6_MAX', link.requests[n_before:])

    def test_unreadable_uid_after_a_reconnect_keeps_the_remembered_key(self):
        # S6.9.1 (was: the address key): no AUTOPILOT_VERSION after a reconnect keeps the uid remembered for this
        # address; other parameters are still read again (their change re-reads everything), and teleop's
        # MappingGuard blocks a changed method or mapping until the operator confirms
        from robot import vehicle_config as vc
        from robot.link import LinkState
        link = ParamLink(sets.passthrough2())
        self.addCleanup(link.close)
        _watch, _journal, got = self._watch(link, tempfile.mkdtemp())
        self._wait(got, 1)
        self.assertEqual((got[0].key, got[0].firmware), ('sysid1-0000000000abcdef', 'ArduRover 4.7.3'))
        link.answers_version = False                 # maybe another robot on the same address, no AUTOPILOT_VERSION
        link.params = sets.classic_skid()
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        self._wait(got, 2)
        self.assertEqual((got[1].key, got[1].firmware), ('sysid1-0000000000abcdef', 'ArduRover'))
        self.assertFalse(got[1].from_cache)
        self.assertEqual(got[1].outputs.method, vc.MANUAL_CONTROL)
        self.assertIn('SERVO1_FUNCTION', got[1].identity_doubt)      # its parameters differ: maybe another robot

    def test_same_board_after_a_reconnect_is_known_before_the_parameters(self):
        """S6.8.4: the board uid (one AUTOPILOT_VERSION) tells the same robot is back; teleop goes on at once
        instead of sending trim for the seconds a parameter read takes on a weak link."""
        from robot.link import LinkState
        link = ParamLink(sets.passthrough2())
        self.addCleanup(link.close)
        watch, _journal, got = self._watch(link, tempfile.mkdtemp())
        same = []
        watch.on_same_robot(same.append)
        self._wait(got, 1)
        link.silent = True                                   # parameters do not come back for now
        t0 = time.perf_counter()
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        deadline = t0 + 2
        while not same and time.perf_counter() < deadline:
            time.sleep(0.01)
        self.assertEqual(same, [got[0].key])
        self.assertLess(time.perf_counter() - t0, 0.5)
        link.silent = False                                  # the full refresh still runs and publishes later
        self._wait(got, 2)
        n = len(got)
        link.answers_version = False                         # another robot: no uid -> never "the same"
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        self._wait(got, n + 1)
        self.assertEqual(same, [got[0].key])

    def test_same_board_with_silent_parameters_keeps_its_configuration(self):
        """S7 C3 (2026-12-15, bucefal2): after a reconnect the same uid came back but PARAM_VALUE did not; the
        configuration became «мотори: не знайдено», teleop stopped sending and the robot disarmed 2 s later.
        The same board keeps its configuration (and the link-loss audit) until the parameters are read."""
        from robot import vehicle_config as vc
        from robot.link import LinkState
        link = ParamLink(sets.passthrough2())
        self.addCleanup(link.close)
        old, vc.RETRY_S = vc.RETRY_S, 0.3
        self.addCleanup(setattr, vc, 'RETRY_S', old)
        reread, vc.REREAD_AFTER_S = vc.REREAD_AFTER_S, 0.0     # S12 R2: the delayed re-read is tested elsewhere
        self.addCleanup(setattr, vc, 'REREAD_AFTER_S', reread)
        watch, journal, got = self._watch(link, tempfile.mkdtemp())
        self._wait(got, 1)
        first = got[0]
        self.assertNotEqual(first.outputs.method, vc.UNKNOWN)
        link.silent = True
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        time.sleep(1.5)                                       # the probe times out, retries too
        self.assertEqual([c.outputs.method for c in got[1:]], [])
        self.assertIs(watch.config(), first)
        texts = ' '.join(journal.texts())
        self.assertNotIn('не знайдено', texts)
        self.assertNotIn('поведінка невідома', texts)
        self.assertIn('лишаю попередні', texts)
        link.silent = False                                   # the refresh still comes once the link answers
        self._wait(got, 2)
        self.assertEqual(got[-1].outputs.method, first.outputs.method)

    def test_changed_key_parameter_reads_everything(self):
        from robot import vehicle_config as vc
        from robot.link import LinkState
        directory = tempfile.mkdtemp()
        link = ParamLink(sets.passthrough2())
        self.addCleanup(link.close)
        _watch, _journal, got = self._watch(link, directory)
        self._wait(got, 1)
        link.params['SERVO1_FUNCTION'] = 73
        link.params['SERVO3_FUNCTION'] = 74
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        self._wait(got, 2)
        self.assertFalse(got[1].from_cache)
        self.assertEqual(got[1].outputs.method, vc.MANUAL_CONTROL)

    def test_unreadable_target_and_prearm_hints(self):
        # Generic / PX4: a short probe, then manual_control per the contract
        from robot import vehicle_config as vc
        link = ParamLink({}, silent=True, answers_version=False, generic=True)
        self.addCleanup(link.close)
        t0 = time.perf_counter()
        _watch, journal, got = self._watch(link, tempfile.mkdtemp())
        self._wait(got, 1)
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertEqual((got[0].outputs.method, got[0].outputs.readable), (vc.MANUAL_CONTROL, False))
        self.assertEqual(got[0].key, 'sysid1-tcp 127.0.0.1:5762')          # no board uid: the address
        link.emit('statustext', 2, 'Arm: 3D Accel calibration needed', (1, 1))
        link.emit('statustext', 2, 'Arm: 3D Accel calibration needed', (1, 1))
        hints = [t for t in journal.texts() if 'Accel Calibration' in t]
        self.assertEqual(len(hints), 1)                                    # once per session


class PartialReadTest(WatchdogTestCase):
    def test_partial_read_rereads_missing_then_marks_partial(self):
        # S11 A4: missing params are re-read; if still missing, config stays partial (not "all read").
        from robot import vehicle_config as vc
        params = sets.passthrough2()
        # SERVO3_FUNCTION dropped once: first full read misses it (attempts=1), re-read gets it.
        link = ParamLink(params, drop_first=('SERVO3_FUNCTION',))
        self.addCleanup(link.close)
        watch = vc.VehicleConfigWatch(link, None, cache=vc.ConfigCache(tempfile.mkdtemp()),
                                      reader_factory=lambda lk: vc.ParamReader(lk, timeout_s=0.1, attempts=1))
        got = []
        watch.subscribe(got.append)
        watch.start(); self.addCleanup(watch.close)
        deadline = time.perf_counter() + 5
        while not got and time.perf_counter() < deadline:
            time.sleep(0.02)
        self.assertTrue(got, 'no config published')
        cfg = got[-1]
        self.assertNotIn('SERVO3_FUNCTION', cfg.missing, (cfg.missing, cfg.outputs.reason))
        self.assertTrue(cfg.outputs.complete)

    def test_still_missing_after_reread_is_partial(self):
        # S11 A4: if a param never answers, config is published as partial (missing named), not "complete".
        from robot import vehicle_config as vc
        params = sets.passthrough2()
        link = ParamLink(params)
        # never answer SERVO3_FUNCTION
        orig = link._answer
        def answer():
            while not link._stop.is_set():
                with link._lock:
                    due = [p for p in link._pending if p[0] <= time.perf_counter()]
                    link._pending = [p for p in link._pending if p not in due]
                for _t, name in due:
                    if link.silent or name == 'SERVO3_FUNCTION':
                        continue
                    if name in link.drop:
                        link.drop.discard(name); continue
                    if name in link.params:
                        msg = link.mavlink.MAVLink_param_value_message(name.encode(), float(link.params[name]), 9, 900, -1)
                    else:
                        msg = link.mavlink.MAVLink_param_error_message(1, 1, name.encode(), -1, 1)
                    link.emit('message', msg, time.perf_counter())
                time.sleep(0.003)
        link._stop.set(); link._thread.join(1)
        link._stop.clear(); link._thread = threading.Thread(target=answer, daemon=True); link._thread.start()
        self.addCleanup(link.close)
        watch = vc.VehicleConfigWatch(link, None, cache=vc.ConfigCache(tempfile.mkdtemp()),
                                      reader_factory=lambda lk: vc.ParamReader(lk, timeout_s=0.1, attempts=1))
        got = []
        watch.subscribe(got.append)
        watch.start(); self.addCleanup(watch.close)
        deadline = time.perf_counter() + 6
        while not got and time.perf_counter() < deadline:
            time.sleep(0.02)
        self.assertTrue(got, 'no config published')
        cfg = got[-1]
        self.assertIn('SERVO3_FUNCTION', cfg.missing)
        self.assertFalse(cfg.outputs.complete)
        self.assertTrue(getattr(cfg, 'partial', False) or cfg.missing)


class SilentArduPilotTest(WatchdogTestCase):
    def test_no_guess_and_a_retry(self):
        # ArduPilot that does not answer (a weak link): unknown, never manual_control; asked again later
        from robot import vehicle_config as vc
        link = ParamLink(sets.passthrough2(), silent=True)
        self.addCleanup(link.close)
        watch = vc.VehicleConfigWatch(link, None, cache=vc.ConfigCache(tempfile.mkdtemp()),
                                      reader_factory=lambda lk: vc.ParamReader(lk, timeout_s=0.1, attempts=1))
        got = []
        watch.subscribe(got.append)
        old, vc.RETRY_S = vc.RETRY_S, 0.3
        self.addCleanup(setattr, vc, 'RETRY_S', old)
        watch.start()
        self.addCleanup(watch.close)
        deadline = time.perf_counter() + 5
        while not got and time.perf_counter() < deadline:
            time.sleep(0.02)
        self.assertEqual(got[0].outputs.method, vc.UNKNOWN)
        link.silent = False
        while (len(got) < 2 or got[-1].outputs.method != vc.RC_OVERRIDE) and time.perf_counter() < deadline + 5:
            time.sleep(0.02)
        self.assertEqual(got[-1].outputs.method, vc.RC_OVERRIDE)


class TeleopToolConfigTest(WatchdogTestCase):
    def test_teleop_journals_the_robot_summary(self):
        # fake_robot (Generic) has no parameters: manual_control per the contract, said once in the journal
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        from tests.test_robot_link import wait_for
        rig = ToolRig(self)
        keys = ScriptedKeys([])
        thread, result = rig.run(keys)
        self.assertTrue(wait_for(lambda: 'Робот: Generic; параметри не читаються; спосіб керування: MANUAL_CONTROL'
                                 in rig.text(), 15), rig.text())
        keys.script.append((0.0, 'q'))
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get('code'), 0, rig.text())
