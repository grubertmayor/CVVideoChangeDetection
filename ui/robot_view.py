"""S10 U4: what the window shows of the robot process' status (Qt-free, pure): the top bar's robot chips, the HUD's
lines and the readiness lines' places in the Робот tab.

A status is the dict of robot.teleop_process (`{"ev": "status", ...}`); None = the robot is not connected.
"""
OK, WARN, BAD, OFF = 'ok', 'warn', 'bad', 'off'
LIVE = ('CONNECTED', 'DEGRADED')
REDETECT_AFTER_S = 10.0            # «Визначити підключення знову» after this long without a connection

# Робот tab steps (U5): the readiness lines and the top bar chips lead there
STEP_PROFILE, STEP_LINK, STEP_REMOTE, STEP_FAILSAFE, STEP_WHEELS, STEP_FUNCTIONS, STEP_PARAMS = (
    'profile', 'link', 'remote', 'failsafe', 'wheels', 'functions', 'params')
STEPS = (STEP_PROFILE, STEP_LINK, STEP_REMOTE, STEP_FAILSAFE, STEP_WHEELS, STEP_FUNCTIONS, STEP_PARAMS)
STEP_TITLES = {STEP_PROFILE: 'Профіль', STEP_LINK: 'Зв’язок', STEP_REMOTE: 'Пульт', STEP_FAILSAFE: 'Безпека обриву',
               STEP_WHEELS: 'Схема коліс', STEP_FUNCTIONS: 'Функції і кнопки', STEP_PARAMS: 'Параметри керування'}
READINESS_STEP = {'зв’язок': STEP_LINK, 'спосіб керування': STEP_WHEELS, 'мапінг RC': STEP_WHEELS,
                  'обрив зв’язку': STEP_FAILSAFE, 'батарея': STEP_PARAMS, 'радіоприймач': STEP_FAILSAFE,
                  'інша програма керування': STEP_LINK, 'пульт': STEP_REMOTE, 'тунель': STEP_LINK,
                  'додаткові функції': STEP_FUNCTIONS, 'стік → мотор': STEP_LINK}
CHIP_STEP = {'link': STEP_LINK, 'remote': STEP_REMOTE, 'arm': STEP_WHEELS, 'battery': STEP_PARAMS}


def _ms(value):
    return '' if value is None else ' · {:.0f} мс'.format(value)


def link_chip(status):
    """«Зв'язок: …»: LOST only when the link says so (S7 C1: 3 s of total silence); short flaps yellow, counted."""
    if status is None:
        return "● Зв'язок: —", OFF
    state = status.get('link')
    if state == 'LOST':
        return "● Зв'язок: ВТРАЧЕНО", BAD
    if state not in LIVE:
        if not status.get('connected_ever') and (status.get('since_start_s') or 0) >= REDETECT_AFTER_S:
            return "● Зв'язок: не підключено", BAD
        return "● Зв'язок: підключаю…", WARN
    flaps = status.get('flaps') or 0
    if state == 'DEGRADED' or flaps:
        return "● Зв'язок: нестаб.{}{}".format(' ×{}'.format(flaps) if flaps else '',
                                                     _ms(status.get('rtt_ms'))), WARN
    quality = status.get('quality')
    word = {'good': 'добрий', 'poor': 'поганий', 'bad': 'дуже поганий'}.get(quality, 'є')
    return "● Зв'язок: {}{}".format(word, _ms(status.get('rtt_ms'))), (OK if quality in (None, 'good') else WARN)


def remote_chip(status):
    if status is None:
        return '● Пульт: —', OFF
    if not status.get('joystick'):
        return '● Пульт: немає', BAD
    return '● Пульт: {}'.format(status.get('joystick_name') or 'є'), OK


def arm_chip(status):
    from robot.teleop_process import control_armed
    if status is None or status.get('link') not in LIVE + ('LOST',):
        return 'ARM —', OFF
    armed = status.get('armed')
    mode = status.get('mode') or '—'
    stale = '?' if status.get('armed_stale') else ''
    if armed:
        return 'ARM ■ ОЗБРОЄНО{} · {}'.format(stale, mode), BAD
    if control_armed(status):
        return 'ARM ■ ПРОГРАМНИЙ ARM · {}'.format(mode), BAD     # RC override: the sticks drive, autopilot disarmed
    if armed is False:
        return 'ARM □ НЕ ОЗБРОЄНО{} · {}'.format(stale, mode), OK
    return 'ARM ? · {}'.format(mode), WARN


def battery_chip(status):
    if status is None or status.get('battery_v') is None:
        return '', OFF
    text = '🔋 {:.1f} В'.format(status['battery_v']).replace('.', ',')
    if status.get('battery_pct') is not None:
        text += ' {:.0f} %'.format(status['battery_pct'])
    level = status.get('battery_level')
    return text, BAD if level == 'critical' else WARN if level == 'low' else OK


def record_chip(status, video_time=''):
    """``video_time``: how long «Запис відео» runs, '' when it does not."""
    ride = status is not None and bool(status.get('recording'))
    if video_time:
        return '● ЗАПИС {}ВІДЕО {}'.format('ПОЇЗДКИ Й ' if ride else '', video_time), BAD
    return ('● ЗАПИС', BAD) if ride else ('', OFF)


def robot_chips(status, video_time=''):
    return {'link': link_chip(status), 'remote': remote_chip(status), 'arm': arm_chip(status),
            'battery': battery_chip(status), 'record': record_chip(status, video_time)}


def needs_redetect(status):
    """After REDETECT_AFTER_S without ever connecting: offer «Визначити підключення знову» (never a transport switch
    during the session: the operator chooses)."""
    return (status is not None and not status.get('connected_ever') and status.get('link') not in LIVE
            and (status.get('since_start_s') or 0) >= REDETECT_AFTER_S)


def hud_lines(status, video_text=''):
    """[(text, kind)] for the HUD, top to bottom; kind: ok / warn / bad / info. The stick bars are drawn apart."""
    lines = []
    if video_text:
        lines.append((video_text, 'info'))
    if status is None:
        lines.append(('робот не підключений', 'info'))
        return lines
    text, state = link_chip(status)
    lines.append((text.replace('● ', ''), state))
    arm, arm_state = arm_chip(status)
    if status.get('reverse'):
        arm += ' | РЕВЕРС'
    lines.append((arm, arm_state if not status.get('reverse') else BAD))
    smooth = status.get('smoothing')
    extra = []
    if smooth:
        extra.append('згладжування {}'.format(smooth))
    if status.get('unverified'):
        extra.append('схема коліс (не перевірено)')
    if extra:
        lines.append((' · '.join(extra), WARN if status.get('unverified') else 'info'))
    if status.get('motor_delay'):
        lines.append(('стік → мотор: {}'.format(status['motor_delay']), 'info'))
    if status.get('aux'):
        lines.append((status['aux'], 'info'))
    battery = status.get('battery_warning')
    if battery:
        lines.append((battery, BAD if status.get('battery_level') == 'critical' else WARN))
    why = status.get('why')
    if why:
        lines.append(('не їде: ' + why, BAD))
    return lines


def readiness_step(name):
    return READINESS_STEP.get(name, STEP_LINK)


def readiness_verdict(lines):
    bad = sum(1 for mark, _n, _t in lines if mark == '✗')
    warn = sum(1 for mark, _n, _t in lines if mark == '⚠')
    if not bad and not warn:
        return 'усе гаразд', OK
    return 'проблем {}, попереджень {}'.format(bad, warn), BAD if bad else WARN
