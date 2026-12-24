"""S12 P1: the video values of each backend + transport pair, in one place.

The user picks a backend (PyAV, FFmpeg through OpenCV, GStreamer) and a transport (TCP, UDP) for each camera; the
values tuned for exactly that pair are used by themselves at every open, reconnect and switch. A value the user
changed belongs to that pair only (``settings['video_pairs'][pair][key]``); the others keep their recommended
values. Only video values live here: never the robot, the detector, the camera URL, the transport or the backend.

    settings = video_pairs.apply(settings, 'pyav', 'udp')     # a copy: the pair's values under their usual keys
    video_pairs.recommended('gstreamer', 'tcp')                # the table row
"""

BACKENDS = ('pyav', 'ffmpeg', 'gstreamer')
TRANSPORTS = ('tcp', 'udp')
BACKEND_NAMES = {'pyav': 'PyAV', 'ffmpeg': 'FFmpeg', 'gstreamer': 'GStreamer'}
SETTINGS_KEY = 'video_pairs'           # {pair: {key: value}}: the user's own values, per pair

# Today's values (before S12 T1) where a pair had its own hard-coded or default value. T1 changes rows only where
# the bench showed a gain; a row without one keeps these (marked in docs/s12_progress.md).
RECOMMENDED = {
    'pyav-tcp': {'rtsp_latency_guard_ms': 600, 'rtsp_catchup_timeout_s': 5.0},
    'pyav-udp': {'rtsp_udp_max_delay_ms': 100, 'rtsp_udp_reorder_queue': 64, 'rtsp_udp_buffer_kb': 4096},
    'ffmpeg-tcp': {'rtsp_latency_guard_ms': 600},
    'ffmpeg-udp': {'rtsp_udp_max_delay_ms': 200, 'rtsp_udp_reorder_queue': 0, 'rtsp_udp_buffer_kb': 2048},
    'gstreamer-tcp': {'gst_latency_ms': 0, 'gst_drop_on_latency': True, 'rtsp_latency_guard_ms': 600},
    'gstreamer-udp': {'gst_latency_ms': 0, 'gst_drop_on_latency': True},
}
PAIR_KEYS = tuple(sorted({key for row in RECOMMENDED.values() for key in row}))


def pair_name(backend, transport):
    """'pyav-udp'; None for a pair without its own values (SRT, an unknown backend)."""
    name = '{}-{}'.format(backend, transport)
    return name if name in RECOMMENDED else None


def pair_title(backend, transport):
    """«PyAV · UDP» for the window."""
    return '{} · {}'.format(BACKEND_NAMES.get(backend, backend), str(transport).upper())


def recommended(backend, transport):
    return dict(RECOMMENDED.get(pair_name(backend, transport), {}))


def own_values(settings, backend, transport):
    """The values the user changed for this pair (a copy)."""
    name = pair_name(backend, transport)
    pairs = settings.get(SETTINGS_KEY) or {}
    return dict(pairs.get(name) or {}) if name else {}


def values(settings, backend, transport):
    """The pair's values in use: the user's own over the recommended ones."""
    out = recommended(backend, transport)
    out.update({k: v for k, v in own_values(settings, backend, transport).items() if k in out})
    return out


def apply(settings, backend, transport):
    """A copy of ``settings`` with the pair's values under their usual keys (the capture code reads those)."""
    out = dict(settings)
    out.update(values(settings, backend, transport))
    return out


def set_own(settings, backend, transport, key, value):
    """The user changed ``key`` for this pair: a new settings dict (other pairs untouched)."""
    name = pair_name(backend, transport)
    if name is None or key not in RECOMMENDED[name]:
        raise KeyError('{} is not a value of the pair {}'.format(key, pair_title(backend, transport)))
    pairs = {p: dict(v) for p, v in (settings.get(SETTINGS_KEY) or {}).items()}
    if value == RECOMMENDED[name][key]:
        pairs.get(name, {}).pop(key, None)
    else:
        pairs.setdefault(name, {})[key] = value
    out = dict(settings)
    out[SETTINGS_KEY] = {p: v for p, v in pairs.items() if v}
    return out


def reset(settings, backend, transport):
    """«Повернути рекомендовані» for the shown pair only."""
    name = pair_name(backend, transport)
    pairs = {p: dict(v) for p, v in (settings.get(SETTINGS_KEY) or {}).items() if p != name}
    out = dict(settings)
    out[SETTINGS_KEY] = pairs
    return out


def describe(settings, backend, transport):
    """«PyAV · UDP: rtsp_udp_max_delay_ms=100, ...» for the log line of an open."""
    vals = values(settings, backend, transport)
    return '{}: {}'.format(pair_title(backend, transport),
                           ', '.join('{}={}'.format(k, vals[k]) for k in sorted(vals)) or 'без власних значень')
