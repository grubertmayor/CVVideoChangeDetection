"""S12 P1: the video values of each backend + transport pair, in one place.

The user picks a backend (PyAV, FFmpeg through OpenCV, GStreamer) and a transport (TCP, UDP) for each camera; the
values tuned for exactly that pair are used by themselves at every open, reconnect and switch. A value the user
changed belongs to that pair only (``settings['video_pairs'][pair][key]``); the others keep their recommended
values. Only video values live here: never the robot, the detector, the camera URL, the transport or the backend.

    settings = video_pairs.apply(settings, 'pyav', 'udp')     # a copy: the pair's values under their usual keys
    video_pairs.recommended('gstreamer', 'tcp')                # the table row
"""

import json

BACKENDS = ('pyav', 'ffmpeg', 'gstreamer')
TRANSPORTS = ('tcp', 'udp')
BACKEND_NAMES = {'pyav': 'PyAV', 'ffmpeg': 'FFmpeg', 'gstreamer': 'GStreamer'}
SETTINGS_KEY = 'video_pairs'           # JSON {pair: {key: value}}: the user's own values, per pair

# Today's values (before S12 T1) where a pair had its own hard-coded or default value. T1 changes rows only where
# the bench showed a gain; a row without one keeps these (marked in docs/s12_progress.md).
RECOMMENDED = {
    'pyav-tcp': {'rtsp_latency_guard_ms': 600, 'rtsp_catchup_timeout_s': 5.0},
    'pyav-udp': {'rtsp_udp_max_delay_ms': 100, 'rtsp_udp_reorder_queue': 64, 'rtsp_udp_buffer_kb': 4096},
    'ffmpeg-tcp': {'rtsp_latency_guard_ms': 600},
    # S12 T1 [ПРИПУЩЕННЯ]: OpenCV's FFmpeg is the same RTSP demuxer as PyAV: PyAV's UDP values (were 200 ms, 0 = no
    # reordering, a fixed 2048 KB buffer); the model keeps packet order, so the bench shows only the cost (none)
    'ffmpeg-udp': {'rtsp_udp_max_delay_ms': 100, 'rtsp_udp_reorder_queue': 64, 'rtsp_udp_buffer_kb': 4096},
    'gstreamer-tcp': {'gst_latency_ms': 0, 'gst_drop_on_latency': True, 'rtsp_latency_guard_ms': 600},
    'gstreamer-udp': {'gst_latency_ms': 0, 'gst_drop_on_latency': True},
}
PAIR_KEYS = tuple(sorted({key for row in RECOMMENDED.values() for key in row}))
# the defaults of the one common value before S12 P1 (a saved value equal to one of these was never the user's own)
OLD_DEFAULTS = {'rtsp_latency_guard_ms': 600, 'rtsp_catchup_timeout_s': 5.0, 'rtsp_udp_buffer_kb': 4096,
                'gst_latency_ms': 0, 'gst_drop_on_latency': True}
PAIRS = tuple((b, t) for b in BACKENDS for t in TRANSPORTS)
# what a pair's capture gets for a pair key it does not own (the parameters' defaults): the window mirrors an edited
# value into its common key, and another pair must never read it
NOT_OWNED = dict(OLD_DEFAULTS, rtsp_udp_max_delay_ms=100, rtsp_udp_reorder_queue=64)


def _all_own(settings):
    """{pair: {key: value}} from the stored JSON (a dict is taken as it is; anything unreadable: none)."""
    raw = settings.get(SETTINGS_KEY) or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    return {p: dict(v) for p, v in raw.items() if p in RECOMMENDED and isinstance(v, dict)}


def _dump(pairs):
    return json.dumps({p: v for p, v in sorted(pairs.items()) if v}, sort_keys=True, ensure_ascii=False)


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
    return dict(_all_own(settings).get(name) or {}) if name else {}


def values(settings, backend, transport):
    """The pair's values in use: the user's own over the recommended ones."""
    out = recommended(backend, transport)
    out.update({k: v for k, v in own_values(settings, backend, transport).items() if k in out})
    return out


def apply(settings, backend, transport):
    """A copy of ``settings`` with the pair's values under their usual keys (the capture code reads those)."""
    out = dict(settings)
    if pair_name(backend, transport) is not None:
        out.update(NOT_OWNED)
    out.update(values(settings, backend, transport))
    return out


def set_own(settings, backend, transport, key, value):
    """The user changed ``key`` for this pair: a new settings dict (other pairs untouched)."""
    name = pair_name(backend, transport)
    if name is None or key not in RECOMMENDED[name]:
        raise KeyError('{} is not a value of the pair {}'.format(key, pair_title(backend, transport)))
    pairs = _all_own(settings)
    if value == RECOMMENDED[name][key]:
        pairs.get(name, {}).pop(key, None)
    else:
        pairs.setdefault(name, {})[key] = value
    out = dict(settings)
    out[SETTINGS_KEY] = _dump(pairs)
    return out


def reset(settings, backend, transport):
    """«Повернути рекомендовані» for the shown pair only."""
    name = pair_name(backend, transport)
    pairs = {p: v for p, v in _all_own(settings).items() if p != name}
    out = dict(settings)
    out[SETTINGS_KEY] = _dump(pairs)
    return out


def migrate(settings, backend, transport):
    """Old settings with one common value per key: a value that differs from its old default was the user's own and
    goes to the pair selected in those settings (unless that pair already has its own); the other pairs use their
    recommended values. Returns (new settings, [moved keys])."""
    name = pair_name(backend, transport)
    if name is None:
        return dict(settings), []
    own = own_values(settings, backend, transport)
    moved = [k for k in RECOMMENDED[name] if k in OLD_DEFAULTS and k in settings and k not in own
             and settings[k] != OLD_DEFAULTS[k]]
    out = dict(settings)
    for key in moved:
        out = set_own(out, backend, transport, key, settings[key])
    return out, moved


def summary(settings, backend, transport, label=lambda key: key):
    """«PyAV · UDP: <label> 100 (за замовчуванням), ...» for the window."""
    vals, rec = values(settings, backend, transport), recommended(backend, transport)
    parts = ['{} {}{}'.format(label(k), _text(vals[k]), ' (за замовчуванням)' if vals[k] == rec[k] else ' (ваше)')
             for k in sorted(vals)]
    return '{}: {}'.format(pair_title(backend, transport), '; '.join(parts))


def _text(value):
    return ('так' if value else 'ні') if isinstance(value, bool) else '{:g}'.format(value)


def describe(settings, backend, transport):
    """«PyAV · UDP: rtsp_udp_max_delay_ms=100, ...» for the log line of an open."""
    vals = values(settings, backend, transport)
    return '{}: {}'.format(pair_title(backend, transport),
                           ', '.join('{}={}'.format(k, vals[k]) for k in sorted(vals)) or 'без власних значень')
