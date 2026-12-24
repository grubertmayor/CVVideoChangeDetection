"""Link quality for the operator (S6.4): good / poor / bad with the reasons, from a LinkStatus.

    quality = LinkQuality(LinkQualitySettings())
    change = quality.update(link.status(), time.perf_counter())   # QualityChange when the shown grade changed
    quality.grade, quality.reasons, quality.text()                 # «Зв'язок поганий: RTT 900 мс, втрати 12 %»

Metrics (each with a poor and a bad threshold, LinkQualitySettings): the vehicle HEARTBEAT age, the silence
(time since the last message of the vehicle: an outage is bad within quality_silence_bad_s +
quality_worse_hold_s), the loss over the last 10 s, the RTT median and p95, the longest gap between vehicle
messages in the last 10 s, and the estimated command age at the robot (RTT median / 2 + half a send period:
UDP, measured in S6.3). A metric leaves a level only when it is quality_hysteresis (a share) below its
threshold. The grade shown is the worst metric's; a worse grade is shown after quality_worse_hold_s, a
better one after quality_better_hold_s (no flapping, as the S3.0 journal debounce). Qt-free, not
thread-safe: one caller (teleop's send thread).
"""
import dataclasses

from robot.link import LinkState
from robot.settings import LinkQualitySettings

GOOD, POOR, BAD = 'good', 'poor', 'bad'
LEVEL = {GOOD: 0, POOR: 1, BAD: 2}
GRADE_TEXT = {GOOD: "Зв'язок добрий", POOR: "Зв'язок поганий", BAD: "Зв'язок дуже поганий"}

# metric -> (settings prefix, text for the reason)
METRICS = (
    ('silence', 'quality_silence', 'тиша {:.1f} с'),
    ('heartbeat', 'quality_hb', 'HEARTBEAT {:.1f} с тому'),
    ('rtt', 'quality_rtt', 'RTT {:.0f} мс'),
    ('loss', 'quality_loss', 'втрати {:.0f} %'),
    ('rtt95', 'quality_rtt95', 'RTT p95 {:.0f} мс'),
    ('gap', 'quality_gap', 'обрив {:.1f} с за 10 с'),
    ('command_age', 'quality_cmd_age', 'вік команди ~{:.0f} мс'),
)
MS = ('rtt', 'rtt95', 'command_age')
# the loss share counts only from this many packets in the window: right after connecting 9 lost of 71 (13 %)
# on the 2 % `mid` profile graded the link bad (measured, S6.4); ~5 s of telemetry at the default rates
LOSS_MIN_PACKETS = 100


@dataclasses.dataclass(frozen=True)
class Reason:
    metric: str
    grade: str
    value: float
    text: str


@dataclasses.dataclass(frozen=True)
class QualityChange:
    old: str
    new: str
    reasons: tuple
    text: str


def metric_values(status, now=None, control_rate_hz=40.0):
    """{metric: value or None} from a LinkStatus (None: not known, not graded)."""
    if status.state not in (LinkState.CONNECTED, LinkState.DEGRADED, LinkState.LOST):
        return {}
    rtt = getattr(status, 'rtt_median_s', None)
    return {
        'silence': getattr(status, 'rx_silence_s', None),
        'heartbeat': getattr(status, 'heartbeat_age_s', None),
        'loss': (getattr(status, 'loss_window', None)
                 if (getattr(status, 'rx_window_packets', None) or 0) >= LOSS_MIN_PACKETS else None),
        'rtt': rtt,
        'rtt95': getattr(status, 'rtt_p95_s', None),
        'gap': getattr(status, 'rx_gap_max_window_s', None),
        'command_age': None if rtt is None else rtt / 2 + 0.5 / control_rate_hz,
    }


class LinkQuality:
    def __init__(self, settings=None, control_rate_hz=40.0):
        self.settings = (settings or LinkQualitySettings()).validate()
        self.control_rate_hz = control_rate_hz
        self._levels = {}                     # metric -> its level with hysteresis
        self.grade = None                     # shown (None before the first update with a link)
        self.reasons = ()
        self._candidate, self._candidate_since = None, None

    def _metric_level(self, metric, prefix, value):
        s = self.settings
        poor, bad = s.threshold(prefix, 'poor'), s.threshold(prefix, 'bad')
        keep = 1.0 - s.quality_hysteresis
        prev = self._levels.get(metric, GOOD)
        if value >= bad or (prev == BAD and value >= bad * keep):
            level = BAD
        elif value >= poor or (prev in (POOR, BAD) and value >= poor * keep):
            level = POOR
        else:
            level = GOOD
        self._levels[metric] = level
        return level

    def evaluate(self, status, now=None):
        """(worst level now, reasons sorted worst first) without the hold."""
        values = metric_values(status, now, self.control_rate_hz)
        if not values:
            return None, ()
        reasons = []
        for metric, prefix, fmt in METRICS:
            value = values.get(metric)
            if value is None:
                continue
            level = self._metric_level(metric, prefix, value)
            if level != GOOD:
                shown = value * 1000 if metric in MS else value * 100 if metric == 'loss' else value
                reasons.append(Reason(metric, level, value, fmt.format(shown)))
        reasons.sort(key=lambda r: -LEVEL[r.grade])
        worst = reasons[0].grade if reasons else GOOD
        if worst == GOOD and values.get('rtt') is None and status.state != LinkState.LOST:
            return None, ()                  # «good» needs an RTT: right after connecting `bad` looked good
        if status.state == LinkState.LOST and worst != BAD:
            worst = BAD
            # S7 C1: LOST means silence (no message at all); the HEARTBEAT age stays its own reason
            reasons.insert(0, Reason('silence', BAD, getattr(status, 'rx_silence_s', None) or 0.0, "зв'язок втрачено"))
        return worst, tuple(reasons)

    def update(self, status, now):
        """Evaluate and apply the hold; a QualityChange when the shown grade changed, else None."""
        candidate, reasons = self.evaluate(status, now)
        if candidate is None:
            self._candidate = self._candidate_since = None
            return None
        if self.grade is None:                       # the first grade is shown at once
            self.grade, self.reasons = candidate, reasons
            return QualityChange(None, candidate, reasons, self.text())
        if candidate == self.grade:
            self.reasons = reasons
            self._candidate = self._candidate_since = None
            return None
        if candidate != self._candidate:
            self._candidate, self._candidate_since = candidate, now
        hold = (self.settings.quality_worse_hold_s if LEVEL[candidate] > LEVEL[self.grade]
                else self.settings.quality_better_hold_s)
        if now - self._candidate_since < hold:
            return None
        old = self.grade
        self.grade, self.reasons = candidate, reasons
        self._candidate = self._candidate_since = None
        return QualityChange(old, candidate, reasons, self.text())

    def text(self):
        """«Зв'язок поганий: RTT 900 мс, втрати 12 %» (the two main reasons)."""
        if self.grade is None:
            return None
        main = ', '.join(r.text for r in self.reasons[:2])
        return GRADE_TEXT[self.grade] + (': ' + main if main and self.grade != GOOD else '')
