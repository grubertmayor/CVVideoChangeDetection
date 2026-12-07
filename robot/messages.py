"""MessageLog: every message a MavLink receives, with its arrival time, for tools and tests.

    log = MessageLog(link)                      # subscribes before link.start()
    hb = log.wait('HEARTBEAT', lambda m: m.get_srcSystem() == 1, timeout=3)
    log.since(t0, 'ATTITUDE', src=(1, 1)); log.latest('SYS_STATUS'); log.rate('ATTITUDE', 2.0)

Times are time.perf_counter() (on Windows with Python 3.12 time.monotonic ticks in 15.6 ms steps).
"""
import threading
import time


class MessageTimeout(AssertionError):
    """No matching message in time (an AssertionError so tests report it as a failure)."""


class MessageLog:
    def __init__(self, link, keep=None):
        """keep: the newest messages kept (None = all; a long-running tool should set it)."""
        self._lock = threading.Lock()
        self._messages = []
        self._latest = {}                       # (src or None, type) -> newest message
        self._keep = keep
        self.unsubscribe = link.subscribe('message', self._on_message)

    def _on_message(self, msg, t):
        mtype = msg.get_type()
        src = (msg.get_srcSystem(), msg.get_srcComponent())
        with self._lock:
            self._messages.append((t, msg))
            if self._keep is not None and len(self._messages) > self._keep * 2:
                del self._messages[:-self._keep]
            self._latest[(src, mtype)] = msg
            self._latest[(None, mtype)] = msg

    def since(self, t0, mtype=None, src=None):
        with self._lock:
            return [(t, m) for t, m in self._messages
                    if t >= t0 and (mtype is None or m.get_type() == mtype)
                    and (src is None or (m.get_srcSystem(), m.get_srcComponent()) == src)]

    def wait(self, mtype, cond=lambda m: True, timeout=3.0, since=None, src=None):
        t0 = time.perf_counter() if since is None else since
        deadline = time.perf_counter() + timeout
        while True:
            for _t, m in self.since(t0, mtype, src):
                if cond(m):
                    return m
            if time.perf_counter() >= deadline:
                raise MessageTimeout('no {} within {} s'.format(mtype, timeout))
            time.sleep(0.01)

    def latest(self, mtype, src=None):
        """The newest message of a type (from `src` = (sysid, compid) when given), or None."""
        with self._lock:
            return self._latest.get((src, mtype))

    def rate(self, mtype, seconds, src=None):
        t0 = time.perf_counter()
        time.sleep(seconds)
        return len(self.since(t0, mtype, src)) / seconds
