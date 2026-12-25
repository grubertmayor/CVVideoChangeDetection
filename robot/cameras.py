"""S10 U3: the cameras of a robot (or of the «без робота» mode): HD and SD URL, transport, which stream is shown.

    camera = Camera('front', hd_url='rtsp://admin@10.0.0.5/101', sd_url='rtsp://admin@10.0.0.5/102')
    camera.shown                     # 'sd' by default: the light stream first
    camera.url                       # the shown stream's URL (no password: robot.camera_secrets adds it)
    camera.switched()                # the same camera showing the other stream

    setup = CameraSetup(cameras=(front, rear), layout=Layout('main_side'), detector_camera='front')
    store = NoRobotCameras()         # legacy cameras.json, imported once by ProfileStore.get('')

A profile (robot.robot_profiles) carries a CameraSetup in its `cameras`, `layout`, `detector_camera` keys. Old files
load: a camera {"name", "url", "role"} becomes hd_url = url; a role "sub" camera (S7 V6 «слабкий зв'язок») becomes
the SD URL of the main camera. Writing keeps "url" (= the HD URL, else SD) so an older program still reads the file.

Transport per camera: 'tcp' / 'udp' (RTSP, used strictly) or 'srt' (the app starts tools/relay/srt_gateway for it).
"""
import dataclasses
import json
import logging
import os
import threading

from robot.settings import default_robot_settings_dir

log = logging.getLogger(__name__)

ROLES = ('main', 'extra')
LEGACY_ROLES = ROLES + ('sub',)
TRANSPORTS = ('tcp', 'udp', 'srt')
STREAMS = ('hd', 'sd')
LAYOUTS = ('main_side', 'grid', 'windows', 'custom')
LAYOUT_NAMES = {'main_side': 'основна велика + смуга збоку', 'grid': 'сітка 2×2', 'windows': 'окремі вікна',
                'custom': 'власна'}
NO_ROBOT_FILE = 'cameras.json'
FORMAT_VERSION = 1


@dataclasses.dataclass(frozen=True)
class Camera:
    name: str
    hd_url: str = ''                # Camera(name, url, role) as before S10 still means the HD (main) stream
    role: str = 'main'              # main | extra
    sd_url: str = ''
    transport: str = 'tcp'          # tcp | udp | srt
    shown: str = 'sd'               # hd | sd: the stream shown (and detected on); saved per camera
    show_data: object = None        # S15 V4: the plate with ms, loss and kbit/s: True / False, None = by the role

    def __post_init__(self):
        if not str(self.name).strip():
            raise ValueError('камера без назви')
        if self.role not in ROLES:
            raise ValueError('камера {!r}: роль має бути main або extra'.format(self.name))
        if self.transport not in TRANSPORTS:
            raise ValueError('камера {!r}: транспорт має бути tcp, udp або srt'.format(self.name))
        if self.shown not in STREAMS:
            raise ValueError('камера {!r}: показаний потік має бути hd або sd'.format(self.name))
        # no URL at all is allowed: a profile exported without addresses (the UI asks for the URL)

    @property
    def url_role(self):
        """The stream actually shown: the chosen one, or the only one the camera has."""
        if self.shown == 'hd' and self.hd_url:
            return 'hd'
        if self.shown == 'sd' and self.sd_url:
            return 'sd'
        return 'hd' if self.hd_url else 'sd'

    @property
    def url(self):
        """The shown stream's URL."""
        return self.stream_url(self.url_role)

    @property
    def shows_data(self):
        return self.role == 'main' if self.show_data is None else bool(self.show_data)

    def stream_url(self, stream):
        return self.hd_url if stream == 'hd' else self.sd_url

    def has_both(self):
        return bool(self.hd_url and self.sd_url)

    def switched(self):
        """The camera showing its other stream (itself when it has one stream only)."""
        if not self.has_both():
            return self
        return dataclasses.replace(self, shown='sd' if self.url_role == 'hd' else 'hd')

    def to_json(self):
        out = {'name': self.name, 'url': self.hd_url or self.sd_url, 'role': self.role, 'hd_url': self.hd_url,
               'sd_url': self.sd_url, 'transport': self.transport, 'shown': self.shown}
        return out if self.show_data is None else dict(out, show_data=bool(self.show_data))

    @classmethod
    def from_json(cls, data):
        if not isinstance(data, dict):
            raise ValueError('камера має бути об’єктом JSON, а не {!r}'.format(data))
        hd = str(data.get('hd_url', '') or '')
        sd = str(data.get('sd_url', '') or '')
        if not (hd or sd):
            hd = str(data.get('url', '') or '')
        # an entry written before S10 U3 (no "shown") was watched in HD: it stays HD until switched
        shown = str(data.get('shown') or ('sd' if 'hd_url' in data or 'sd_url' in data else 'hd')).lower()
        return cls(str(data['name']), hd, str(data.get('role', 'main') or 'main').lower(), sd,
                   str(data.get('transport', 'tcp') or 'tcp').lower(), shown,
                   None if data.get('show_data') is None else bool(data['show_data']))


