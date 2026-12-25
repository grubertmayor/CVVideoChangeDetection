"""S10 U3: the cameras of the IP window: where they come from, the shown streams, SRT gateways, extra cameras.

    session = CameraSession(journal, make_extra)       # make_extra(camera, url, transport) -> ExtraCamera
    session.load('robot1')        # the profile's cameras ('' = «без робота»)
    url, transport = session.source(session.setup.detector())     # the password from DPAPI; SRT: local RTSP
    session.toggle('front')       # HD <-> SD, saved for the camera
    session.connect_extras(); session.disconnect_extras()

Every change of the list, a stream, the layout or the pause is saved in the profile.
Passwords stay in robot.camera_secrets.
"""
import dataclasses
import logging
import re

from robot.camera_secrets import CameraSecrets
from robot.cameras import CameraSetup, Layout, migrate_weak_link
from robot.robot_profiles import ProfileStore
from robot.srt_relay import FIRST_PORT, RelayError, SrtRelay
from ui.journal_model import ERROR, INFO, SOURCE_SCREEN, WARNING

log = logging.getLogger(__name__)
SOURCE = 'камери'


class CameraSession:
    def __init__(self, journal, make_extra, secrets=None, profiles=None, srt_latency_ms=400):
        # srt_latency_ms: a number or a callable read whenever a gateway starts (the setting may change)
        self.journal = journal
        self.make_extra = make_extra
        self.secrets = secrets or CameraSecrets()
        self.profiles = profiles or ProfileStore()
        self.stream_options = {}
        self.cli_only = False
        self.srt_latency_ms = srt_latency_ms
        self.profile = ''
        self.setup = CameraSetup()
        self._saved_setup = self.setup
        self.extras = {}                 # name -> ExtraCamera (created for every shown extra camera)
        self.relays = {}                 # name -> SrtRelay
        self.connected = False           # «Підключити відео» pressed: rebuilt extra cameras reconnect

    # -- loading and saving -----------------------------------------------------------------------------
    def load(self, profile, weak_link_mode=False, cli_only=False):
        """The cameras of `profile` ('' = «без робота»). weak_link_mode: an old saved «слабкий зв'язок» on:
        every camera shows SD and the extra cameras are paused (saved at once). Returns True if it migrated."""
        self.stop_all()                  # the old profile's gateways too (their ports are reused)
        self.profile = profile or ''
        self.cli_only = cli_only
        try:
            saved = self.profiles.get(self.profile)
            setup = CameraSetup() if cli_only else saved.camera_setup
            self.stream_options = dict(saved.stream_options)
        except (OSError, KeyError, ValueError) as error:
            self.journal.add(WARNING, SOURCE, '{}: {}'.format(self.where(), error))
            setup = CameraSetup()
            self.stream_options = {}
        self._saved_setup = setup
        migrated = bool(weak_link_mode and setup.cameras)
        self.setup = migrate_weak_link(setup, migrated)
        if migrated:
            self.save()
            self.journal.add(INFO, SOURCE, "старе налаштування «слабкий зв'язок» перенесено: усі камери показують "
                                           'SD, додаткові камери на паузі')
        self._build_extras()
        return migrated

    def save(self):
        if self.cli_only:
            return True                # never replace the saved camera list with a CLI session
        try:
            profile = self.profiles.get(self.profile)
            # Compare persisted precision (custom layout coordinates are rounded on disk).
            if profile.camera_setup.to_json() != self._saved_setup.to_json():
                raise ValueError('камери профілю змінилися, виберіть профіль ще раз')
            # The unnamed profile may still be virtual until its first save.
            self.profiles.add(profile.with_camera_setup(self.setup), overwrite=True,
                              previous=profile if self.profile else None)
            self._saved_setup = self.setup
        except (OSError, KeyError, ValueError) as error:
            self.journal.add(ERROR, SOURCE, 'камери не збережено: {}'.format(error))
            log.warning('cameras not saved: %s', error)
            return False
        return True

    def stale(self):
        """The stored cameras of this profile are not the ones loaded here any more: the profile was edited or
        imported meanwhile. Connecting then would bring a deleted camera back (S13 A4)."""
        if self.cli_only:
            return False
        try:
            stored = self.profiles.get(self.profile).camera_setup
        except (OSError, KeyError, ValueError) as error:
            log.warning('stored cameras not read: %s', error)
            return False
        return stored.to_json() != self._saved_setup.to_json()

    def where(self):
        return 'профіль «{}»'.format(self.profile) if self.profile else 'без робота'

    def save_stream_options(self, options):
        profile = self.profiles.get(self.profile)
        self.profiles.add(dataclasses.replace(profile, stream_options=tuple(sorted(options.items()))), overwrite=True)
        self.stream_options = dict(options)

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

    def _build_extras(self, keep=()):
        """keep: extra cameras that go on as they are (their connection too)."""
        detector = self.setup.detector()
        kept, self.extras = {name: self.extras[name] for name in keep if name in self.extras}, {}
        for camera in self.setup.shown_cameras():
            if detector is not None and camera.name == detector.name:
                continue
            if camera.name in kept:
                self.extras[camera.name] = kept[camera.name]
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
        latency = self.srt_latency_ms() if callable(self.srt_latency_ms) else self.srt_latency_ms
        if relay is not None and (relay.source != full or relay.latency_ms != int(latency)):
            relay.stop()
            relay = None
        if relay is None:
            index = [c.name for c in self.setup.cameras].index(camera.name) if camera in self.setup.cameras else 0
            name = re.sub(r'[^A-Za-z0-9_-]', '', camera.name) or 'cam'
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

    def set_show_data(self, name, on):
        """S15 V4: the plate with the video's numbers on this camera; saved in the profile."""
        camera = self.setup.get(name)
        if camera is None:
            return False
        previous, self.setup = self.setup, self.setup.replace_camera(dataclasses.replace(camera, show_data=bool(on)))
        if not self.save():
            self.setup = previous
            return False
        if name in self.extras:
            self.extras[name].camera = self.setup.get(name)
        self.journal.operator(SOURCE_SCREEN, 'камера {}: дані відео {}'.format(name, 'показано' if on else 'сховано'))
        return True

    def set_transports(self, transport):
        """«Застосувати» of the video settings: every camera but srt:// gets ``transport``; the caller reopens them
        (S13 U6). False when the profile was not saved."""
        previous = self.setup
        cameras = tuple(c if c.transport == 'srt' or any(str(url or '').lower().startswith('srt://') for url in (c.hd_url, c.sd_url))
                        else dataclasses.replace(c, transport=transport) for c in previous.cameras)
        if cameras == previous.cameras:
            return True
        self.setup, saved = dataclasses.replace(previous, cameras=cameras), False
        try:
            saved = self.save()
        finally:
            if not saved:
                self.setup = previous
        if not saved:
            return False
        for name, extra in self.extras.items():
            extra.camera = self.setup.get(name)
            extra.transport = extra.camera.transport
        return True

    def make_main(self, name):
        """The tile layout's main camera; the detector stays on its camera (it follows «основна» only on load)."""
        detector = self.setup.detector()
        self.setup = dataclasses.replace(self.setup.make_main(name),
                                         detector_camera=detector.name if detector is not None else '')
        self.save()

    def set_detector(self, name, connect=True):
        """S10 U8: Детектор → «Камера для детекції» (saved in the profile). The extra cameras are every camera but
        the detector's: the one that becomes the detector's stops, the previous detector camera becomes an extra
        one, the others keep their connection (S13 A3: it works during a running video too).
        connect=False: the caller connects the new extra camera when its old session has ended."""
        previous = self._detector_names()
        extra = self.extras.pop(name, None)
        if extra is not None:
            extra.stop()
        self.setup = dataclasses.replace(self.setup, detector_camera=name)
        self.save()
        self._build_extras(keep=tuple(self.extras))
        for unused in [n for n in self.relays if n not in self.extras and n != name]:
            self.relays.pop(unused).stop()
        if self.connected and connect:
            self.connect_extras(previous)
        self.journal.operator(SOURCE_SCREEN, 'детектор на камері {}'.format(name))

    def set_layout(self, layout, save=True):
        previous, self.setup = self.setup, dataclasses.replace(self.setup, layout=layout)
        if save and not self.save():
            self.setup = previous
            return False
        return True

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
    def connect_extras(self, names=None):
        self.connected = True
        for name, extra in self.extras.items():
            if names is not None and name not in names:
                continue
            camera = self.setup.get(name)
            if not camera.url:
                self.journal.add(WARNING, SOURCE, 'камера {}: немає URL {} — задайте його в Робот → '
                                                  'Профіль'.format(name, camera.url_role.upper()))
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
