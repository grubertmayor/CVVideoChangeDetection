"""Output dropouts while driving by RC override (S6.8.4): when and why a robot output fell to trim although we sent
a stick value.

    watch = DropoutWatch(mapping, params)        # the RcMapping in use, the robot's parameters (vehicle_config)
    for event in watch.update(sample):           # Sample every ~0.1 s (teleop: sent PWM, RcMonitor, link)
        journal(event.text)

A dropout: fresh SERVO_OUTPUT_RAW (younger than FRESH_S) shows every output of a mapped channel at its SERVOn_TRIM
while our last PWM for that channel is off its trim, after the outputs already followed this stick deflection (so
the round trip after the stick leaves the centre, ~1 s on a bad link, is not one). Reported when it ends, with its length and the cause:
- 'loop': our own sending stalled (the last RC override older than LOOP_STALL_S);
- 'failsafe': a link gap (no message from the robot) of at least RC_FS_TIMEOUT x FAILSAFE_SHARE ended within
  RECENT_GAP_S before it: the robot's RC failsafe sent the masked outputs (SERVO_RC_FS_MSK) to trim;
- 'override': the robot's RC input (RC_CHANNELS) is not what we sent: the override did not arrive / was overridden;
- 'rc_dz': what we sent is inside the channel's RCn_DZ: ArduPilot itself outputs trim (RCINnScaled);
- 'unknown': messages from the robot kept arriving: maybe only packets to the robot were lost.
S6.9.3 (robot1 2026-12-12: «вхід RC1 1532 ≠ надіслано 1518: override не дійшов», 121 ms, the stick going back to
the centre): RC_CHANNELS arrives at 10 Hz, so its input may be one of our earlier values: 'override' only when the
input is none of what we sent within the sample's age plus RECENT_SENT_S; then 1518 inside RC1_DZ 30 is 'rc_dz'
(ArduPilot gives trim).
A gap of at least RC_FS_TIMEOUT while we sent a non-trim value is reported too (kind 'gap'): over a symmetric gap no
telemetry shows the trim, and our overrides restore the outputs before the next SERVO_OUTPUT_RAW, so a dropout
during the gap itself is never seen.
"""
import dataclasses

from robot.rc_monitor import SAME_US, outputs_of

FRESH_S = 0.5
RECENT_SENT_S = 0.3               # S6.9.3: an RC_CHANNELS input equal to what we sent this recently is ours
LOOP_STALL_S = 0.2
FAILSAFE_SHARE = 0.9
RECENT_GAP_S = 2.0
CAUSE_TEXT = {'loop': 'наш цикл не надсилав {stall:.0f} мс',
              'failsafe': 'обрив {gap:.0f} мс ≥ RC_FS_TIMEOUT {fs:.1f} с → RC failsafe → trim',
              'override': 'вхід RC{rc} {rc_in} ≠ надіслано {sent}: override не дійшов або його перекрито',
              'rc_dz': 'надіслано {sent} — у мертвій зоні RC{rc}_DZ {dz} (ArduPilot дає trim)',
              'unknown': 'причина невідома: пакети від робота йшли (можливо, губились лише пакети до робота)'}


@dataclasses.dataclass(frozen=True)
class Sample:
    t: float
    sent: dict = None             # {rc: pwm} our last RC override (None: not sending)
    sent_age_s: float = None
    rc_in: dict = None            # RC_CHANNELS {rc: pwm}
    rc_age_s: float = None
    servo: dict = None            # SERVO_OUTPUT_RAW {output: pwm}
    servo_age_s: float = None
    link: str = None
    rx_silence_s: float = None
    rtt_s: float = None


@dataclasses.dataclass(frozen=True)
class Event:
    kind: str                     # dropout / gap
    t: float
    text: str
    rc: int = None
    output: int = None
    cause: str = None
    duration_s: float = None


