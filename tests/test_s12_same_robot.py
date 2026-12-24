"""S12 B2: after a reconnect to the same address the robot is driven at once; the board is checked in the background.

A different board uid on that address drops control (neutral, a new ARM after its configuration is read); a UDP
packet from a new source address is checked quickly (the board request repeats every 0.3-0.5 s)."""
import socket
import tempfile
import threading
import time
import types

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.robot_helpers import start_robot
from tests.test_robot_link import wait_for
from tests.test_vehicle_config import ParamLink
from robot import profiles
from robot.link import Identity, LinkState, mavlink


def status(address='tcp 127.0.0.1:5762', sysid=1, mav_type=mavlink.MAV_TYPE_GROUND_ROVER,
           autopilot=mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, replacement=''):
    target = Identity(sysid, 1, autopilot, mav_type, 2, profiles.ARDUPILOT_ROVER, replacement_source=replacement)
    return types.SimpleNamespace(target=target, address=address, transport=address.split()[0])


class ToolSessionTests(WatchdogTestCase):
    def tool(self):
        from robot.rc_override import RcMappingStore
        from tests.test_rc_override import config_for
        from tests.test_stand_check import direct_mapping
        from tests.test_teleop_tool import ToolRig
        from tools import teleop
        rig = ToolRig(self)
        config = config_for(sets.scaled2(mask=5))
        RcMappingStore(rig.folder).save(config.key, direct_mapping())
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--no-tailscale')), write=rig.write,
                                 joystick_factory=lambda: rig.fake)
        self.addCleanup(tool.link.close)
        tool._on_link_state(LinkState.DISCONNECTED, LinkState.CONNECTED, status())
        tool._on_vehicle_config(config)
        self.assertFalse(tool.teleop._reconfirm)
        tool._on_link_state(LinkState.CONNECTED, LinkState.LOST, status())
        return tool, config

    def test_same_address_and_robot_drive_on_with_the_first_packet(self):
        tool, _config = self.tool()
        suspended = []
        tool.teleop.aux.suspend = lambda: suspended.append(True)
        tool._on_link_state(LinkState.LOST, LinkState.CONNECTED, status())
        self.assertFalse(tool.teleop._reconfirm)            # no trim, no ARM block
        self.assertEqual(suspended, [])                      # the user functions go on with the sticks
        self.assertIsNone(tool.teleop._arm_block_reason(types.SimpleNamespace(
            connected=True, reverse_pending=False, throttle=0.0, steering=0.0, throttle_blocked=None,
            steering_blocked=None), LinkState.CONNECTED))

    def test_anything_else_confirms_the_robot_first(self):
        cases = {'another sysid': status(sysid=2), 'another address': status(address='tcp 127.0.0.1:5763'),
                 'another vehicle type': status(mav_type=mavlink.MAV_TYPE_SURFACE_BOAT),
                 'another autopilot': status(autopilot=mavlink.MAV_AUTOPILOT_PX4),
                 'unverified UDP source': status(replacement='udp 127.0.0.1:9999')}
        for name, new in cases.items():
            with self.subTest(name):
                tool, _config = self.tool()
                tool._on_link_state(LinkState.LOST, LinkState.CONNECTED, new)
                self.assertTrue(tool.teleop._reconfirm)

    def test_another_board_on_the_same_address_drops_control(self):
        tool, config = self.tool()
        tool._on_link_state(LinkState.LOST, LinkState.CONNECTED, status())
        with tool.teleop._lock:
            tool.teleop._neutral = False                     # the operator was driving
        tool._on_other_robot('sysid1-00000000000000ff', config.key)
        self.assertTrue(tool.teleop._new_arm_required)       # neutral at once, a new ARM needed
        self.assertTrue(tool.teleop._reconfirm)
        self.assertIn('інша плата', tool.journal.entries()[-1].text)
        tool._on_vehicle_config(dataclasses_replace(config, key='sysid1-00000000000000ff'))
        self.assertTrue(tool.teleop._new_arm_required)       # its configuration alone does not give control


def dataclasses_replace(config, **kw):
    import dataclasses
    return dataclasses.replace(config, **kw)


