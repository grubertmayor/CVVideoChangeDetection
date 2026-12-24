"""Load GStreamer (PyGObject) from the pixi environment and report what is missing.

Python started without environment activation does not have ``Library\\bin``
on PATH, and GObject introspection loads ``gstreamer-1.0-0.dll`` through the
plain DLL search, so the directory is put on PATH before ``gi`` is imported.
See docs/gstreamer_setup.md.
"""

import logging
import os
import sys
import threading
from dataclasses import dataclass, field

LOG = logging.getLogger('gst_support')

SETUP_DOC = 'docs/gstreamer_setup.md'
REQUIRED_ELEMENTS = (
    'rtspsrc', 'rtph264depay', 'h264parse', 'rtph265depay', 'h265parse',
    'videoconvert', 'appsink', 'avdec_h264', 'avdec_h265',
)
# Decoders by preference. Quick Sync last: it held 18 frames (1.1 s at 16 fps) of a stream that does not say how many
# frames it reorders, and has no property against it (S13 A7, tools/gst_decoder_bench).
HARDWARE_DECODERS = {
    'h264': ('d3d11h264dec', 'nvh264dec', 'd3d12h264dec', 'qsvh264dec'),
    'h265': ('d3d11h265dec', 'nvh265dec', 'd3d12h265dec', 'qsvh265dec'),
}
SOFTWARE_DECODERS = {'h264': ('avdec_h264',), 'h265': ('avdec_h265',)}


@dataclass(frozen=True)
class GstStatus:
    available: bool
    message: str
    version: str = ''
    missing: tuple = ()
    decoders: dict = field(default_factory=dict)   # codec -> installed decoder names, preferred first


_lock = threading.Lock()
_cached = None
_gst = None
_dll_directory = None


def reset_cache():
    global _cached
    with _lock:
        _cached = None


def _library_bin():
    return os.path.join(sys.prefix, 'Library', 'bin')


def _import_gst():
    global _dll_directory
    library_bin = _library_bin()
    if os.path.isfile(os.path.join(library_bin, 'gstreamer-1.0-0.dll')):
        path = os.environ.get('PATH', '')
        if library_bin.lower() not in path.lower().split(os.pathsep):
            os.environ['PATH'] = library_bin + os.pathsep + path
        if hasattr(os, 'add_dll_directory') and _dll_directory is None:
            _dll_directory = os.add_dll_directory(library_bin)
    import gi
    gi.require_version('Gst', '1.0')
    gi.require_version('GstApp', '1.0')
    gi.require_version('GstVideo', '1.0')
    gi.require_version('GstSdp', '1.0')
    # GstApp: appsink methods; GstVideo: VideoInfo; GstSdp: rtspsrc 'on-sdp' must hand
    # over a typed SDPMessage (loaded later, it arrives as an opaque GBoxed)
    from gi.repository import Gst, GstApp, GstSdp, GstVideo  # noqa: F401
    Gst.init(None)
    return Gst


def gst():
    """The initialised Gst module (raises if unavailable; check gstreamer_status() first)."""
    status = gstreamer_status()
    if not status.available:
        raise RuntimeError(status.message)
    return _gst


def gstreamer_status():
    """Probe once per process: is the GStreamer backend usable, and if not, what is missing.

    The first call imports gi and scans the plugin registry (can take seconds):
    call it off the UI thread first.
    """
    global _cached, _gst
    with _lock:
        if _cached is not None:
            return _cached
        try:
            Gst = _import_gst()
        except (ImportError, ValueError, OSError, RuntimeError) as error:
            LOG.warning('GStreamer is unavailable: %s', error)
            _cached = GstStatus(
                False,
                'GStreamer недоступний: не знайдено PyGObject/GStreamer ({}). '
                'Див. {}.'.format(error, SETUP_DOC),
            )
            return _cached
        except Exception as error:   # GLib.GError from a missing DLL is not an ImportError
            LOG.warning('GStreamer failed to initialise: %s', error)
            _cached = GstStatus(
                False,
                'GStreamer недоступний: PyGObject не зміг завантажити GStreamer ({}). '
                'Див. {}.'.format(error, SETUP_DOC),
            )
            return _cached
        missing = tuple(name for name in REQUIRED_ELEMENTS if Gst.ElementFactory.find(name) is None)
        decoders = {
            codec: tuple(name for name in HARDWARE_DECODERS[codec] + SOFTWARE_DECODERS[codec]
                         if Gst.ElementFactory.find(name) is not None)
            for codec in HARDWARE_DECODERS
        }
        version = Gst.version_string()
        if missing:
            message = 'GStreamer {}: бракує елементів {}. Див. {}.'.format(
                version, ', '.join(missing), SETUP_DOC)
            LOG.warning('GStreamer is missing elements: %s', ', '.join(missing))
        else:
            message = '{}; декодери H.264: {}'.format(version, ', '.join(decoders['h264']))
        _gst = Gst
        _cached = GstStatus(not missing, message, version, missing, decoders)
        return _cached
