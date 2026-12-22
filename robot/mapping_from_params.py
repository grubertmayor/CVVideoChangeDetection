"""S9.3: the RC drive mapping guessed from the robot's parameters, without moving a wheel (Qt-free).

    result = from_params(params, aux_rc=())        # ParamsMapping
    result.no_mapping_needed                        # rover motor functions: the autopilot drives them (MANUAL_CONTROL)
    result.candidates                               # up to 3 Candidate, best first: mapping, confidence, reasons
    result.unknown, result.excluded                 # channels left out, in words

What it reads: SERVOn_FUNCTION (51-66 RCINn raw, 140-155 RCINnScaled, 1 RCPassThru; rover motor functions 26 / 70 / 73
/ 74), SERVOn_REVERSED, RCn_MIN / TRIM / MAX, RCMAP_THROTTLE / RCMAP_ROLL (RCMAP_YAW), RCn_OPTION and MODE_CH (special
channels: never a wheel), FRAME_CLASS, PILOT_STEER_TYPE, MOT_STR_THR_MIX where present, how the pass-through outputs pair
up (one input on two outputs, reversed pairs), and the user functions' channels (S8, excluded).

Candidates (each with a score -> confidence висока >= 3, середня 2, низька <= 1, and its reasons in Ukrainian):
- direct: throttle = RCMAP_THROTTLE, steering = RCMAP_ROLL, when both pass through. +2 both pass through; +1 RCMAP set
  away from the ArduPilot defaults (3 / 1: the defaults may simply never have been set — said so); +1 no other usable
  pass-through channel; -1 per tank hint (-2 with the default RCMAP: weak evidence).
- tank: the usable channels split left / right (an input that drives two outputs is one side; a reversed output pairs
  with a straight one). +1 two or more channels; +2 one input on two outputs (each side's motors); +1 reversed pairs;
  +1 RCMAP channels not both passing through (direct impossible).
- direct swapped (throttle and steering exchanged) as a low third when direct is possible.
RCMAP set away from the defaults and a tank hint at once -> «суперечливі ознаки»: every candidate drops to низька.
SERVOn_REVERSED counts only on scaled pass-throughs (a raw RCINn ignores it: said so, not counted). PWM ranges come from RCn_MIN / TRIM / MAX (a raw
pass-through copies the input PWM to the output unchanged, so the RC range is the range the ESC gets); reverse flags stay
off (SERVOn_REVERSED does not act on a raw pass-through), the dead band is never guessed (stand check / manual).
The candidate's mapping is source 'params', not verified: the operator's «так» saves it (S8.0), the check is recommended.
"""
import dataclasses

from robot import vehicle_config as vc
from robot.rc_override import DIRECT, TANK, ChannelMap, RcMapping, _param_pwm

HIGH, MEDIUM, LOW = 'висока', 'середня', 'низька'
DEFAULT_RCMAP = (3, 1)                      # ArduPilot RCMAP_THROTTLE, RCMAP_ROLL defaults
ROVER_FUNCTIONS = {26: 'GroundSteering', 70: 'Throttle', 73: 'ThrottleLeft', 74: 'ThrottleRight'}
MAX_CANDIDATES = 3
SOURCE = 'params'


@dataclasses.dataclass(frozen=True)
class Candidate:
    mapping: RcMapping
    confidence: str
    reasons: tuple
    score: int = 0

    def text(self):
        """«direct: газ RC3; кермо RC1 — впевненість середня: ...» (one line for the console)."""
        return '{} — впевненість {}: {}'.format(self.mapping.describe(), self.confidence, '; '.join(self.reasons))


@dataclasses.dataclass(frozen=True)
class ParamsMapping:
    candidates: tuple = ()
    no_mapping_needed: bool = False
    why: str = ''                           # no candidate / no mapping needed: why, in words
    unknown: tuple = ()                     # «RC5, RC6 теж виходять на виходи 3, 4 — роль невідома: ...»
    excluded: tuple = ()                    # «RC7: RC7_OPTION 153 (спеціальна функція)»

    @property
    def best(self):
        return self.candidates[0] if self.candidates else None

    def lines(self):
        """Ukrainian lines for robot_setup --from-params / teleop: the candidates numbered, then what is unknown."""
        if self.no_mapping_needed or not self.candidates:
            return [self.why] + list(self.excluded)
        out = ['{}. {}'.format(i, c.text()) for i, c in enumerate(self.candidates, 1)]
        return out + list(self.unknown) + list(self.excluded)