class WatchOtherBoardTests(WatchdogTestCase):
    def test_another_uid_after_a_reconnect_is_reported_before_the_parameters(self):
        from robot import vehicle_config as vc
        from tests.test_teleop import StubJournal
        link = ParamLink(sets.passthrough2())
        self.addCleanup(link.close)
        factory = lambda lk: vc.ParamReader(lk, timeout_s=0.15, attempts=2)     # noqa: E731
        watch = vc.VehicleConfigWatch(link, StubJournal(), cache=vc.ConfigCache(tempfile.mkdtemp()),
                                      reader_factory=factory)
        got, other, same = [], [], []
        watch.subscribe(got.append)
        watch.on_same_robot(same.append)
        watch.on_other_robot(lambda new, old: other.append((new, old)))
        watch.start()
        self.addCleanup(watch.close)
        self.assertTrue(wait_for(lambda: got, 10))
        link.silent = True
        link.uid = 0x1234
        t0 = time.perf_counter()
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        self.assertTrue(wait_for(lambda: other, 2))
        self.assertLess(time.perf_counter() - t0, 0.5)
        self.assertEqual(other, [('sysid1-0000000000001234', got[0].key)])
        self.assertEqual(same, [])


class UdpProbeRepeatTests(WatchdogTestCase):
    def test_the_board_request_repeats_quickly_for_a_new_source(self):
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        from tests.test_udp_s11 import heartbeat, udp_socket
        from tools import teleop
        rig = ToolRig(self, '--outputs', 'rover', '--param', 'FS_ACTION=0', '--rate', 'HEARTBEAT=5')
        keys = ScriptedKeys([])
        tool = teleop.TeleopTool(teleop.parse_args(rig.argv('--no-tailscale')), write=rig.write, keys=keys,
                                 joystick_factory=lambda: rig.fake, in_place=False)
        thread = threading.Thread(target=tool.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 8)
        self.addCleanup(keys.script.append, (0, 'q'))
        self.assertTrue(wait_for(lambda: tool.vehicle.config(), 8), rig.text())
        rig.robot.mute = True
        self.assertTrue(wait_for(lambda: tool.link.status().rx_silence_s > 1.1, 2))
        dest = ('127.0.0.1', rig.local_port)
        requests = 0
        with udp_socket() as b:
            b.settimeout(0.05)
            deadline = time.perf_counter() + 1.0
            while time.perf_counter() < deadline:
                b.sendto(heartbeat(), dest)
                try:
                    while True:
                        b.recvfrom(2048)
                        requests += 1
                except (socket.timeout, TimeoutError):
                    pass
                time.sleep(0.1)
        self.assertGreaterEqual(requests, 2)                  # was 1 per second
        self.assertLessEqual(requests, 4)                     # but not one per packet


class SameRobotReadsParametersLaterTests(WatchdogTestCase):
    """S12 R2: after a reconnect that finds the same board, only the board request goes out in the first seconds
    (they belong to the control packets); its key parameters follow REREAD_AFTER_S later. A reboot reads at once."""

    def watch(self):
        from robot import vehicle_config as vc
        from tests.test_teleop import StubJournal
        link = ParamLink(sets.passthrough2())
        self.addCleanup(link.close)
        factory = lambda lk: vc.ParamReader(lk, timeout_s=0.15, attempts=2)     # noqa: E731
        watch = vc.VehicleConfigWatch(link, StubJournal(), cache=vc.ConfigCache(tempfile.mkdtemp()),
                                      reader_factory=factory)
        got, same = [], []
        watch.subscribe(got.append)
        watch.on_same_robot(same.append)
        watch.start()
        self.addCleanup(watch.close)
        self.assertTrue(wait_for(lambda: got, 10))
        return link, watch, got, same

    def test_the_same_board_after_an_outage_reads_its_parameters_later(self):
        from robot import vehicle_config as vc
        old, vc.REREAD_AFTER_S = vc.REREAD_AFTER_S, 1.5
        self.addCleanup(setattr, vc, 'REREAD_AFTER_S', old)
        link, watch, got, same = self.watch()
        del link.requests[:]
        t0 = time.perf_counter()
        link.emit('state', LinkState.LOST, LinkState.CONNECTED, None)
        self.assertTrue(wait_for(lambda: same, 2))
        time.sleep(max(0.0, t0 + 1.2 - time.perf_counter()))
        self.assertEqual(link.requests, [], 'parameter requests in the first seconds after the return')
        self.assertIs(watch.config(), got[0])
        self.assertTrue(wait_for(lambda: len(got) >= 2, 10))
        self.assertGreater(len(link.requests), 0)

    def test_a_reboot_reads_them_at_once(self):
        link, watch, got, same = self.watch()
        del link.requests[:]
        t0 = time.perf_counter()
        watch.refresh()
        self.assertTrue(wait_for(lambda: link.requests, 2))
        self.assertLess(time.perf_counter() - t0, 1.0)