def cameras_from_json(items):
    """Cameras of a profile file: new entries as they are; old {"name", "url", "role"} ones migrated (a "sub"
    camera becomes the SD URL of the main camera, or of the first one)."""
    if items is not None and not isinstance(items, (list, tuple)):
        raise ValueError('камери мають бути списком')
    cameras, subs = [], []
    for item in items or ():
        if not isinstance(item, dict):
            raise ValueError('камера має бути об’єктом JSON, а не {!r}'.format(item))
        role = str(item.get('role', 'main') or 'main').lower()
        if role not in LEGACY_ROLES:
            raise ValueError('камера {!r}: роль має бути main або extra'.format(item.get('name')))
        if role == 'sub':
            subs.append(str(item.get('url', '') or ''))
            continue
        cameras.append(Camera.from_json(item))
    names = [c.name for c in cameras]
    if len(set(names)) != len(names):
        raise ValueError('дві камери з однаковою назвою')
    for url in subs:
        if not url:
            continue
        # the S7 sub stream belonged to the main camera: it becomes its SD URL, never another camera's
        target = next((c for c in cameras if c.role == 'main' and not c.sd_url), None)
        if target is None:
            number = len(cameras) + 1
            while 'камера {}'.format(number) in names:
                number += 1
            names.append('камера {}'.format(number))
            cameras.append(Camera(names[-1], role='extra' if cameras else 'main', sd_url=url))
        else:
            cameras[cameras.index(target)] = dataclasses.replace(target, sd_url=url)
    return tuple(cameras)


@dataclasses.dataclass(frozen=True)
class Layout:
    preset: str = 'main_side'
    rects: tuple = ()               # custom: ((camera name, (x, y, w, h) in 0..1 of the area), ...)

    def __post_init__(self):
        if self.preset not in LAYOUTS:
            raise ValueError('розкладка має бути одна з {}'.format(', '.join(LAYOUTS)))

    def rect_of(self, name):
        return dict(self.rects).get(name)

    def to_json(self):
        data = {'preset': self.preset}
        if self.rects:
            data['rects'] = {name: [round(float(v), 4) for v in rect] for name, rect in self.rects}
        return data

    @classmethod
    def from_json(cls, data):
        if not data:
            return cls()
        rects = data.get('rects', {}) if isinstance(data, dict) else None
        rects = {} if rects is None and isinstance(data, dict) else rects
        if not isinstance(rects, dict):
            raise ValueError('розкладка має бути об’єктом JSON із rects-словником')
        try:
            rects = tuple((str(name), tuple(float(v) for v in rect)) for name, rect in rects.items()
                          if isinstance(rect, (list, tuple)) and len(rect) == 4)
        except (TypeError, ValueError):
            raise ValueError('розкладка: прямокутник камери має бути 4 числами') from None
        return cls(str(data.get('preset', 'main_side')).lower(), rects)


@dataclasses.dataclass(frozen=True)
class CameraSetup:
    cameras: tuple = ()
    layout: Layout = Layout()
    detector_camera: str = ''       # the camera the detector runs on ('' = the main one)
    extra_paused: bool = False      # «пауза додаткових камер»

    def main(self):
        return next((c for c in self.cameras if c.role == 'main'), self.cameras[0] if self.cameras else None)

    def get(self, name):
        return next((c for c in self.cameras if c.name == name), None)

    def detector(self):
        return self.get(self.detector_camera) or self.main()

    def replace_camera(self, camera):
        return dataclasses.replace(self, cameras=tuple(camera if c.name == camera.name else c for c in self.cameras))

    def make_main(self, name):
        """`name` becomes the main camera; the former main one becomes extra."""
        if self.get(name) is None:
            return self
        cameras = tuple(dataclasses.replace(c, role='main' if c.name == name else 'extra') for c in self.cameras)
        ordered = tuple(sorted(cameras, key=lambda c: c.role != 'main'))
        return dataclasses.replace(self, cameras=ordered)

    def shown_cameras(self):
        """The cameras that get a capture: all, or only the main one while extras are paused."""
        if not self.extra_paused:
            return self.cameras
        main = self.main()
        return tuple(c for c in self.cameras if c is main or c.name == self.detector_camera)

    def to_json(self):
        return {'cameras': [c.to_json() for c in self.cameras], 'layout': self.layout.to_json(),
                'detector_camera': self.detector_camera, 'extra_paused': self.extra_paused}

    @classmethod
    def from_json(cls, data):
        data = data or {}
        return cls(cameras_from_json(data.get('cameras')), Layout.from_json(data.get('layout')),
                   str(data.get('detector_camera', '') or ''), bool(data.get('extra_paused', False)))


def migrate_weak_link(setup, weak_link_mode):
    """Old saved `weak_link_mode: true`: every camera shows SD, extra cameras paused (S10 U3)."""
    if not weak_link_mode:
        return setup
    cameras = tuple(dataclasses.replace(c, shown='sd') for c in setup.cameras)
    return dataclasses.replace(setup, cameras=cameras, extra_paused=True)


class NoRobotCameras:
    """cameras.json: the camera list of the «без робота, лише камери» mode (URLs without passwords)."""

    def __init__(self, directory=None):
        self.path = os.path.join(directory or default_robot_settings_dir(), NO_ROBOT_FILE)
        self.warning = None
        self._lock = threading.Lock()

    def load(self):
        with self._lock:
            self.warning = None
            try:
                with open(self.path, encoding='utf-8') as f:
                    data = json.load(f)
            except FileNotFoundError:
                return CameraSetup()
            except (OSError, ValueError) as error:
                self.warning = 'список камер {} не читається ({}): камер немає'.format(self.path, error)
                log.warning('%s', self.warning)
                return CameraSetup()
            if not isinstance(data, dict) or data.get('version') != FORMAT_VERSION:
                self.warning = 'список камер {} не того формату: камер немає'.format(self.path)
                log.warning('%s', self.warning)
                return CameraSetup()
            try:
                return CameraSetup.from_json(data)
            except (KeyError, TypeError, ValueError) as error:
                self.warning = 'список камер {} з помилкою ({}): камер немає'.format(self.path, error)
                log.warning('%s', self.warning)
                return CameraSetup()

    def save(self, setup):
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            data = dict(setup.to_json(), version=FORMAT_VERSION)
            temporary = self.path + '.tmp'
            with open(temporary, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(temporary, self.path)
