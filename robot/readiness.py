"""Readiness before a ride (S6.10.6): one block «Готовність до поїздки», a line per check with ✓ / ⚠ / ✗ and why.

Informational only: it adds no ARM rule (the existing ones stay where they are). Pure: Facts in, Lines out, so the
console (teleop on connect, before the first ARM, the R key) and a later UI show the same thing.
"""
import dataclasses

from robot import vehicle_config as vc

OK, WARN, BAD = '✓', '⚠', '✗'
TITLE = 'Готовність до поїздки'
RTT_WARN_S = 0.3                  # RTT p95 above: ⚠ (the link-quality grade, S6.4, says more)
LOSS_WARN = 0.05                  # loss in the last window above: ⚠
FOREIGN_RECENT_S = 30.0           # another program's control commands count when seen this recently


@dataclasses.dataclass(frozen=True)
class Facts:
    link_state: str = None        # LinkState.value
    rtt_p95_s: float = None
    loss: float = None            # 0..1, last window
    method: str = None            # ControlPlan.method: manual_control / rc_override / wait / blocked / None
    plan_why: str = None          # wait / blocked: why
    arm_refused: str = None       # ControlPlan.arm_refused: ARM refused now, and why (S6.9.1)
    ack_needed: str = None        # ControlPlan.ack_needed: a «так» the operator still owes (S6.7.4, S6.8.5)
    mapping: object = None        # RcMapping in use (rc_override), None
    audit: object = None          # link_loss_audit.Audit, None = not read yet
    acked: bool = False           # the operator accepted the link-loss risk (critical audit)
    battery_level: str = None     # ok / low / critical / None
    battery_text: str = None      # «12.1 V 80 %» or the warning
    receiver: str = None          # rc_monitor.receiver_text(); None = not known
    receiver_count: int = None    # RC_CHANNELS.chancount; None = not known
    foreign: tuple = ()           # (sysid, compid, kind) of another program's control commands (S6.9.3)
    joystick: bool = False        # connected
    joystick_name: str = None
    arm_switch: bool = False      # SF in the ARM position now
    arm_needs_reset: bool = False  # SF must go to DISARM first (a device just appeared)
    sticks_centred: bool = True
    tailscale: object = None      # tailscale.TailscalePath (S6.6; kept for callers that have only that)
    tunnel: object = None         # tunnel.TunnelPath (S7 V1): Tailscale / WireGuard / none; None = not checked
    aux: tuple = None             # S8.4: (configured, unverified) user functions of this robot; None = not read
    motor_delay: object = None    # S7 C4: motor_delay.DelaySummary; None = not measured


@dataclasses.dataclass(frozen=True)
class Line:
    mark: str
    name: str
    text: str

    def __str__(self):
        return '  {} {}: {}'.format(self.mark, self.name, self.text)


def _link(f):
    if f.link_state is None:
        return Line(BAD, 'зв’язок', 'ще немає')
    rtt = 'RTT p95 {}'.format('—' if f.rtt_p95_s is None else '{:.0f} мс'.format(f.rtt_p95_s * 1000))
    loss = 'втрати {}'.format('—' if f.loss is None else '{:.1f} %'.format(f.loss * 100))
    text = '{}, {}, {}'.format(f.link_state, rtt, loss)
    if f.link_state not in ('CONNECTED', 'DEGRADED'):
        return Line(BAD, 'зв’язок', text)
    if f.link_state == 'DEGRADED':
        return Line(WARN, 'зв’язок', text + ' — нестабільний')
    if (f.rtt_p95_s is not None and f.rtt_p95_s > RTT_WARN_S) or (f.loss is not None and f.loss > LOSS_WARN):
        return Line(WARN, 'зв’язок', text + ' — повільний або з втратами')
    return Line(OK, 'зв’язок', text)


def _method(f):
    if f.method in (vc.MANUAL_CONTROL, vc.RC_OVERRIDE):
        text = vc.METHOD_TEXT[f.method]
        if f.arm_refused:
            return Line(BAD, 'спосіб керування', '{} — ARM заборонено: {}'.format(text, f.arm_refused))
        if f.ack_needed:
            return Line(WARN, 'спосіб керування', '{} — {}'.format(text, f.ack_needed))
        return Line(OK, 'спосіб керування', text)
    if f.method == 'blocked':
        return Line(BAD, 'спосіб керування', 'заблоковано: {}'.format(f.plan_why or '?'))
    return Line(WARN, 'спосіб керування', f.plan_why or 'читаю конфігурацію робота')


def _mapping(f):
    if f.method == vc.MANUAL_CONTROL:
        return Line(OK, 'мапінг RC', 'не потрібен (функції ровера)')
    if f.method != vc.RC_OVERRIDE:
        return Line(WARN, 'мапінг RC', 'ще невідомо (спосіб керування не визначено)')
    m = f.mapping
    if m is None:
        return Line(BAD, 'мапінг RC', 'немає: pixi run robot_setup <робот> (перевірка на підставці)')
    text = '{} ({})'.format(m.describe(), m.origin())
    if m.verified:
        return Line(OK, 'мапінг RC', text)
    if m.source == 'guess':           # S8.0 (verified returned above): the program's guess: the stand check or the operator's «так»
        return Line(BAD, 'мапінг RC', text + ' — ARM заборонено: перевірка на підставці або «так» у консолі')
    return Line(WARN, 'мапінг RC', text + ' — дуже рекомендовано robot_setup <робот> --check')    # S8.0: ARM allowed


