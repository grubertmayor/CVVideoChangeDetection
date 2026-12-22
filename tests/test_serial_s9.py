"""S9.1: the serial transport (USB to the flight controller, SiK / RFD telemetry radios).

Windows has no virtual COM pair without a driver: the link's serial port is replaced by FakeSerialPort, a port whose
bytes go to a fake_robot over UDP (the robot side of a cable). Linux: a real pty pair (os.openpty) bridged to the
fake_robot, opened by pyserial (skipped elsewhere)."""
import os
import re
import select
import socket
import sys
import threading
import time
import unittest

from tests import WatchdogTestCase
from tests.test_robot_link import wait_for

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeSerialPort:
    """What robot.link uses of a pyserial port: read(n) with a timeout, write(), close(); `unplugged` (shared, a
    dict) makes reads fail and new opens fail, as a USB device pulled out."""

    def __init__(self, device, baud, robot_port, unplugged, opened):
        if unplugged.get('now'):
            import serial
            raise serial.SerialException('could not open port {!r}: FileNotFoundError'.format(device))
        self.device, self.baudrate = device, baud
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.settimeout(0.05)
        self.peer = ('127.0.0.1', robot_port)
        self.unplugged = unplugged
        self.written = bytearray()
        opened.append(self)

    def read(self, n):
        import serial
        if self.unplugged.get('now'):
            raise serial.SerialException('ClearCommError failed (PermissionError(13, ...))')
        try:
            data, _addr = self.sock.recvfrom(65535)
        except socket.timeout:
            return b''
        return data

    def write(self, data):
        import serial
        if self.unplugged.get('now'):
            raise serial.SerialTimeoutException('WriteFile failed')
        self.written += data
        self.sock.sendto(bytes(data), self.peer)
        return len(data)

    def close(self):
        self.sock.close()


class SettingsTest(WatchdogTestCase):
    def test_forms(self):
        from robot.settings import parse_connection, settings_for
        s = parse_connection('serial COM5 57600')
        self.assertEqual((s.transport, s.host, s.port, s.device, s.baud), ('serial', 'COM5', 57600, 'COM5', 57600))
        s = parse_connection('serial /dev/ttyACM0 115200')
        self.assertEqual((s.device, s.baud), ('/dev/ttyACM0', 115200))
        s = parse_connection('serial COM5')
        self.assertEqual((s.device, s.baud), ('COM5', 0))                    # 0 = detect (S9.2)
        self.assertEqual(settings_for('serial', 'COM7', '921600').baud, 921600)
        for bad in ('serial COM5 12', 'serial COM5 abc', 'serial  57600'):
            with self.assertRaises(ValueError, msg=bad):
                parse_connection(bad)

    def test_resolve_and_profile(self):
        import tempfile
        from robot import privacy
        from robot import robot_profiles as rp
        folder = tempfile.mkdtemp()
        store = rp.ProfileStore(folder)
        resolved = rp.resolve(['serial', 'COM5', '57600'], store)
        self.assertEqual((resolved.settings.transport, resolved.settings.device), ('serial', 'COM5'))
        self.assertIn('serial COM5 57600', resolved.hint)                   # not secret: shown as is
        profile = rp.profile_from_words('fc', ['serial', 'COM5', '57600'])
        store.add(profile)
        self.assertEqual(store.get('fc').connection(), 'serial COM5 57600')
        self.assertEqual(rp.resolve(['fc'], store).settings.baud, 57600)
        # the baud is not registered as a secret port: other numbers 57600 stay readable
        self.assertEqual(privacy.mask('57600 бод, COM5'), '57600 бод, COM5')


class DependencyTest(WatchdogTestCase):
    def test_pyserial_pinned_and_installed(self):
        import importlib.metadata
        with open(os.path.join(ROOT, 'requirements.txt'), encoding='utf-8') as fh:
            pin = re.search(r'^pyserial==([\w.]+)\s*$', fh.read(), re.MULTILINE)
        self.assertIsNotNone(pin)
        self.assertEqual(pin.group(1), importlib.metadata.version('pyserial'))
        with open(os.path.join(ROOT, 'pixi.toml'), encoding='utf-8') as fh:
            self.assertIn('pyserial==' + pin.group(1), fh.read())
        from tools import robot_deps
        self.assertEqual(robot_deps.PYSERIAL_VERSION, pin.group(1))


