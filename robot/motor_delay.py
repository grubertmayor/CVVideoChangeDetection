"""Stick -> motor output delay (S7 C4): proof that our commands reach the motors, and how late.

    delay = MotorDelay(motors=(1, 2))   # SERVOn outputs of the motors; () = any output
    delay.on_sent(t, magnitude)         # every command we send: 0 = neutral, 1 = full stick (any axis)
    delay.on_servo(t, {output: pwm})    # every SERVO_OUTPUT_RAW, t = its arrival
    delay.summary()                     # DelaySummary: count, p50 / p95 / max, missed; .text()

A move starts when the command leaves neutral (|magnitude| > MOVE) after being neutral; it is answered by the first
SERVO_OUTPUT_RAW after it in which a motor output differs from its neutral value (the last one seen while the
command was neutral) by more than OUTPUT_US. The delay is as seen here: our send -> the robot -> its output loop ->
the next SERVO_OUTPUT_RAW (up to 1 / its rate) -> back to us, so it includes the return trip. A move with no
answer within MAX_WAIT_S counts as missed. Pure, thread-safe.
"""
import collections
import dataclasses
import statistics
import threading

MOVE = 0.15                        # command magnitude above which the stick is "moved"
OUTPUT_US = 30                     # a motor output this far from neutral has answered
MAX_WAIT_S = 3.0                   # no answer this long after a move: missed
KEEP = 500                         # delays kept for the summary


@dataclasses.dataclass(frozen=True)
class DelaySummary:
    count: int
    p50_s: float = None
    p95_s: float = None
    max_s: float = None
    missed: int = 0
    servo_seen: bool = False

    def text(self):
        if not self.servo_seen:
            return 'затримка стік → вихід мотора: SERVO_OUTPUT_RAW не надходить (вихід не видно)'
        if not self.count:
            if self.missed:
                return ('затримка стік → вихід мотора: вихід не змінився після {} рухів стіка (команди не доходять '
                        'до моторів або мотори не на цих виходах)'.format(self.missed))
            return 'затримка стік → вихід мотора: ще не було руху стіка'
        text = 'затримка стік → вихід мотора: p50 {:.0f} мс, p95 {:.0f} мс, макс {:.0f} мс ({} рухів)'.format(
            self.p50_s * 1000, self.p95_s * 1000, self.max_s * 1000, self.count)
        if self.missed:
            text += '; без відповіді {}'.format(self.missed)
        return text


def _quantile(values, q):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


class MotorDelay:
    def __init__(self, motors=()):
        self.motors = tuple(motors)
        self._lock = threading.Lock()
        self._neutral_cmd = True
        self._neutral_out = None         # {output: pwm} last seen while the command was neutral
        self._move_t = None
        self._delays = collections.deque(maxlen=KEEP)
        self._missed = 0
        self._servo_seen = False

    def set_motors(self, motors):
        with self._lock:
            self.motors = tuple(motors)

    def _expire(self, t):
        """Under the lock: a move with no output change for MAX_WAIT_S is missed, also when no SERVO_OUTPUT_RAW
        comes any more (else the miss is never counted and no new move starts)."""
        if self._move_t is not None and t - self._move_t > MAX_WAIT_S:
            self._missed += 1
            self._move_t = None
            return True
        return False

    def on_sent(self, t, magnitude):
        moved = abs(magnitude or 0.0) > MOVE
        with self._lock:
            self._expire(t)
            if moved and self._neutral_cmd and self._move_t is None and self._neutral_out is not None:
                self._move_t = t
            self._neutral_cmd = not moved

    def on_servo(self, t, outputs):
        with self._lock:
            self._servo_seen = True
            watched = {o: v for o, v in outputs.items() if not self.motors or o in self.motors}
            if self._move_t is not None and not self._expire(t):
                if self._neutral_out and any(abs(v - self._neutral_out.get(o, v)) > OUTPUT_US
                                               for o, v in watched.items()):
                    self._delays.append(t - self._move_t)
                    self._move_t = None
            if self._neutral_cmd and self._move_t is None:
                self._neutral_out = watched

    def summary(self):
        with self._lock:
            delays, missed, seen = list(self._delays), self._missed, self._servo_seen
        if not delays:
            return DelaySummary(0, missed=missed, servo_seen=seen)
        return DelaySummary(len(delays), statistics.median(delays), _quantile(delays, 0.95), max(delays), missed, seen)