class DropoutWatch:
    def __init__(self, mapping, params):
        self.mapping = mapping
        self.params = params or {}
        self.outputs = {c.rc: [o for o, _kind in outputs_of(self.params, c.rc)] for c in mapping.channels}
        self.trim_in = {c.rc: c.pwm_trim for c in mapping.channels}
        self._sent_history = []       # S6.9.3: (t, {rc: pwm}) of the last FRESH_S + RECENT_SENT_S
        self.fs_timeout = float(self.params.get('RC_FS_TIMEOUT', 1.0) or 1.0)
        self._active = {}             # rc -> (start t, cause, cause text, output)
        self._followed = set()        # rc whose outputs were seen off trim since the stick left the centre
        self._gap = None              # (start t, peak silence t, sent non-trim during it)
        self._last_gap = None         # (end t, length s)

    def _out_trim(self, out):
        return int(round(self.params.get('SERVO{}_TRIM'.format(out), 1500) or 1500))

    def active_causes(self):
        return {rc: cause for rc, (_t, cause, _text, _o) in self._active.items()}

    def _driving(self, s):
        return bool(s.sent) and any(abs(pwm - self.trim_in.get(rc, pwm)) > SAME_US for rc, pwm in s.sent.items())

    def _track_gap(self, s):
        events = []
        silence = s.rx_silence_s
        if silence is None:
            return events
        if silence >= 0.3:
            start = s.t - silence
            if self._gap is None:
                self._gap = [start, self._driving(s)]
            else:
                self._gap[0] = min(self._gap[0], start)
                self._gap[1] = self._gap[1] or self._driving(s)
        elif self._gap is not None:
            start, driving = self._gap
            length = (s.t - silence) - start
            self._gap = None
            self._last_gap = (s.t - silence, length)
            if driving and length >= self.fs_timeout:
                events.append(Event('gap', s.t, ('обрив {:.0f} мс ≥ RC_FS_TIMEOUT {:.1f} с під час руху: виходи '
                                                  'робота, мабуть, падали в нейтраль (RC failsafe), потім знову '
                                                  'сигнал').format(length * 1000, self.fs_timeout)))
        return events

    def _cause(self, s, rc):
        if s.sent_age_s is not None and s.sent_age_s > LOOP_STALL_S:
            return 'loop', CAUSE_TEXT['loop'].format(stall=s.sent_age_s * 1000)
        if self._last_gap is not None and s.t - self._last_gap[0] <= RECENT_GAP_S and \
                self._last_gap[1] >= self.fs_timeout * FAILSAFE_SHARE:
            return 'failsafe', CAUSE_TEXT['failsafe'].format(gap=self._last_gap[1] * 1000, fs=self.fs_timeout)
        sent = s.sent[rc]
        rc_in = (s.rc_in or {}).get(rc)
        if rc_in is not None and (s.rc_age_s is None or s.rc_age_s <= FRESH_S) and not self._ours(s, rc, rc_in):
            return 'override', CAUSE_TEXT['override'].format(rc=rc, rc_in=rc_in, sent=sent)
        dz = int(round(self.params.get('RC{}_DZ'.format(rc), 0) or 0))
        if dz and abs(sent - self.trim_in[rc]) <= dz:
            return 'rc_dz', CAUSE_TEXT['rc_dz'].format(rc=rc, sent=sent, dz=dz)
        return 'unknown', CAUSE_TEXT['unknown']

    def _ours(self, s, rc, rc_in):
        """S6.9.3: rc_in is a value we sent within the RC_CHANNELS sample's age + RECENT_SENT_S."""
        since = s.t - (s.rc_age_s or 0.0) - RECENT_SENT_S
        return any(abs(sent.get(rc, -10000) - rc_in) <= SAME_US for t, sent in self._sent_history if t >= since)

    def update(self, s):
        """Events (Event) this sample ends: dropouts with their length and cause, gaps while driving."""
        if s.sent:
            self._sent_history.append((s.t, dict(s.sent)))
            keep = s.t - FRESH_S - RECENT_SENT_S
            while self._sent_history and self._sent_history[0][0] < keep:
                self._sent_history.pop(0)
        events = self._track_gap(s)
        fresh = s.servo is not None and (s.servo_age_s is None or s.servo_age_s <= FRESH_S)
        if not fresh:
            return events                           # nothing new about the outputs: dropouts stay as they are
        for rc, outs in self.outputs.items():
            sent = (s.sent or {}).get(rc)
            known = [o for o in outs if o in s.servo]
            off_trim = sent is not None and abs(sent - self.trim_in[rc]) > SAME_US
            at_trim = bool(known) and all(abs(s.servo[o] - self._out_trim(o)) <= SAME_US for o in known)
            if not off_trim:
                self._followed.discard(rc)
            elif known and not at_trim:
                self._followed.add(rc)
            dropped = off_trim and at_trim and rc in self._followed
            if dropped and rc not in self._active:
                cause, text = self._cause(s, rc)
                self._active[rc] = (s.t, cause, text, known[0])
            elif not dropped and rc in self._active:
                start, cause, text, out = self._active.pop(rc)
                length = s.t - start
                events.append(Event('dropout', s.t, 'вихід RC{} (вихід {}) упав у нейтраль на {:.0f} мс: {}'.format(
                    rc, out, length * 1000, text), rc=rc, output=out, cause=cause, duration_s=length))
        return events