def _int(params, name, default=None):
    value = params.get(name)
    if value is None:
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _outputs(params):
    """{rc: [(output, scaled, reversed)]} of the pass-through outputs, and the rover motor outputs."""
    rcs, motors = {}, []
    for out in range(1, vc.N_SERVO + 1):
        f = _int(params, 'SERVO{}_FUNCTION'.format(out), 0)
        rev = bool(_int(params, 'SERVO{}_REVERSED'.format(out), 0))
        if f in ROVER_FUNCTIONS:
            motors.append((out, ROVER_FUNCTIONS[f]))
        elif f == vc.FUNC_RC_PASSTHRU:
            rcs.setdefault(out, []).append((out, False, rev))
        elif vc.FUNC_RCIN1 <= f < vc.FUNC_RCIN1 + vc.N_RC:
            rcs.setdefault(f - vc.FUNC_RCIN1 + 1, []).append((out, False, rev))
        elif vc.FUNC_RCIN1_SCALED <= f < vc.FUNC_RCIN1_SCALED + vc.N_RC:
            rcs.setdefault(f - vc.FUNC_RCIN1_SCALED + 1, []).append((out, True, rev))
    return rcs, motors


def _outs_text(outs):
    return ', '.join(str(o[0]) for o in outs)


def _channel(params, rc, role):
    return ChannelMap(rc, role, *_param_pwm(params, rc))


def _confidence(score):
    return HIGH if score >= 3 else MEDIUM if score == 2 else LOW


