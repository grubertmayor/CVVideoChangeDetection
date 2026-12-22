"""S6.9.3: another GCS on the same robot (robot1 2026-12-12: sysid 255 compid 1 — our sysid — on the bridge port) and
the 121 ms «вихід RC1 упав у нейтраль: вхід 1532 ≠ надіслано 1518» false alarm."""
import time

from tests import WatchdogTestCase
from tests.test_link_sources import Injector, free_udp_port
from tools.mavlink_v2 import mavlink


class ForeignControlTest(WatchdogTestCase):
    def test_another_program_sending_commands_is_journaled_once_per_kind(self):
        from robot.journal import Journal
        from robot.link import MavLink
        from robot.settings import LinkSettings
        port = free_udp_port()
        link = MavLink(LinkSettings(transport='udp_listen', host='127.0.0.1', port=port))
        events = []
        link.subscribe('foreign_control', lambda *a: events.append(a))
        journal = Journal(link)
        self.addCleanup(journal.close)
        link.start()
        self.addCleanup(link.close)
        inject = Injector(port)
        self.addCleanup(inject.close)
        hb = mavlink.MAVLink_heartbeat_message(mavlink.MAV_TYPE_GROUND_ROVER, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA,
                                               0, 0, 4, 3)
        override = mavlink.MAVLink_rc_channels_override_message(1, 1, 1600, *([65535] * 7), *([0] * 10))
        manual = mavlink.MAVLink_manual_control_message(1, 0, 0, 500, 0, 0)
        arm = mavlink.MAVLink_command_long_message(1, 1, mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 1, 0, 0, 0, 0, 0, 0)
        other_vehicle = mavlink.MAVLink_rc_channels_override_message(2, 1, 1900, *([65535] * 7), *([0] * 10))
        request = mavlink.MAVLink_command_long_message(1, 1, mavlink.MAV_CMD_REQUEST_MESSAGE, 0, 33, 0, 0, 0, 0, 0, 0)
        for i in range(3):
            inject.send(hb, 1, 1, seq=i)                                  # the robot
            inject.send(override, 255, 1, seq=3 * i)                      # the other program, our sysid
            inject.send(manual, 255, 1, seq=3 * i + 1, corrupt=True)      # a bad CRC: kind from the header
            inject.send(arm, 255, 1, seq=3 * i + 2)
            inject.send(override, 255, 25, seq=i)                         # our own ids: cannot be told apart
            inject.send(request, 255, 1, seq=100 + i)                     # not control
            inject.send(other_vehicle, 255, 1, seq=110 + i)               # for vehicle 2, not us
            inject.send(override, 37, 201, seq=i, corrupt=True)           # garbage header: never heard, not reported
            time.sleep(0.05)
        deadline = time.perf_counter() + 2
        while len(events) < 3 and time.perf_counter() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        self.assertEqual(sorted(e[2] for e in events),
                         ['COMMAND_LONG ARM/DISARM', 'MANUAL_CONTROL', 'RC_CHANNELS_OVERRIDE'])
        self.assertTrue(all(e[:2] == (255, 1) for e in events))
        texts = [e.text for e in journal.entries() if 'теж керує роботом' in e.text]
        self.assertEqual(len(texts), 3, texts)
        self.assertIn('Інша програма (sysid 255 compid 1 — той самий sysid, що й у нас) теж керує роботом', texts[0])
        self.assertIn('її команди можуть перекривати наші', texts[0])


class Robot1DropoutTest(WatchdogTestCase):
    def test_stick_back_to_centre_is_rc_dz_not_override(self):
        """robot1.csv t = 121.661 .. 122.014 (tank guess, RC1 scaled with RC1_DZ 30): RC_CHANNELS lags our send by one
        10 Hz sample; 1518 is inside the dead zone, so the scaled output is trim."""
        from robot.dropout import DropoutWatch, Sample
        from robot.rc_override import ChannelMap, RcMapping
        from tests import robot_param_sets as sets
        params = sets.stock(SERVO1_FUNCTION=140, SERVO2_FUNCTION=142, RC1_DZ=30, RC3_DZ=30)
        mapping = RcMapping('direct', (ChannelMap(3, 'throttle'), ChannelMap(1, 'steering')), verified=True)
        rows = [  # t, sent, rc_in, servo (out1 = RC1, out2 = RC3), servo age
            (121.413, 1665, 1697, 1725, 0.060), (121.464, 1608, 1664, 1681, 0.038), (121.561, 1581, 1664, 1583, 0.010),
            (121.661, 1532, 1581, 1568, 0.048), (121.716, 1532, 1581, 1568, 0.048), (121.814, 1518, 1532, 1502, 0.089),
            (121.861, 1518, 1532, 1502, 0.089), (121.910, 1518, 1532, 1502, 0.089), (122.014, 1500, 1507, 1500, 0.028)]
        watch = DropoutWatch(mapping, params)
        events = []
        for t, sent, rc_in, out, age in rows:
            events += watch.update(Sample(t=t, sent={1: sent, 3: sent}, sent_age_s=0.02, rc_in={1: rc_in, 3: rc_in},
                                          rc_age_s=age, servo={1: out, 2: out}, servo_age_s=age, link='CONNECTED',
                                          rx_silence_s=0.03, rtt_s=0.047))
        drops = [e for e in events if e.kind == 'dropout']
        self.assertEqual(sorted(d.cause for d in drops), ['rc_dz', 'rc_dz'], [d.text for d in drops])
        self.assertIn('у мертвій зоні RC1_DZ 30', [d.text for d in drops if d.rc == 1][0])

    def test_input_from_an_earlier_send_is_ours(self):
        from robot.dropout import DropoutWatch, Sample
        from tests.test_dropout import mapping, params
        watch = DropoutWatch(mapping(), params())

        def s(t, sent3, rc3, out2):
            return Sample(t=t, sent={3: sent3, 1: 1500}, sent_age_s=0.02, rc_in={3: rc3, 1: 1500}, rc_age_s=0.1,
                          servo={1: 1500, 2: out2}, servo_age_s=0.05, link='CONNECTED', rx_silence_s=0.03, rtt_s=0.05)
        events = []
        for sample in (s(0.0, 1700, 1700, 1740), s(0.1, 1650, 1700, 1683), s(0.2, 1650, 1700, 1500), s(0.3, 1650, 1650, 1683)):
            events += watch.update(sample)
        self.assertEqual([e.cause for e in events if e.kind == 'dropout'], ['unknown'])   # 1700 was ours: not override

    def test_foreign_input_inside_our_dead_zone_is_still_override(self):
        from robot.dropout import DropoutWatch, Sample
        from tests.test_dropout import mapping, params
        watch = DropoutWatch(mapping(), params())

        def s(t, sent3, rc3, out2):
            return Sample(t=t, sent={3: sent3, 1: 1500}, sent_age_s=0.02, rc_in={3: rc3, 1: 1500}, rc_age_s=0.05,
                          servo={1: 1500, 2: out2}, servo_age_s=0.05, link='CONNECTED', rx_silence_s=0.03, rtt_s=0.05)
        events = []
        for sample in (s(0.0, 1700, 1700, 1740), s(0.1, 1515, 1900, 1500), s(0.2, 1700, 1700, 1740)):
            events += watch.update(sample)
        self.assertEqual([e.cause for e in events if e.kind == 'dropout'], ['override'])