class SerialLinkTest(WatchdogTestCase):
    def _rig(self):
        from robot import link as link_mod
        from robot.link import MavLink
        from robot.settings import parse_connection
        from tests.robot_helpers import start_robot
        robot = start_robot()
        self.addCleanup(robot.stop)
        self.unplugged, self.opened = {}, []
        original = link_mod.open_serial_port
        link_mod.open_serial_port = lambda device, baud: FakeSerialPort(device, baud, robot.port, self.unplugged,
                                                                         self.opened)
        self.addCleanup(setattr, link_mod, 'open_serial_port', original)
        link = MavLink(parse_connection('serial COM5 57600', reconnect_min_s=0.2, reconnect_max_s=0.5)).start()
        self.addCleanup(link.close)
        return robot, link

    def test_connects_and_sends(self):
        from robot.link import LinkState
        robot, link = self._rig()
        self.assertTrue(wait_for(lambda: link.status().state == LinkState.CONNECTED, 5), link.status())
        self.assertEqual(link.status().target.sysid, 1)
        self.assertEqual((self.opened[0].device, self.opened[0].baudrate), ('COM5', 57600))
        self.assertTrue(wait_for(lambda: len(self.opened[0].written) > 0, 2))     # our GCS HEARTBEAT went out
        self.assertEqual(link.status().transport, 'serial')

    def test_unplug_lost_then_replug_reconnects(self):
        from robot.link import LinkState
        robot, link = self._rig()
        states = []
        link.subscribe('state', lambda old, new, status: states.append(new))
        self.assertTrue(wait_for(lambda: link.status().state == LinkState.CONNECTED, 5))
        self.unplugged['now'] = True
        self.assertTrue(wait_for(lambda: link.status().state == LinkState.LOST, 6), link.status())
        st = link.status()
        self.assertTrue(st.reconnecting)
        self.assertIn('COM5', st.hint or '')                                  # the port named, not masked
        self.assertNotIn('TCP', st.hint or '')                                # no TCP-only wording on serial
        self.unplugged['now'] = False
        self.assertTrue(wait_for(lambda: link.status().state == LinkState.CONNECTED, 6), link.status())
        self.assertGreaterEqual(len(self.opened), 2)
        self.assertEqual(link.status().target.sysid, 1)

    def test_missing_port_gives_a_plain_hint(self):
        import serial
        from robot import link as link_mod
        from robot.link import LinkState
        from robot.link import MavLink
        from robot.settings import parse_connection

        def fail(device, baud):
            raise serial.SerialException('could not open port {!r}: FileNotFoundError'.format(device))
        original = link_mod.open_serial_port
        link_mod.open_serial_port = fail
        self.addCleanup(setattr, link_mod, 'open_serial_port', original)
        link = MavLink(parse_connection('serial COM9 57600')).start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.status().hint_code == 'serial_open', 3), link.status())
        self.assertIn('COM9', link.status().hint)
        self.assertNotEqual(link.status().state, LinkState.CONNECTED)

    def test_baud_not_known_yet_is_refused_plainly(self):
        from robot.link import MavLink
        from robot.settings import parse_connection
        link = MavLink(parse_connection('serial COM5')).start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.status().hint_code == 'serial_no_baud', 3), link.status())


@unittest.skipUnless(sys.platform.startswith('linux'), 'a pty pair needs Linux')
class PtySerialTest(WatchdogTestCase):
    """A real serial device path: pyserial opens the pty slave; the master is bridged to fake_robot over UDP."""

    def test_pty_link(self):
        from robot.link import LinkState, MavLink
        from robot.settings import parse_connection
        from tests.robot_helpers import start_robot
        robot = start_robot()
        self.addCleanup(robot.stop)
        master, slave = os.openpty()
        name = os.ttyname(slave)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(('127.0.0.1', 0))
        stop = threading.Event()

        def bridge():
            while not stop.is_set():
                ready, _w, _x = select.select([master, sock], [], [], 0.05)
                if master in ready:
                    sock.sendto(os.read(master, 4096), ('127.0.0.1', robot.port))
                if sock in ready:
                    os.write(master, sock.recv(65535))
        thread = threading.Thread(target=bridge, daemon=True)
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(1), sock.close(), os.close(master), os.close(slave)))
        link = MavLink(parse_connection('serial {} 115200'.format(name))).start()
        self.addCleanup(link.close)
        self.assertTrue(wait_for(lambda: link.status().state == LinkState.CONNECTED, 5), link.status())