def from_params(params, aux_rc=()):
    """ParamsMapping from {name: value} (pure). aux_rc: channels of the saved user functions (S8, never a wheel)."""
    params = params or {}
    rcs, motors = _outputs(params)
    if motors:
        return ParamsMapping(no_mapping_needed=True, why='схема не потрібна: мотори на функціях ровера ({}), автопілот '
                             'сам керує ними (MANUAL_CONTROL)'.format(', '.join('вихід {} {}'.format(o, n)
                                                                               for o, n in motors)))
    if not rcs:
        return ParamsMapping(why='жоден вихід не є прохідним каналом RC: схему з параметрів не визначити (перевірка на '
                                 'підставці або вручну)')
    excluded, usable = [], {}
    mode_ch = _int(params, 'MODE_CH')
    for rc in sorted(rcs):
        option = _int(params, 'RC{}_OPTION'.format(rc), 0)
        if rc in set(aux_rc or ()):
            excluded.append('RC{}: збережена додаткова функція (S8), не колесо'.format(rc))
        elif option:
            excluded.append('RC{}: RC{}_OPTION {} (спеціальна функція), не колесо'.format(rc, rc, option))
        elif mode_ch and rc == mode_ch:
            excluded.append('RC{}: MODE_CH (перемикач режимів), не колесо'.format(rc))
        else:
            usable[rc] = rcs[rc]
    if not usable:
        return ParamsMapping(why='усі прохідні канали — спеціальні: колеса не знайдено', excluded=tuple(excluded))
    thr = _int(params, 'RCMAP_THROTTLE', DEFAULT_RCMAP[0])
    steer = _int(params, 'RCMAP_ROLL', DEFAULT_RCMAP[1])
    defaults = (thr, steer) == DEFAULT_RCMAP
    doubled = [rc for rc, outs in usable.items() if len(outs) >= 2]
    # SERVOn_REVERSED acts on a scaled pass-through only (a raw RCINn copies the PWM as it is): a hint only there
    scaled = [o for outs in usable.values() for o in outs if o[1]]
    reversed_pair = len(usable) >= 2 and any(o[2] for o in scaled) and any(not o[2] for o in scaled)
    raw_reversed = [o[0] for outs in usable.values() for o in outs if o[2] and not o[1]]
    tank_hints = []
    if doubled:
        tank_hints.append('{} — кожен на двох виходах ({}): схоже на сторони з двома моторами'.format(
            ', '.join('RC{}'.format(rc) for rc in doubled), '; '.join(_outs_text(usable[rc]) for rc in doubled)))
    if reversed_pair and not doubled:
        tank_hints.append('є реверсовані й прямі виходи (SERVOn_REVERSED): схоже на ліву й праву сторони')
    frame = _int(params, 'FRAME_CLASS')
    steer_type = _int(params, 'PILOT_STEER_TYPE')
    notes = []
    if frame not in (None, 1):
        notes.append('FRAME_CLASS {} (не ровер)'.format(frame))
    if steer_type:
        notes.append('PILOT_STEER_TYPE {}'.format(steer_type))
    if raw_reversed:
        notes.append('SERVO{}_REVERSED на прямому проході RC нічого не змінює (ArduPilot копіює PWM як є): не '
                     'враховано'.format('/'.join(str(o) for o in raw_reversed)))

    candidates = []
    direct_ok = thr in usable and steer in usable and thr != steer
    if direct_ok:
        score, reasons = 2, ['RCMAP_THROTTLE {} і RCMAP_ROLL {}, обидва канали виходять на виходи {} і {}{}'.format(
            thr, steer, _outs_text(usable[thr]), _outs_text(usable[steer]),
            ' без змішування' if not any(o[1] for o in usable[thr] + usable[steer]) else ' (масштабовані)')]
        if defaults:
            reasons.append('RCMAP — заводські значення (3 / 1): їх могли й не налаштовувати')
        else:
            score += 1
            reasons.append('RCMAP змінено із заводських: схему налаштовували')
        others = sorted(set(usable) - {thr, steer})
        if not others:
            score += 1
            reasons.append('інших прохідних каналів немає')
        score -= len(tank_hints) * (2 if defaults else 1)     # defaults are weak evidence against tank hints
        candidates.append(Candidate(RcMapping(DIRECT, (_channel(params, thr, 'throttle'),
                                                       _channel(params, steer, 'steering')), source=SOURCE),
                                    None, tuple(reasons + notes), score))
    if len(usable) >= 2:
        chans = sorted(usable)
        if doubled and len(doubled) >= 2:
            left, right = doubled[:1], doubled[1:2]
        elif reversed_pair:
            left = [rc for rc in chans if not usable[rc][0][2]]
            right = [rc for rc in chans if usable[rc][0][2]]
        else:
            half = (len(chans) + 1) // 2
            left, right = chans[:half], chans[half:]
        if left and right:
            score, reasons = 1, ['ліві {}, праві {} (поділ каналів)'.format(
                ', '.join('RC{}'.format(r) for r in left), ', '.join('RC{}'.format(r) for r in right))]
            if doubled:
                score += 2
            if reversed_pair:
                score += 1
            reasons += tank_hints
            if not direct_ok:
                score += 1
                reasons.append('RCMAP_THROTTLE {} / RCMAP_ROLL {} не обидва прохідні: direct неможливий'.format(
                    thr, steer))
            else:
                score -= 1
            channels = tuple(_channel(params, rc, 'left') for rc in left) + tuple(
                _channel(params, rc, 'right') for rc in right)
            candidates.append(Candidate(RcMapping(TANK, channels, source=SOURCE), None, tuple(reasons + notes), score))
    if direct_ok:
        candidates.append(Candidate(RcMapping(DIRECT, (_channel(params, steer, 'throttle'),
                                                       _channel(params, thr, 'steering')), source=SOURCE),
                                    None, ('газ і кермо навпаки: на випадок, якщо RCMAP не відповідає проводці',), 0))
    conflict = direct_ok and bool(tank_hints) and not defaults    # both kinds set up on purpose
    out = []
    for c in sorted(candidates, key=lambda c: -c.score)[:MAX_CANDIDATES]:
        confidence = LOW if conflict else _confidence(c.score)
        reasons = c.reasons + (('суперечливі ознаки: є ознаки і direct, і tank',) if conflict else ())
        out.append(dataclasses.replace(c, confidence=confidence, reasons=reasons))
    used = set(rc for ch in out[0].mapping.channels for rc in [ch.rc]) if out else set()
    rest = sorted(set(usable) - used)
    unknown = ()
    if rest:
        unknown = ('{} теж {} на виходи {} — роль невідома: не використано у схемі'.format(
            ', '.join('RC{}'.format(r) for r in rest), 'виходить' if len(rest) == 1 else 'виходять',
            ', '.join(_outs_text(usable[r]) for r in rest)),)
    if not out:                   # one usable channel: neither direct nor tank
        return ParamsMapping(why='для коліс лишився лише {} (газу й керму потрібні два канали): схему з параметрів не '
                                 'визначити (перевірка на підставці або --manual)'.format(
                                     ', '.join('RC{}'.format(r) for r in sorted(usable))), excluded=tuple(excluded))
    return ParamsMapping(tuple(out), unknown=unknown, excluded=tuple(excluded))
