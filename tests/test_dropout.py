"""S6.8.4: output dropouts while driving by RC override — detection and the cause (pure), link counts, teleop."""
import csv
import os
import tempfile
import time

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_robot_link import wait_for


def params():
    # robot1 after P: RCIN1Scaled on output 1, RCIN3Scaled on output 2, mask, stock RC_FS_TIMEOUT 1.0
    p = sets.stock(SERVO1_FUNCTION=140, SERVO2_FUNCTION=142, SERVO_RC_FS_MSK=5, RC1_DZ=30, RC3_DZ=30)
    return p


def mapping():
    from robot.rc_override import ChannelMap, RcMapping
    return RcMapping('direct', (ChannelMap(3, 'throttle', 1100, 1500, 1900),
                                ChannelMap(1, 'steering', 1100, 1500, 1900)), verified=True, source='user')


def sample(t, sent3=1650, out2=1683, rc3=None, silence=0.05, sent_age=0.02, servo_age=0.05, rc_age=0.05):
    from robot.dropout import Sample
    return Sample(t=t, sent={3: sent3, 1: 1500}, sent_age_s=sent_age,
                  rc_in={3: sent3 if rc3 is None else rc3, 1: 1500}, rc_age_s=rc_age,
                  servo={1: 1500, 2: out2}, servo_age_s=servo_age, link='CONNECTED', rx_silence_s=silence,
                  rtt_s=0.1)


class ClassifyTest(WatchdogTestCase):
    def run_samples(self, samples):
        from robot.dropout import DropoutWatch
        watch = DropoutWatch(mapping(), params())
        events = []
        for s in samples:
            events.extend(watch.update(s))
        return events

    def test_link_gap_then_failsafe_trim(self):
        samples = [sample(0.0), sample(0.1)]
        samples += [sample(0.2 + i * 0.1, silence=0.15 + i * 0.1, servo_age=0.15 + i * 0.1, rc_age=0.15 + i * 0.1)
                    for i in range(12)]                                  # 1.3 s nothing from the robot
        samples += [sample(1.5, out2=1500, silence=0.02), sample(1.6, out2=1500), sample(1.7), sample(1.8)]
        events = self.run_samples(samples)
        drops = [e for e in events if e.kind == 'dropout']
        self.assertEqual(len(drops), 1, events)
        self.assertEqual((drops[0].rc, drops[0].output, drops[0].cause), (3, 2, 'failsafe'))
        self.assertAlmostEqual(drops[0].duration_s, 0.2, places=3)
        self.assertIn('вихід RC3 (вихід 2) упав у нейтраль', drops[0].text)
        self.assertIn('обрив 1430 мс', drops[0].text)          # 0.05 .. 1.48 s
        gaps = [e for e in events if e.kind == 'gap']
        self.assertEqual(len(gaps), 1)                                   # inferred, also when not seen
        self.assertIn('RC_FS_TIMEOUT 1.0 с', gaps[0].text)

    def test_short_gap_is_not_reported(self):
        samples = [sample(0.1 * i, silence=0.05 + (0.1 * i if 3 <= i <= 8 else 0)) for i in range(15)]
        self.assertEqual(self.run_samples(samples), [])

    def test_gap_while_stopped_is_not_reported(self):
        samples = [sample(0.1 * i, sent3=1500, out2=1500, silence=0.1 * i) for i in range(15)]
        samples.append(sample(1.6, sent3=1500, out2=1500, silence=0.02))
        self.assertEqual(self.run_samples(samples), [])

    def test_causes(self):
        cases = {
            'loop': ([sample(0), sample(0.1, out2=1500, sent_age=0.6), sample(0.2)], 'loop', 'наш цикл'),
            'override': ([sample(0), sample(0.1, out2=1500, rc3=1500), sample(0.2)], 'override', 'не дійшов'),
            'rc_dz': ([sample(0), sample(0.1, sent3=1520, out2=1500), sample(0.2)], 'rc_dz', 'RC3_DZ 30'),
            'unknown': ([sample(0), sample(0.1, out2=1500), sample(0.2)], 'unknown', 'причина невідома'),
        }
        for name, (samples, cause, text) in cases.items():
            with self.subTest(name):
                drops = [e for e in self.run_samples(samples) if e.kind == 'dropout']
                self.assertEqual([d.cause for d in drops], [cause])
                self.assertIn(text, drops[0].text)

    def test_latency_at_the_start_is_not_a_dropout(self):
        """The stick just left the centre: the output is still trim for a round trip (bad link ~1 s)."""
        samples = [sample(0.0, sent3=1500, out2=1500)]
        samples += [sample(0.1 * i, out2=1500) for i in range(1, 11)]            # 1 s until the robot follows
        samples += [sample(1.1), sample(1.2)]
        samples += [sample(1.3, sent3=1500, out2=1683), sample(1.4, sent3=1500, out2=1500)]   # stick back
        samples += [sample(1.5 + 0.1 * i, out2=1500) for i in range(5)] + [sample(2.0)]       # and out again
        self.assertEqual(self.run_samples(samples), [])

    def test_stale_telemetry_is_not_a_dropout(self):
        samples = [sample(0), sample(0.1, out2=1500, servo_age=0.8), sample(0.2)]
        self.assertEqual([e for e in self.run_samples(samples) if e.kind == 'dropout'], [])

    def test_output_unknown_to_the_mapping_and_raw_outputs(self):
        from robot.dropout import DropoutWatch
        p = sets.passthrough2()                                          # raw RCIN1 / RCIN3: outputs 1 and 3
        watch = DropoutWatch(mapping(), p)
        self.assertEqual(watch.outputs, {3: [3], 1: [1]})


