"""S10 U3: the cameras of the IP window: where they come from, the shown streams, SRT gateways, extra cameras.

    session = CameraSession(journal, make_extra)       # make_extra(camera, url, transport) -> ExtraCamera
    session.load('robot1')        # the profile's cameras ('' = «без робота»: cameras.json)
    url, transport = session.source(session.setup.detector())     # the password from DPAPI; SRT: local RTSP
    session.toggle('front')       # HD <-> SD, saved for the camera
    session.connect_extras(); session.disconnect_extras()

Every change of the list, a stream, the layout or the pause is saved where the cameras came from (the robot profile,
or cameras.json); passwords never go there (robot.camera_secrets).
"""
import dataclasses
import logging
import re

from robot.camera_secrets import CameraSecrets
from robot.cameras import CameraSetup, Layout, NoRobotCameras, migrate_weak_link
from robot.robot_profiles import ProfileStore
from robot.srt_relay import FIRST_PORT, RelayError, SrtRelay
from ui.journal_model import ERROR, INFO, SOURCE_SCREEN, WARNING

log = logging.getLogger(__name__)
SOURCE = 'камери'


class CameraSession:
    def __init__(self, journal, make_extra, secrets=None, profiles=None, no_robot=None, srt_latency_ms=400):
        # srt_latency_ms: a number or a callable read whenever a gateway starts (the setting may change)
        self.journal = journal
        self.make_extra = make_extra
        self.secrets = secrets or CameraSecrets()
        self.profiles = profiles or ProfileStore()
        self.no_robot = no_robot or NoRobotCameras()
        self.srt_latency_ms = srt_latency_ms
        self.profile = ''
        self.setup = CameraSetup()
        self.extras = {}                 # name -> ExtraCamera (created for every shown extra camera)
        self.relays = {}                 # name -> SrtRelay
        self.connected = False           # «Підключити відео» pressed: rebuilt extra cameras reconnect

    # -- loading and saving -----------------------------------------------------------------------------
    def load(self, profile, weak_link_mode=False):
        """The cameras of `profile` ('' = «без робота»). weak_link_mode: an old saved «слабкий зв'язок» on:
        every camera shows SD and the extra cameras are paused (saved at once). Returns True if it migrated."""
        self.stop_all()                  # the old profile's gateways too (their ports are reused)
        self.profile = profile or ''
        if self.profile:
            try:
                setup = self.profiles.get(self.profile).camera_setup
            except (KeyError, ValueError) as error:
                self.journal.add(WARNING, SOURCE, 'профіль «{}»: {}'.format(self.profile, error))
                setup = CameraSetup()
        else:
            setup = self.no_robot.load()
            if self.no_robot.warning:
                self.journal.add(WARNING, SOURCE, self.no_robot.warning)
        migrated = bool(weak_link_mode and setup.cameras)
        self.setup = migrate_weak_link(setup, migrated)
        if migrated:
            self.save()
            self.journal.add(INFO, SOURCE, "старе налаштування «слабкий зв'язок» перенесено: усі камери показують "
                                           'SD, додаткові камери на паузі')
        self._build_extras()
        return migrated

    def save(self):
        try:
            if self.profile:
                profile = self.profiles.get(self.profile)
                self.profiles.add(profile.with_camera_setup(self.setup), overwrite=True)
            else:
                self.no_robot.save(self.setup)
        except (OSError, KeyError, ValueError) as error:
            self.journal.add(ERROR, SOURCE, 'камери не збережено: {}'.format(error))
            log.warning('cameras not saved: %s', error)
            return False
        return True

    def where(self):
        return 'профіль «{}»'.format(self.profile) if self.profile else 'без робота'

    # -- the list ----------------------------------------------------------------------------------------
    def prepare_setup(self, setup, cameras):
        """Protect credentials and retain layout and detector only for cameras still present."""
        stored = []
        for camera in cameras:
            stored.append(dataclasses.replace(camera, hd_url=self.secrets.save_url(camera.hd_url),
                                              sd_url=self.secrets.save_url(camera.sd_url)))
        names = {c.name for c in stored}
        rects = tuple((name, rect) for name, rect in setup.layout.rects if name in names)
        detector = setup.detector_camera if setup.detector_camera in names else ''
        return dataclasses.replace(setup, cameras=tuple(stored), layout=dataclasses.replace(setup.layout, rects=rects),
                                   detector_camera=detector)

    def set_cameras(self, cameras):
        """The cameras as typed: passwords go to DPAPI, the list (without them) is saved. ValueError (Ukrainian)."""
        setup = self.prepare_setup(self.setup, cameras)
        self.disconnect_extras()
        self.setup = setup
        self._build_extras()
        if self.connected:
            self.connect_extras()
        self.journal.operator(SOURCE_SCREEN, 'камери ({}): {}'.format(
            self.where(), ', '.join(c.name for c in setup.cameras) or 'немає'))
        return self.save()

    def _build_extras(self):
        detector = self.setup.detector()
        self.extras = {}
        for camera in self.setup.shown_cameras():
            if detector is not None and camera.name == detector.name:
                continue
            url, transport = self.source(camera, start_relay=False)
            self.extras[camera.name] = self.make_extra(camera, url, transport)

    # -- streams -----------------------------------------------------------------------------------------
    def source(self, camera, start_relay=True):
        """(URL to open, RTSP transport) of the shown stream; (None, None) when an SRT gateway does not start."""
        full = self.secrets.full_url(camera.url)
        if camera.transport != 'srt':
            return full, camera.transport
        relay = self.relays.get(camera.name)
        if relay is not None and relay.source != full:
            relay.stop()
            relay = None
        if relay is None:
            index = [c.name for c in self.setup.cameras].index(camera.name) if camera in self.setup.cameras else 0
            name = re.sub(r'[^A-Za-z0-9_-]', '', camera.name) or 'cam'
            latency = self.srt_latency_ms() if callable(self.srt_latency_ms) else self.srt_latency_ms
            try:
                relay = SrtRelay(full, FIRST_PORT + index, '{}{}'.format(name, index), int(latency))
            except RelayError as error:
                self.journal.add(ERROR, SOURCE, 'камера {}: {}'.format(camera.name, error))
                return None, None
            self.relays[camera.name] = relay
        if not start_relay:
            return relay.local_url, 'tcp'
        try:
            return relay.start(), 'tcp'
        except RelayError as error:
            self.journal.add(ERROR, SOURCE, 'камера {}: {}'.format(camera.name, error))
            return None, None

    def toggle(self, name):
        """HD <-> SD of a camera, saved; returns the camera as it is now (None when it has one stream only)."""
        camera = self.setup.get(name)
        if camera is None or not camera.has_both():
            return None
        camera = camera.switched()
        self.setup = self.setup.replace_camera(camera)
        self.save()
        extra = self.extras.get(name)
        if extra is not None:
            extra.camera = camera
            if extra.worker is not None:
                url, _transport = self.source(camera)
                if url is not None:
                    extra.switch(url, camera.url_role)
            else:
                extra.stream = camera.url_role
                extra.url, _transport = self.source(camera, start_relay=False)
        self.journal.operator(SOURCE_SCREEN, 'камера {} → {}'.format(name, camera.url_role.upper()))
        return camera

    def set_transport(self, name, transport):
        camera = self.setup.get(name)
        if (camera is None or camera.transport == 'srt' or transport not in ('tcp', 'udp')
                or camera.transport == transport):
            return False
        previous = self.setup
        camera = dataclasses.replace(camera, transport=transport)
        self.setup = previous.replace_camera(camera)
        if not self.save():
            self.setup = previous
            return False
        extra = self.extras.get(name)
        if extra is not None:
            extra.camera = camera
            extra.transport = transport
            if extra.worker is not None:
                if extra.worker.isRunning():
                    extra.worker.switch_transport(transport)
                elif self.connected:
                    extra.stop()
                    extra.start()
        self.journal.operator(SOURCE_SCREEN, 'камера {} → {}'.format(name, transport.upper()))
        return True

    def make_main(self, name):
        """The tile layout's main camera; the detector stays on its camera (it follows «основна» only on load)."""
        detector = self.setup.detector()
        self.setup = dataclasses.replace(self.setup.make_main(name),
                                         detector_camera=detector.name if detector is not None else '')
        self.save()
        self.journal.operator(SOURCE_SCREEN, 'основна камера: {}'.format(name))

    def set_detector(self, name):
        """S10 U8: Детектор → «Камера для детекції» (saved in the profile). The extra cameras are every camera but
        the detector's, so they are rebuilt (disconnected first); call it while the video is stopped — the window
        keeps a choice made during a running video until the next «Підключити відео»."""
        self.disconnect_extras()
        self.setup = dataclasses.replace(self.setup, detector_camera=name)
        self.save()
        self._build_extras()
        self.journal.operator(SOURCE_SCREEN, 'детектор на камері {}'.format(name))

    def set_layout(self, layout, save=True):
        self.setup = dataclasses.replace(self.setup, layout=layout)
        if save:
            self.save()

    def set_paused(self, paused):
        if paused == self.setup.extra_paused:
            return
        self.disconnect_extras()
        self.setup = dataclasses.replace(self.setup, extra_paused=bool(paused))
        self.save()
        self._build_extras()
        if self.connected:
            self.connect_extras()
        self.journal.operator(SOURCE_SCREEN, 'додаткові камери: {}'.format('пауза' if paused else 'працюють'))

    # -- extra cameras and gateways ------------------------------------------------------------------------
    def connect_extras(self):
        self.connected = True
        for name, extra in self.extras.items():
            camera = self.setup.get(name)
            if not camera.url:
                self.journal.add(WARNING, SOURCE, 'камера {}: немає URL {} — задайте його в Налаштування → '
                                                  'Камери'.format(name, camera.url_role.upper()))
                continue
            url, transport = self.source(camera)
            if url is None:
                continue
            extra.url, extra.transport = url, transport
            extra.start()

    def disconnect_extras(self):
        for extra in self.extras.values():
            extra.stop()
        for name in [n for n in self.relays if n not in self._detector_names()]:
            self.relays.pop(name).stop()

    def _detector_names(self):
        detector = self.setup.detector()
        return {detector.name} if detector is not None else set()

    def stop_all(self):
        self.connected = False
        self.disconnect_extras()
        for relay in self.relays.values():
            relay.stop()
        self.relays = {}

    def poll(self):
        """Gateways that stopped: their lines go to the journal."""
        for relay in self.relays.values():
            line = relay.poll()
            if line:
                self.journal.add(ERROR, SOURCE, line)


def default_layout():
    return Layout()