def _audit(f):
    a = f.audit
    if a is None:
        return Line(WARN, 'обрив зв’язку', 'аудит ще не готовий (параметри читаються)')
    if a.level == 'safe':
        return Line(OK, 'обрив зв’язку', 'безпечно: ' + a.text)
    if a.level == 'rearm':                         # S12 B4: stops, then needs a new ARM: a warning, not a block
        return Line(WARN, 'обрив зв’язку', '{} — P у teleop або pixi run robot_audit'.format(a.text))
    if a.level == 'critical':
        tail = ' (ризик підтверджено)' if f.acked else ''
        return Line(BAD, 'обрив зв’язку', 'КРИТИЧНО{}: {} — P у teleop або pixi run robot_audit'.format(tail, a.text))
    return Line(WARN, 'обрив зв’язку', 'невідомо: {} — перевірте на підставці, що робот зупиняється сам'.format(a.text))


def _battery(f):
    text = f.battery_text or 'немає даних'
    if f.battery_level == 'ok':
        return Line(OK, 'батарея', text)
    if f.battery_level == 'critical':
        return Line(BAD, 'батарея', text)
    return Line(WARN, 'батарея', text if f.battery_level == 'low' else text + ' (рівень ще не визначено)')


def _receiver(f):
    if f.receiver_count is None:
        return Line(WARN, 'радіоприймач', 'невідомо (RC_CHANNELS не надходить)')
    if f.receiver_count:
        return Line(WARN, 'радіоприймач', '{}: тримайте стіки пульта в центрі'.format(f.receiver))
    return Line(OK, 'радіоприймач', '{}: після обриву діє failsafe (рядок «обрив зв’язку»)'.format(f.receiver))


def _foreign(f):
    if not f.foreign:
        return Line(OK, 'інша програма керування', 'не видно')
    who = ', '.join('sysid {} compid {} ({})'.format(s, c, k) for s, c, k in f.foreign)
    return Line(BAD, 'інша програма керування', who + ': її команди перекривають наші — закрийте її')


def _joystick(f):
    if not f.joystick:
        return Line(BAD, 'пульт', 'не підключено')
    name = f.joystick_name or 'підключено'
    if f.arm_switch or f.arm_needs_reset:
        return Line(WARN, 'пульт', '{}; SF у положенні ARM: спершу DISARM, потім ARM'.format(name))
    if not f.sticks_centred:
        return Line(WARN, 'пульт', '{}; SF DISARM; стіки не в центрі'.format(name))
    return Line(OK, 'пульт', '{}; SF DISARM; стіки в центрі'.format(name))


def _tunnel(f):
    """S7 V1: whatever tunnel carries the robot's traffic (robot/tunnel.py), not only Tailscale."""
    from robot.tunnel import TunnelPath
    p = f.tunnel
    if p is None and f.tailscale is not None and f.tailscale.kind != 'not_tailnet':
        p = TunnelPath.from_tailscale(f.tailscale)
    if p is None:
        return Line(OK, 'тунель', 'не визначено / не перевіряється')
    mark, text = p.readiness()
    return Line(mark, 'тунель', text)


def _aux(f):
    if f.aux is None:
        return Line(OK, 'додаткові функції', 'ще не прочитано')
    configured, unverified = f.aux
    if not configured:
        return Line(OK, 'додаткові функції', 'не налаштовано (pixi run robot_aux <робот> discover)')
    text = '{} налаштовано, {} не перевірено'.format(configured, unverified)
    if unverified:
        return Line(WARN, 'додаткові функції', text + ': pixi run robot_aux <робот> check НАЗВА')
    return Line(OK, 'додаткові функції', text)


def _motor_delay(f):
    """S7 C4: do our commands reach the motors (SERVO_OUTPUT_RAW), and how late."""
    d = f.motor_delay
    name = 'стік → мотор'
    if d is None:
        return Line(OK, name, 'не вимірюється')
    text = d.text().split(': ', 1)[1]
    if d.count and not d.missed:
        return Line(OK, name, text)
    if d.missed or not d.servo_seen:
        return Line(WARN, name, text)
    return Line(OK, name, text)


CHECKS = (_link, _method, _mapping, _audit, _battery, _receiver, _foreign, _joystick, _tunnel, _aux, _motor_delay)


def readiness(facts):
    """[Line] in a fixed order: link, control method, mapping, link-loss audit, battery, receiver, another program,
    joystick, tunnel (S7 V1), user functions (S8.4), stick -> motor delay (S7 C4)."""
    return [check(facts) for check in CHECKS]


def text_lines(lines):
    """The console block: the title with the counts, then a line per check."""
    bad, warn = sum(x.mark == BAD for x in lines), sum(x.mark == WARN for x in lines)
    verdict = 'усе гаразд' if not bad and not warn else 'проблем {}, попереджень {}'.format(bad, warn)
    return ['{} ({}):'.format(TITLE, verdict)] + [str(x) for x in lines]