class LinkCountsTest(WatchdogTestCase):
    def test_recent_counts(self):
        from robot.link import MavLink
        from robot.settings import LinkSettings
        from tests.robot_helpers import start_robot
        robot = start_robot()
        self.addCleanup(robot.stop)
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=robot.port))
        link.start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.status().target is not None, 5))
        from robot.mavlink_v2 import mavlink
        for _ in range(5):
            link.send(mavlink.MAVLink_heartbeat_message(6, 8, 0, 0, 0, 3))
        tx, rx = link.recent_counts(0.1)
        self.assertGreaterEqual(tx, 5)
        self.assertGreater(rx, 0)                  # ATTITUDE at 10 Hz and more
        self.assertEqual(link.recent_counts(0.0), (0, 0))


class TeleopRecordTest(WatchdogTestCase):
    def test_record_has_rc_columns_and_a_dropout_is_journaled(self):
        """fake_robot pass-through (RCIN1Scaled / RCIN3Scaled + mask) that stops taking our overrides for 1.5 s:
        its outputs go to trim (RC failsafe) while we still send; teleop records and journals it."""
        from robot.rc_override import ChannelMap, RcMapping, RcMappingStore
        from tests.test_control_input import ARM, GUID, THR
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        rig = ToolRig(self, '--outputs', 'passthrough', '--param', 'SERVO1_FUNCTION=140', '--param',
                      'SERVO3_FUNCTION=142', '--param', 'SERVO_RC_FS_MSK=5')
        robot = rig.robot
        key = 'sysid1-{:016x}'.format(0xFA4E0000 + robot.port)          # fake_robot's AUTOPILOT_VERSION uid
        RcMappingStore(rig.folder).save(key, RcMapping('tank', (ChannelMap(1, 'left', 1100, 1500, 1900),
                                                                ChannelMap(3, 'right', 1100, 1500, 1900)),
                                                       verified=True, source='user'))
        record = os.path.join(rig.folder, 'run.csv')
        journal = os.path.join(rig.folder, 'journal.jsonl')
        keys = ScriptedKeys([])
        thread, result = rig.run(keys, '--record', record, '--journal', journal, '--no-tailscale')
        self.assertTrue(wait_for(lambda: 'RC override' in rig.text(), 10), rig.text())
        rig.fake.set_axis(GUID, ARM, 1.0)                               # SF: software ARM
        self.assertTrue(wait_for(lambda: 'програмний ARM' in rig.text(), 5), rig.text())
        rig.fake.set_axis(GUID, THR, 0.5)
        self.assertTrue(wait_for(lambda: robot.servo_out[1] > 1600, 5), rig.text())
        self.assertTrue(wait_for(lambda: robot.intervals.get('RC_CHANNELS') is not None, 3))   # monitor on
        original = robot._override
        robot._override = lambda msg, now: None                            # the uplink is gone for 1.5 s
        time.sleep(1.5)
        robot._override = original
        self.assertTrue(wait_for(lambda: 'упав у нейтраль' in open(journal, encoding='utf-8').read(), 3),
                        rig.text())
        rig.fake.set_axis(GUID, THR, 0.0)
        keys.script.append((0.0, 'q'))
        thread.join(15)
        self.assertEqual(result.get('code'), 0, rig.text())
        with open(record, encoding='utf-8') as f:
            rows = list(csv.DictReader(f))
        for column in ('rc_sent', 'rc_in', 'servo_out', 'rtt_ms', 'silence_ms', 'tx_100ms', 'rx_100ms', 'dropout'):
            self.assertIn(column, rows[0])
        self.assertTrue(any(r['servo_out'] and r['rc_sent'] for r in rows), rows[-3:])
        self.assertTrue(any(r['dropout'] for r in rows))
        self.assertIsNone(robot.intervals.get('RC_CHANNELS'))                 # restored at the end


class TeleopSameRobotTest(WatchdogTestCase):
    def test_the_same_board_ends_the_reconfirm_at_once(self):
        """S6.8.4: after LOST -> CONNECTED teleop sends trim until the robot is confirmed; the same board uid is
        enough (measured on SITL: 1.6-7.5 s of our own trim per reconnect while the parameters were read)."""
        from robot.rc_override import RcMappingStore
        from tests.test_rc_override import config_for
        from tests.test_stand_check import direct_mapping
        from tests.test_teleop_tool import ToolRig
        from tools import teleop
        rig = ToolRig(self)
        folder = rig.folder
        config = config_for(sets.scaled2(mask=5))
        RcMappingStore(folder).save(config.key, direct_mapping())
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--no-tailscale')), write=rig.write,
                                 joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        tool._on_vehicle_config(config)
        tool.teleop.reconfirm()
        self.assertTrue(tool.teleop._reconfirm)
        tool._on_same_robot('sysid1-other')                       # not the robot we know: still waiting
        self.assertTrue(tool.teleop._reconfirm)
        tool._on_same_robot(config.key)
        self.assertFalse(tool.teleop._reconfirm)
        self.assertIn('той самий робот', rig.text())
