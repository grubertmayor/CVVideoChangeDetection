"""S10 U2: STOP from anywhere in Windows: the Pause key (user decision), registered with RegisterHotKey.

Space cannot be global (it would stop working in every other program while Frameguard runs), so Space is STOP only
inside the window; Pause is STOP everywhere. Windows posts WM_HOTKEY to the registering (GUI) thread's queue; Qt's
event dispatcher shows every message to the native event filters first, where this filter calls `on_hotkey`.

    hotkey = GlobalHotkey(lambda: actions.stop(*STOP_PAUSE))
    hotkey.register()          # False (and `error` in words) when another program holds Pause, or not Windows
    ...
    hotkey.unregister()

Not Windows, or the key taken: STOP still works with Space and the button; the caller journals `error`.
"""
import ctypes
from ctypes import wintypes
import itertools
import logging
import sys

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication

log = logging.getLogger(__name__)

WM_HOTKEY = 0x0312
VK_PAUSE = 0x13
MOD_NOREPEAT = 0x4000
KEY_NAME = 'Pause'
_ids = itertools.count(0xB000)            # application hotkey ids: 0x0000-0xBFFF


class _Msg(ctypes.Structure):
    _fields_ = [('hwnd', ctypes.c_void_p), ('message', ctypes.c_uint), ('wParam', ctypes.c_size_t),
                ('lParam', ctypes.c_ssize_t), ('time', ctypes.c_uint), ('pt_x', ctypes.c_long),
                ('pt_y', ctypes.c_long)]


class _Filter(QAbstractNativeEventFilter):
    def __init__(self, owner):
        super().__init__()
        self._owner = owner

    def nativeEventFilter(self, event_type, message):
        try:
            # message is a shiboken VoidPtr of size 0: bool() of it is False, int() is the MSG address
            address = int(message) if message is not None else 0
            if bytes(event_type) == b'windows_generic_MSG' and address:
                msg = _Msg.from_address(address)
                if (msg.message == WM_HOTKEY and msg.wParam == self._owner.hotkey_id and self._owner.registered
                        and (msg.hwnd or None) == self._owner.hwnd):
                    self._owner.fire()
                    return True, 0
        except (ValueError, TypeError, OSError) as error:
            log.warning('global hotkey: unreadable native message: %s', error)
        return False, 0


class GlobalHotkey:
    def __init__(self, on_hotkey, vk=VK_PAUSE):
        self.on_hotkey = on_hotkey
        self.vk = vk
        self.hotkey_id = next(_ids)
        self.registered = False
        self.error = ''
        self.fired = 0
        self._filter = None
        self.hwnd = None

    def register(self, hwnd=None):
        """hwnd: the main window. WM_HOTKEY then goes to that window, so it also arrives while Windows runs a
        modal loop of its own (moving the window, a native file dialog), which drops thread messages. Without a
        window (or when Windows refuses it, e.g. the offscreen test platform) the key is bound to the thread."""
        if sys.platform != 'win32':
            self.error = 'глобальна клавіша {} є лише у Windows'.format(KEY_NAME)
            return False
        app = QCoreApplication.instance()
        if app is None:
            self.error = 'немає QApplication'
            return False
        user32 = ctypes.windll.user32
        user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
        self.hwnd = hwnd or None
        if self.hwnd and not user32.IsWindow(wintypes.HWND(self.hwnd)):
            self.hwnd = None
        if not user32.RegisterHotKey(self.hwnd, self.hotkey_id, MOD_NOREPEAT, self.vk):
            code = ctypes.GetLastError()
            self.error = ('клавішу {} уже зайняла інша програма (Windows, код {}): СТОП — Пробілом у вікні або '
                          'кнопкою'.format(KEY_NAME, code))
            log.warning('RegisterHotKey(%s) failed: %s', KEY_NAME, code)
            return False
        self._filter = _Filter(self)
        app.installNativeEventFilter(self._filter)
        self.registered = True
        self.error = ''
        return True

    def fire(self):
        self.fired += 1
        try:
            self.on_hotkey()
        except Exception as error:            # a failing handler must not break the Qt event loop
            log.error('global STOP hotkey handler failed: %s', error)

    def unregister(self):
        if not self.registered:
            return
        self.registered = False
        ctypes.windll.user32.UnregisterHotKey(wintypes.HWND(self.hwnd) if self.hwnd else None, self.hotkey_id)
        app = QCoreApplication.instance()
        if app is not None and self._filter is not None:
            app.removeNativeEventFilter(self._filter)
        self._filter = None
