"""Central registry for every user-facing setting.

The registry is the single source of truth for defaults, limits, UI controls,
tooltips and validation.  Values in ``DEFAULT_SETTINGS`` are derived from it.
"""

import importlib.util
import logging
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Any, Tuple

from motion_confirmer import minimum_confirmed_speed_bodies_per_second

LOG = logging.getLogger('params')


SHOW_NEW_BADGE = True

TRACKER_COMMON = 'COMMON'
TRACKER_SIMPLE = 'SIMPLE'
TRACKER_OCSORT = 'OCSORT'

PIPELINE_ORDER = (
    'Джерело та захоплення',
    'Перевірка битих кадрів',
    'Масштабування',
    'ROI-зони ігнорування',
    'Стабілізація та захист від засвітлення',
    'Попередня обробка',
    'Алгоритм фону',
    'Морфологія',
    'Фільтри блобів',
    'Захист від тіні',
    'Придушення хибних тривог',
    'Трекінг',
    'Тривога та вивід',
    'Продуктивність і діагностика',
)

APPLY_NOTES = {
    'live': '',
    'restarts_model': 'Перезапускає модель, потрібен новий warm-up.',
    'restarts_source': 'Перезапускає джерело; поточний потік буде перевідкрито.',
}


def _clause(text):
    return '{}'.format(text).rstrip(' .')


# S10 U1: what a choice shows on screen (the saved value stays as it is)
OPTION_LABELS = {
    'tracker_type': {'simple': 'простий', 'ocsort': 'OC-SORT'},
    'gsoc_motion_compensation': {0: 'немає', 1: 'Лукас–Канаде'},
    'gst_decoder': {'auto': 'авто', 'hardware': 'апаратний', 'software': 'програмний'},
    'capture_backend': {'pyav': 'PyAV', 'ffmpeg': 'FFmpeg', 'gstreamer': 'GStreamer'},
    'rtsp_transport': {'tcp': 'TCP', 'udp': 'UDP'},
}
# subsection headings on screen (the internal names stay)
SUBSECTION_LABELS = {'Simple': 'Простий трекер'}


def option_label(key, value):
    return OPTION_LABELS.get(key, {}).get(value, str(value))


def value_text(spec, value):
    """A value as the operator reads it: так / ні for a switch, a choice's label."""
    if spec.type == 'bool':
        return 'так' if value else 'ні'
    if spec.type == 'choice':
        return option_label(spec.key, value)
    return str(value)


def _sentence(text):
    return _clause(text) + '.'


@dataclass(frozen=True)
class ParamSpec:
    key: str
    label: str
    type: str
    default: Any
    min: float
    max: float
    step: float
    unit: str
    group: str
    section: str
    impact: str
    apply_mode: str
    what: str
    increase: str
    decrease: str
    subsection: str = ''
    algorithm: str = 'all'
    new: bool = True
    options: Tuple[Any, ...] = field(default_factory=tuple)
    guessed: bool = False
    note: str = ''
    ui: bool = True
    tracker_class: str = ''
    tracker_reason: str = ''

    @property
    def range_text(self):
        return (
            'Діапазон: {min}-{max} (крок {step}, {unit}). '
            'За замовчуванням: {default}.'
        ).format(
            min=self.min,
            max=self.max,
            step=self.step,
            unit=self.unit,
            default=value_text(self, self.default),
        )

    @property
    def tooltip(self):
        parts = []
        if self.new:
            marker = '[NEW]'
            if self.guessed:
                marker += ' [ПРИПУЩЕННЯ]'
            parts.append(marker + ' ')
        parts.append(_sentence(self.what))
        parts.append(
            'Збільшення: {}. Зменшення: {}.'.format(
                _clause(self.increase),
                _clause(self.decrease),
            )
        )
        parts.append(self.range_text)
        if self.options:
            parts.append(
                'Варіанти: {}.'.format(', '.join(option_label(self.key, item) for item in self.options))
            )
        note = APPLY_NOTES.get(self.apply_mode, '')
        if note:
            parts.append(note)
        if self.note:
            parts.append(self.note)
        return '\n'.join(parts)


# bgslibrary BackgroundSubtractorSuBSENSE.cpp (initialize, apply): OR of the
# raw mask, its flood-filled holes and its eroded MORPH_CLOSE 3x3, then
# cv::medianBlur.  Kernel 9 (DEFAULT_MEDIAN_BLUR_KERNEL_SIZE); for frames of at
# least 320x240 px with an ROI over half the frame, 9 + round(px / 76800),
# odd, at most 13: 9 at 320x240, 11 at 640x360, 13 at 640x480.
SUBSENSE_INTERNAL_FILTER_NOTE = (
    'SuBSENSE уже обробляє свою маску всередині: закриття 3×3, заповнення дірок '
    'і медіанний фільтр 9×9 (при обробці до 320×240 px; 11×11 при 640×360, 13×13 '
    'при 640×480). Ця морфологія діє поверх нього.'
)


def _spec(
    key,
    label,
    type_,
    default,
    minimum,
    maximum,
    step,
    unit,
    what,
    increase,
    decrease,
    section,
    *,
    group='Basic',
    impact='accuracy',
    apply_mode='live',
    subsection='',
    algorithm='all',
    new=False,
    options=(),
    guessed=False,
    note='',
    ui=True,
    tracker_class='',
    tracker_reason='',
):
    return ParamSpec(
        key=key,
        label=label,
        type=type_,
        default=default,
        min=minimum,
        max=maximum,
        step=step,
        unit=unit,
        group=group,
        section=section,
        impact=impact,
        apply_mode=apply_mode,
        what=what,
        increase=increase,
        decrease=decrease,
        subsection=subsection,
        algorithm=algorithm,
        new=new,
        options=tuple(options),
        guessed=guessed,
        note=note,
        ui=ui,
        tracker_class=tracker_class,
        tracker_reason=tracker_reason,
    )


# S7 V2: new settings read RTSP through PyAV when it is installed (pixi run robot_deps), else through FFmpeg
PYAV_MODULE = 'av'                   # a name: tools.presets collects every literal spec-call key by regex
DEFAULT_CAPTURE_BACKEND = 'pyav' if importlib.util.find_spec(PYAV_MODULE) is not None else 'ffmpeg'

_SPECS = (
    # 1. Джерело та захоплення
    _spec(
        'rtsp_transport', 'Транспорт RTSP', 'choice', 'tcp', 0, 1, 1, '',
        'Примусово вибирає TCP або UDP для RTSP-потоку.',
        'TCP надійніший на нестабільній мережі, але має більшу затримку.',
        'UDP менш затримує кадри, але може втрачати пакети.',
        PIPELINE_ORDER[0], group='Advanced', impact='latency',
        apply_mode='restarts_source', options=('tcp', 'udp'), ui=False,
    ),
    _spec(
        'rtsp_open_timeout_s', 'Таймаут відкриття RTSP (с)', 'float', 10.0, 1.0, 30.0, 0.5, 'с',
        'Обмежує час однієї спроби підключення до камери. Вибраний транспорт не змінюється автоматично.',
        'Довше чекає повільну камеру, але затримує повідомлення про помилку.',
        'Швидше повідомляє про помилку, але може не дочекатися відповіді.',
        PIPELINE_ORDER[0], group='Advanced', impact='latency',
        apply_mode='restarts_source', new=True, ui=False,
    ),
    _spec(
        'rtsp_stall_timeout_ms', 'RTSP: таймаут зависання (мс)', 'int', 2000, 500, 10000, 100, 'мс',
        'Скільки чекати новий кадр, перш ніж читання вважається зависшим: таймаут сокета FFmpeg '
        'і читання OpenCV; він також обмежує кожне TCP-з’єднання при відкритті. '
        'Далі — перепідключення (S12: стара сесія лишається, поруч відкривається нова). На UDP камера, що на статичній сцені шле кадри рідше, '
        'ніж цей таймаут, буде перепідключатися.',
        'Більше: рідше зайві перепідключення на повільній мережі, але довше показується застиглий кадр.',
        'Менше: швидше помічає обрив і перепідключається, але на мережі з довгими паузами частіше рве сесію.',
        PIPELINE_ORDER[0], impact='latency', apply_mode='restarts_source', new=True, guessed=True,
        ui=False,  # hand-written row in the IP-camera block, next to the open timeout
    ),
    _spec(
        'rtsp_reconnect_backoff_max_s', 'RTSP: макс. пауза між спробами (с)', 'float', 4.0, 0.5, 30.0, 0.5, 'с',
        'Після обриву застосунок сам перепідключається. S12: спроби не частіше ніж раз на 1.2 с і лише '
        'коли камера відповіла на коротку пробу зв’язку; після невдалих спроб паузи ростуть '
        '0.5 → 1 → 2 → 4 с…, але не довші за це значення.',
        'Більше: менше спроб і навантаження на камеру під час довгого обриву, але повернення '
        'зображення може запізнитися до цієї паузи.',
        'Менше: картинка повертається швидше після короткого обриву, але частіші спроби.',
        PIPELINE_ORDER[0], impact='latency', new=True, guessed=True, ui=False,
    ),
    _spec(
        'rtsp_old_session_keep_s', 'RTSP: тримати стару сесію (с)', 'float', 20.0, 2.0, 60.0, 1.0, 'с',
        'S12: коли кадрів немає довше за таймаут зависання, стара сесія не закривається: поруч '
        'відкривається нова, і перемагає та, що першою дасть чистий кадр. Стара сесія сама '
        'закривається лише після стількох секунд повної тиші (PyAV; GStreamer на UDP). Діапазон 2–60 с, '
        'типово 20 с: довше за найдовший обрив у записах поїздок (15.4 с).',
        'Більше: сесія переживає довші обриви і повертає картинку без нового підключення, але '
        'мертва сесія довше тримає сокет і потік читання.',
        'Менше: мертві сесії закриваються раніше, але після довгого обриву потрібне нове '
        'підключення.',
        PIPELINE_ORDER[0], impact='latency', apply_mode='restarts_source', new=True, guessed=True,
        ui=False,  # hand-written row in the IP-camera block, next to the backoff
    ),
    _spec(
        'rtsp_latency_guard_ms', 'RTSP: поріг відставання потоку (мс)', 'int', 600, 200, 10000, 100, 'мс',
        'Відставання = наскільки час надходження кадрів випередив їхні мітки часу (PTS) від '
        'початку з’єднання. Вище порогу накопичилась черга: потік перевідкривається, щоб '
        'повернутися до найновішого кадру. Діє лише на TCP: на UDP черги немає (запізнілі пакети '
        'відкидаються), і перевідкриття там лише забирало б секунди картинки (S7). З PyAV потік спершу '
        'наздоганяє сам (пропускає кадри до найновішого ключового), перевідкриття — лише якщо не встиг '
        'за «час на наздоганяння». 600 мс (за замовчуванням) (до S7 — 1000).',
        'Більше: рідше перевідкриття, але допускається більша затримка зображення.',
        'Менше: затримка тримається низькою, але на нерівній мережі можливі зайві перевідкриття.',
        PIPELINE_ORDER[0], impact='latency', new=True, guessed=True, ui=False,
    ),
    _spec(
        'rtsp_catchup_timeout_s', 'RTSP: час на наздоганяння (с)', 'float', 5.0, 1.0, 30.0, 0.5, 'с',
        'TCP і PyAV: коли потік відстає більше за поріг відставання, програма пропускає кадри до найновішого '
        'ключового кадру (нічого не розмазується, бо ключовий кадр не залежить від попередніх). Якщо за цей '
        'час відставання не зникло, потік перевідкривається',
        'більше: менше перевідкриттів, але довше можна бачити запізнілу картинку, якщо наздогнати не вдається',
        'менше: швидше перевідкриття, але на нерівному зв’язку частіші зайві перевідкриття (кожне — секунди '
        'без картинки)',
        PIPELINE_ORDER[0], impact='latency', new=True, guessed=True, ui=False,
    ),
    _spec(
        'rtsp_gap_hold', 'PyAV: пропущений кадр = чекати ключовий', 'bool', True, 0, 1, 1, '',
        'PyAV: якщо між двома кадрами (не ключовими) часу більше, ніж 1,5 звичайного кроку, один кадр загубився '
        'дорогою (так робить SRT-шлюз чи інший ретранслятор, коли пакети запізнились) — наступні кадри на нього '
        'посилаються й розмазуються, а FFmpeg їх не позначає. Тоді картинка тримається (затемнена, «втрата '
        'пакетів») до наступного ключового кадру. Стенд SRT, typical480, field-starlink: 516 розмазаних кадрів '
        'з 1329 — усі зловлено, 10 цілих притримано зайве',
        'увімкнено: розмазаних кадрів немає, але після пропуску картинка стоїть до ключового кадру (GOP камери); '
        'камера, що сама змінює частоту кадрів, може зрідка дати зайву паузу',
        'вимкнено: картинка не зупиняється на пропусках, але через ретранслятор можливі розмазані кадри',
        PIPELINE_ORDER[0], impact='both', apply_mode='restarts_source', new=True, guessed=True, ui=False,
    ),
    _spec(
        'capture_backend', 'Бекенд захоплення RTSP', 'choice', DEFAULT_CAPTURE_BACKEND, 0, 2, 1, '',
        'Чим читати RTSP: PyAV (FFmpeg з контролем втрат), FFmpeg (вбудований в OpenCV) або '
        'GStreamer (PyGObject, appsink). PyAV бачить втрачені пакети й помилки декодера: після втрати '
        'показує останній цілий кадр, затемнений, з написом «втрата пакетів · чекаю ключовий кадр» '
        '(через TCP: «пошкоджений кадр від камери» або «затримка потоку»), '
        'доки не прийде цілий ключовий кадр; розмазаний кадр не потрапляє ні на екран, ні в детектор. '
        'FFmpeg з OpenCV битих кадрів не розрізняє. Вибраний бекенд використовується строго, без '
        'автоматичного переходу на інший',
        'PyAV: жодного розмазаного кадру, але після втрати картинка стоїть до наступного ключового '
        'кадру (GOP камери). GStreamer: власний джитер-буфер і вибір апаратного декодера; потребує '
        'встановлення (docs/gstreamer_setup.md)',
        'FFmpeg (OpenCV): картинка не зупиняється, але на втратах показує розмазані кадри',
        PIPELINE_ORDER[0], impact='both', apply_mode='restarts_source', new=True,
        options=('pyav', 'ffmpeg', 'gstreamer'), ui=False,   # hand-written, next to the transport
        note='PyAV ставиться командою pixi run robot_deps. Докладно: docs/weak_link_video.md.',
    ),
    _spec(
        'rtsp_udp_buffer_kb', 'RTSP: буфер прийому UDP (КБ)', 'int', 4096, 256, 32768, 256, 'КБ',
        'Розмір буфера сокета, у який ОС складає UDP-пакети відео, поки програма їх не забрала '
        '(PyAV і FFmpeg, транспорт UDP; своє значення для кожної пари, 4096 КБ за замовчуванням, FFmpeg до S12 мав '
        'фіксовані 2048 КБ). Ключовий кадр приходить пачкою з десятків пакетів; якщо буфер '
        'малий, частина пакетів губиться вже на цьому ПК, а не в мережі',
        'менше власних втрат на великих ключових кадрах і під навантаженням CPU; затримки не додає, '
        'бо читач забирає пакети безперервно',
        'менше пам’яті; нижче ~1 МБ ключовий кадр 720p/1080p може не поміститися',
        PIPELINE_ORDER[0], impact='both', apply_mode='restarts_source', new=True, guessed=True, ui=False,
    ),
    _spec(
        'rtsp_udp_max_delay_ms', 'RTSP UDP: чекати пакет не на місці (мс)', 'int', 100, 0, 1000, 10, 'мс',
        'PyAV і FFmpeg, транспорт UDP (max_delay): скільки чекати пакет, що прийшов не в тому порядку або '
        'загубився, перш ніж віддати кадр без нього. Своє значення для кожної пари бекенд · транспорт '
        '(PyAV · UDP і FFmpeg · UDP 100 мс за замовчуванням; FFmpeg до S12 мав 200 мс)',
        'більше: менше битих кадрів, коли пакети переставляються в мережі, але на стільки ж більша затримка '
        'після кожної втрати',
        'менше: менша затримка; пакет, що спізнився, — битий кадр',
        PIPELINE_ORDER[0], impact='both', apply_mode='restarts_source', new=True, guessed=True, ui=False,
    ),
    _spec(
        'rtsp_udp_reorder_queue', 'RTSP UDP: черга перестановки (пакетів)', 'int', 64, 0, 1000, 8, 'пакетів',
        'PyAV і FFmpeg, транспорт UDP (reorder_queue_size): скільки RTP-пакетів тримати, щоб поставити на місце '
        'переставлені мережею. Своє значення для кожної пари (PyAV · UDP і FFmpeg · UDP 64 за замовчуванням; '
        'FFmpeg до S12 мав 0 — переставлений пакет одразу вважався втраченим)',
        'більше: переставлені пакети частіше стають на місце (у межах «чекати пакет»)',
        'менше: 0 — без перестановки; переставлений пакет одразу вважається загубленим',
        PIPELINE_ORDER[0], impact='both', apply_mode='restarts_source', new=True, guessed=True, ui=False,
    ),
    _spec(
        'gst_latency_ms', 'GStreamer: джитер-буфер (мс)', 'int', 0, 0, 2000, 10, 'мс',
        'Скільки GStreamer (rtspsrc) тримає RTP-пакети, щоб вирівняти нерівну мережу; '
        'запізнілі пакети відкидаються (drop-on-latency).',
        'Більше: менше битих кадрів на мережі з джитером, але на стільки ж мс більша затримка.',
        'Менше: мінімальна затримка; на нерівній мережі пакети, що спізнилися, губляться.',
        PIPELINE_ORDER[0], impact='latency', apply_mode='restarts_source', new=True, guessed=True,
        ui=False,
    ),
    _spec(
        'weak_link_mode', "Слабкий зв'язок", 'bool', False, 0, 1, 1, '',
        "S10 U3: перемикача більше немає. Камера з полів Налаштування → Відео показує SD-потік (поле «SD URL»), "
        "якщо це увімкнено; перемикання — правою кнопкою на камері → «Показати HD / SD». Для списку камер старе "
        "значення переноситься один раз (усі камери SD, додаткові на паузі) і вимикається. Без SD URL "
        "підключення не починається",
        'увімкнено: у рази менший трафік і менше втрат на слабкому зв’язку, але дрібніша картинка',
        'вимкнено: основний потік камери в повній якості',
        PIPELINE_ORDER[0], impact='latency', apply_mode='restarts_source', new=True, ui=False,
    ),
    _spec(
        'srt_latency_ms', 'SRT: затримка буфера (мс)', 'int', 400, 20, 8000, 10, 'мс',
        'Лише для адрес srt://: скільки SRT чекає на повтор втраченого пакета, перш ніж відкинути його. '
        'Правило SRT: щонайменше 3–4 RTT каналу (Starlink ~100 мс RTT → 400 мс). Якщо URL уже має latency=, '
        'діє значення з URL',
        'більше: менше розмазаних і пропущених кадрів на поганому каналі, але на стільки ж більша затримка',
        'менше: менша затримка, але втрачені пакети не встигають повторитись',
        PIPELINE_ORDER[0], impact='latency', apply_mode='restarts_source', new=True, guessed=True, ui=False,
    ),
    _spec(
        'gst_drop_on_latency', 'GStreamer: відкидати запізнілі пакети', 'bool', True, 0, 1, 1, '',
        'rtspsrc drop-on-latency: пакет, що прийшов пізніше за джитер-буфер, відкидається, а не тримає '
        'картинку. Вимкнено: GStreamer чекає на нього, і затримка росте на нерівній мережі',
        'увімкнено: затримка не росте понад джитер-буфер; на поганому зв’язку частіше чекаємо ключовий кадр',
        'вимкнено: менше втрат на мережі з великим джитером, але затримка може накопичуватись',
        PIPELINE_ORDER[0], impact='latency', apply_mode='restarts_source', new=True, guessed=True, ui=False,
    ),
    _spec(
        'gst_retransmission', 'GStreamer: повтор втрачених пакетів (RTX, UDP)', 'bool', False, 0, 1, 1, '',
        'Лише UDP: просить сервер повторно надіслати втрачені RTP-пакети (RFC 4588). Діє, лише якщо сервер '
        '(камера чи ретранслятор) підтримує RTX; на TCP не застосовується. Повтор встигає лише в межах '
        'джитер-буфера (GStreamer: джитер-буфер)',
        'увімкнено: менше втрат при поодиноких пропусках, але потрібен джитер-буфер ≥ RTT і більше трафіку '
        'вгору',
        'вимкнено: найменша затримка; кожна втрата — очікування ключового кадру',
        PIPELINE_ORDER[0], impact='latency', apply_mode='restarts_source', new=True, guessed=True, ui=False,
    ),
    _spec(
        'gst_decoder', 'GStreamer: декодер', 'choice', 'auto', 0, 2, 1, '',
        'Який декодер H.264/H.265 використовує GStreamer: «авто» — програмний (avdec), а апаратний лише коли '
        'програмного немає; «апаратний» — лише апаратний; «програмний» — лише avdec. Справжня затримка '
        'декодера, який зараз працює, показана під цим рядком.',
        'Апаратний: менше навантаження CPU, але деякі декодери притримують кадри (Quick Sync — до 18 кадрів, '
        'тобто понад 1 с при 16 к/с).',
        'Програмний: найменша затримка, для 320–640 px майже без навантаження CPU; на 4K навантажує більше.',
        PIPELINE_ORDER[0], impact='latency', apply_mode='restarts_source', new=True, guessed=True,
        options=('auto', 'hardware', 'software'), ui=False,
    ),
    # 2. Перевірка битих кадрів
    _spec(
        'corruption_filter_enabled', 'Фільтр битих кадрів', 'bool', True, 0, 1, 1, '',
        'Пропускає биті кадри (чорні, сірі, зелені, розмазані макроблоки) ще до '
        'стабілізації, захисту від засвітлення та моделі фону. Порівнює кадр із '
        'власною нормою сцени; зміна яскравості з текстурою не є битим кадром.',
        'Увімкнено: битий кадр не скидає модель і не дає хибної тривоги.',
        'Вимкнено: кожен битий кадр іде в модель (можливі скидання моделі й хибні тривоги).',
        PIPELINE_ORDER[1], impact='both', new=True, guessed=True,
    ),
    _spec(
        'corruption_laplacian_ratio', 'Різкість: частка від норми', 'float', 0.35, 0.0, 1.0, 0.05, '',
        'Кадр підозрілий, якщо різкість (розкид лапласіана, нормований на яскравість) '
        'нижча за цю частку від норми сцени. Діє лише разом із великою часткою змінених пікселів.',
        'Більше кадрів із втратою різкості відкидається (ризик відкинути розфокус чи туман).',
        'Відкидає лише сильну втрату різкості; частково биті кадри можуть пройти в модель.',
        PIPELINE_ORDER[1], group='Advanced', impact='both', new=True, guessed=True,
    ),
    _spec(
        'corruption_gradient_ratio', 'Контури: частка від норми', 'float', 0.35, 0.0, 1.0, 0.05, '',
        'Кадр підозрілий, якщо розкид модуля градієнта Собеля (нормований на яскравість) '
        'нижчий за цю частку від норми сцени. Діє лише разом із великою часткою змінених пікселів.',
        'Більше кадрів із втратою контурів відкидається.',
        'Відкидає лише сильну втрату контурів; частково биті кадри можуть пройти.',
        PIPELINE_ORDER[1], group='Advanced', impact='both', new=True, guessed=True,
    ),
    _spec(
        'corruption_smear_share', 'Розмазані смуги: частка', 'float', 0.2, 0.05, 1.0, 0.05, '',
        'Кадр підозрілий, якщо частка горизонтальних смуг по 8 рядків, що втратили '
        'вертикальну текстуру (розмазування макроблоків), більша за цей поріг. '
        'Діє лише разом із великою часткою змінених пікселів.',
        'Відкидає лише велике розмазування; дрібне (кілька смуг) пройде в модель.',
        'Відкидає й дрібне розмазування, але частіше чіпляє справжні зміни сцени.',
        PIPELINE_ORDER[1], group='Advanced', impact='both', new=True, guessed=True,
    ),
    _spec(
        'corruption_changed_fraction', 'Змінені пікселі: частка', 'float', 0.25, 0.0, 1.0, 0.01, '',
        'Частка пікселів, що змінилися відносно попереднього прийнятого кадру, '
        'потрібна, щоб аномальну текстуру вважати битим кадром. Сама по собі кадр не відкидає.',
        'Відкидаються лише кадри, що змінилися майже повністю; биті кадри з малою зміною пройдуть.',
        'Перевірка текстури спрацьовує частіше, зокрема на справжніх змінах сцени.',
        PIPELINE_ORDER[1], group='Advanced', impact='both', new=True, guessed=True,
    ),
    _spec(
        'corruption_uniform_ratio', 'Однорідний кадр: частка контрасту', 'float', 0.15, 0.0, 1.0, 0.01, '',
        'Кадр вважається однорідним (чорний, сірий, однотонний), якщо його контраст '
        '(розкид сірого, нормований на яскравість) нижчий за цю частку від норми. '
        'Кадр із розкидом < 1 рівня сірого відкидається завжди.',
        'Відкидає й кадри зі слабким контрастом (ризик на нічній чи туманній сцені).',
        'Відкидає лише майже ідеально однорідні кадри.',
        PIPELINE_ORDER[1], group='Advanced', impact='both', new=True, guessed=True,
    ),
    _spec(
        'corruption_valve_frames', 'Запобіжник: кадрів поспіль', 'int', 25, 1, 1000, 1, 'кадрів',
        'Скільки битих кадрів поспіль можна відкинути; наступний приймається як нова '
        'норма («сигнал погіршено»), щоб система ніколи не сліпла назавжди. 25 ≈ 1 с при 25 fps.',
        'Довше терпить биту картинку, але довше без детекції при справжній зміні сигналу.',
        'Швидше приймає нову картинку, але довга серія битих кадрів може потрапити в модель.',
        PIPELINE_ORDER[1], group='Advanced', impact='both', new=True, guessed=True,
    ),
    # 3. Масштабування
    _spec(
        'processing_max_dimension', 'Максимальний розмір обробки', 'choice', 320, 0, 2, 1, 'px',
        'Обмежує сторону кадру перед детекцією; 0 означає повну роздільну здатність.',
        'Більший кадр точніший, але повільніший.',
        'Менший кадр швидший, але дрібні об’єкти пропускаються.',
        PIPELINE_ORDER[2], impact='both', options=(0, 320, 640), ui=False,
    ),
    # 5. Стабілізація та захист від засвітлення
    _spec(
        'wind_stabilization', 'Стабілізація від коливань', 'bool', False, 0, 1, 1, '',
        'Компенсує невеликі зсуви камери від вітру.',
        'Краще пригнічує хитання, але може згладжувати реальний рух.',
        'Менше згладжування: краще бачить швидкий рух, але більше хибних тривог.',
        PIPELINE_ORDER[4], group='Advanced', impact='both', guessed=True,
    ),
    _spec(
        'stabilization_min_shift_px', 'Стабілізація: мінімальний зсув', 'float', 0.5, 0.0, 5.0, 0.1, 'px',
        'Зсув кадру відносно еталона (у пікселях обробки), менший за який кадр '
        'не вирівнюється.',
        'Менше дрібних вирівнювань і інтерполяції, але залишкове тремтіння до цього '
        'значення лишається і може давати хибні тривоги на текстурах',
        'Вирівнюється навіть найменше тремтіння, але частіше інтерполяція злегка '
        'розмиває кадр',
        PIPELINE_ORDER[4], group='Advanced', impact='accuracy',
        subsection='Стабілізація', new=True, guessed=True,
    ),
    _spec(
        'stabilization_max_shift_pct', 'Стабілізація: максимальний зсув', 'float', 10.0, 1.0, 50.0, 0.5, '% ширини',
        'Найбільший зсув, який компенсується; більший обмежується цим значенням і '
        'рахується як можливе зміщення камери.',
        'Компенсує сильніші поштовхи, але хибна оцінка (великий об’єкт) може зсунути '
        'кадр далеко',
        'Безпечніше щодо хибних оцінок, але сильні поштовхи компенсуються лише частково',
        PIPELINE_ORDER[4], group='Advanced', impact='accuracy',
        subsection='Стабілізація', new=True, guessed=True,
    ),
    _spec(
        'stabilization_min_response', 'Стабілізація: мінімальна впевненість', 'float', 0.1, 0.0, 1.0, 0.01, '',
        'Мінімальний відгук фазової кореляції; нижче нього кадр не вирівнюється і '
        'еталон не оновлюється.',
        'Вирівнюються лише надійні оцінки, але на слабкій текстурі або в темряві '
        'стабілізація частіше пропускає кадри',
        'Вирівнюється більше кадрів, але ненадійна оцінка може зсунути кадр і дати '
        'хибну тривогу',
        PIPELINE_ORDER[4], group='Advanced', impact='accuracy',
        subsection='Стабілізація', new=True, guessed=True,
    ),
    _spec(
        'stabilization_reference_ema', 'Стабілізація: швидкість оновлення еталона', 'float', 0.02, 0.0, 0.5, 0.005, 'частка/кадр',
        'Наскільки швидко еталонний кадр підлаштовується під повільні зміни сцени '
        '(освітлення, тіні); 0 = еталон не оновлюється.',
        'Еталон швидше слідує за сценою, але легше «запам’ятовує» рухомі об’єкти',
        'Еталон стабільніший, але повільніше підлаштовується під зміни освітлення',
        PIPELINE_ORDER[4], group='Advanced', impact='accuracy',
        subsection='Стабілізація', new=True, guessed=True,
    ),
    _spec(
        'stabilization_rereference_frames', 'Стабілізація: кадрів до нового еталона', 'int', 30, 1, 600, 1, 'кадрів',
        'Скільки кадрів поспіль зсув має перевищувати максимум, щоб вважати камеру '
        'зміщеною: тоді береться новий еталон, фон перевивчається і запускається '
        'прогрівання (тривоги на цей час вимкнені).',
        'Менше хибних перезапусків від великих об’єктів, але довше працює зі старим '
        'еталоном після реального зсуву камери',
        'Швидше відновлюється після зсуву камери, але великий об’єкт у кадрі може '
        'спричинити зайвий перезапуск і пропуск події під час прогрівання',
        PIPELINE_ORDER[4], group='Advanced', impact='both',
        subsection='Стабілізація', new=True, guessed=True,
    ),
    _spec(
        'brightness_compensation_enabled', 'Вирівнювання яскравості', 'bool', True, 0, 1, 1, '',
        'Коли камера сама змінює експозицію, кадр для детектора множиться на один коефіцієнт (0,5–2), щоб яскравість '
        'лишалася такою, яку вивчив фон. Коефіцієнт — медіана по всьому кадру без ROI-зон, тож людина чи машина його не '
        'змінює. Картинка на екрані не змінюється. Працює перед захистом від зміни експозиції.',
        'Увімкнено: зміна яскравості не перезапускає модель, бокс об’єкта не зникає',
        'Вимкнено: кожен стрибок яскравості перевивчає фон, і об’єкт губиться на час прогрівання',
        PIPELINE_ORDER[4], group='Advanced', impact='both',
        subsection='Захист від засвітлення', new=True,
    ),
    _spec(
        'exposure_guard_enabled', 'Захист від зміни експозиції', 'bool', True, 0, 1, 1, '',
        'Помічає різку зміну загальної яскравості (автоекспозиція, увімкнене світло, '
        'перемикання камери в ІЧ-режим) і перевивчає фон із прогріванням замість '
        'хибних тривог.',
        'Увімкнено: стрибки яскравості не дають хибних тривог, але під час '
        'прогрівання після стрибка тривоги вимкнені',
        'Вимкнено: тривоги не призупиняються, але стрибок яскравості може дати '
        'хибні тривоги',
        PIPELINE_ORDER[4], group='Advanced', impact='both',
        subsection='Захист від засвітлення', new=True, guessed=True,
    ),
    _spec(
        'exposure_jump_threshold_pct', 'Засвітлення: поріг стрибка', 'float', 15.0, 1.0, 100.0, 1.0, '%',
        'Відносна зміна середньої яскравості за <= 3 кадри, яку вважаємо стрибком '
        'експозиції. Кадр (без ROI-зон) ділиться на сітку 4×4; стрибок — коли '
        'щонайменше 2/3 клітинок змінилися в один бік, тож великий об’єкт не '
        'спрацьовує як зміна експозиції.',
        'Реагує лише на сильні стрибки: менше зайвих прогрівань, але слабший стрибок '
        'може дати хибну тривогу',
        'Реагує на слабші стрибки, але великий об’єкт або тінь може спричинити '
        'зайве прогрівання і пропуск події',
        PIPELINE_ORDER[4], group='Advanced', impact='both',
        subsection='Захист від засвітлення', new=True, guessed=True,
    ),
    _spec(
        'exposure_ema_rate', 'Засвітлення: швидкість базової яскравості', 'float', 0.05, 0.001, 1.0, 0.005, 'частка/кадр',
        'Наскільки швидко базова (середня) яскравість слідує за повільними змінами '
        'освітлення.',
        'База швидше слідує за сценою: повільний дрейф точно не спрацює, але '
        'стрибок, розтягнутий на кілька кадрів, може бути пропущений',
        'База стабільніша: краще ловить стрибки, але швидкий дрейф може '
        'спрацювати як стрибок',
        PIPELINE_ORDER[4], group='Advanced', impact='both',
        subsection='Захист від засвітлення', new=True, guessed=True,
    ),
    _spec(
        'exposure_warmup_frames', 'Засвітлення: прогрівання після стрибка', 'int', 0, 0, 300, 1, 'кадрів',
        'Скільки кадрів після стрибка експозиції фон перевивчається без тривог; '
        '0 = як «Кадрів прогрівання». Для класичного алгоритму фон завжди '
        'перебудовується за «Кадрів для навчання фону».',
        'Стабільніший фон після стрибка, але довше без тривог (можна пропустити '
        'подію)',
        'Швидше повертаються тривоги, але фон може ще не встигнути перевивчитися '
        '(хибні тривоги)',
        PIPELINE_ORDER[4], group='Advanced', impact='both',
        subsection='Захист від засвітлення', new=True, guessed=True,
    ),
    # 6. Попередня обробка
    _spec(
        'preprocessing_blur_size', 'Розмір розмиття', 'int', 5, 0, 31, 1, 'px',
        'Згладжує шум перед побудовою фону. Використовуються непарні значення '
        '(1, 3, 5...); парні збільшуються на 1. 0 = вимкнено.',
        'Сильніше пригнічує шум і хибні тривоги, але розмиває дрібні об’єкти.',
        'Менше розмиття: різкіші контури, але більше хибних тривог.',
        PIPELINE_ORDER[5], group='Advanced', impact='both',
        guessed=True,
        note='Для SuBSENSE не має ефекту: процесор SuBSENSE кадр не розмиває '
             '(поле неактивне, коли обрано SuBSENSE).',
    ),
    # 7. Алгоритм фону — спільний warm-up
    _spec(
        'warmup_frames', 'Кадрів прогрівання', 'int', 30, 0, 300, 1, 'кадрів',
        'Скільки кадрів обробляється без трекінгу й тривог після запуску або '
        'перепідключення.',
        'Стабільніший фон і менше хибних тривог, але пізніша перша тривога.',
        'Швидша перша тривога, але фон менш стабільний на початку.',
        PIPELINE_ORDER[6], impact='accuracy',
        subsection='Спільний warm-up', new=True,
    ),
    _spec(
        'background_frames', 'Кадрів для навчання фону', 'int', 100, 1, 100000, 1, 'кадрів',
        'Застаріле джерело значення спільного warm-up.',
        'Більше значення раніше подовжувало навчання фону.',
        'Менше значення раніше прискорювало старт.',
        PIPELINE_ORDER[6], impact='accuracy',
        ui=False,
    ),
    # 7. MOG2
    _spec(
        'mog2_history', 'MOG2: історія', 'int', 500, 1, 100000, 1, 'кадрів',
        'Довжина історії для оцінки фону MOG2.',
        'Стабільніший фон, але більше пам’яті й повільніше навчання.',
        'Швидше навчання, але фон чутливіший до шуму.',
        PIPELINE_ORDER[6], group='Advanced', impact='both',
        apply_mode='restarts_model', subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_mixtures', 'MOG2: компоненти', 'int', 5, 1, 10, 1, '',
        'Кількість гаусових компонент на піксель.',
        'Краще описує складний фон, але дорожче.',
        'Швидше, але простий фон може давати хибні тривоги.',
        PIPELINE_ORDER[6], group='Advanced', impact='both',
        apply_mode='restarts_model', subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_background_ratio', 'MOG2: частка фону', 'float', 0.9, 0.0, 1.0, 0.1, '',
        'Яка частка компонент вважається фоном.',
        'Більше компонент стає фоном: менше хибних тривог, більше пропусків.',
        'Менше фону: чутливіший детектор, більше хибних тривог.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_var_threshold', 'MOG2: поріг дисперсії', 'float', 16.0, 0.1, 1000.0, 0.1, '',
        'Поріг відхилення пікселя від фону.',
        'Менш чутливий детектор: менше хибних тривог, більше пропусків.',
        'Чутливіший детектор: більше дрібних об’єктів і шуму.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_var_threshold_gen', 'MOG2: генерація фону', 'float', 9.0, 0.1, 1000.0, 0.1, '',
        'Поріг створення нової фонової компоненти.',
        'Рідше створює компоненти: стабільніший фон, гірша адаптація.',
        'Частіше створює компоненти: швидша адаптація, більше шуму.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_var_init', 'MOG2: початкова дисперсія', 'float', 15.0, 0.1, 1000.0, 0.1, '',
        'Дисперсія нової компоненти фону.',
        'Ширша компонента: менше хибних тривог, розмиті межі.',
        'Вужча компонента: різкіші межі, більше хибних тривог.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_var_min', 'MOG2: мінімальна дисперсія', 'float', 4.0, 0.1, 1000.0, 0.1, '',
        'Нижня межа дисперсії компоненти.',
        'Ширша нижня межа: менше чутливості до дрібного шуму.',
        'Нижча межа: чутливіший детектор, більше хибних тривог.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_var_max', 'MOG2: максимальна дисперсія', 'float', 75.0, 0.1, 1000.0, 0.1, '',
        'Верхня межа дисперсії компоненти.',
        'Ширша верхня межа: фон терпить більші зміни, але пропускає об’єкти.',
        'Вужча межа: чутливіший детектор, але більше хибних тривог.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_complexity_reduction', 'MOG2: зменшення складності', 'float', 0.05, 0.0, 1.0, 0.1, '',
        'Скільки компонент можна об’єднати для економії часу.',
        'Швидше, але менш точна модель фону.',
        'Повільніше, але модель фону точніша.',
        PIPELINE_ORDER[6], group='Advanced', impact='speed',
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_detect_shadows', 'MOG2: знаходити тіні', 'bool', True, 0, 1, 1, '',
        'Позначає тіні окремо від реальних об’єктів.',
        'Краще відділяє тіні, але коштує продуктивності.',
        'Швидше, але тіні можуть стати хибними об’єктами.',
        PIPELINE_ORDER[6], group='Advanced', impact='both',
        subsection='MOG2', algorithm='mog2',
        apply_mode='restarts_model',
    ),
    _spec(
        'mog2_shadow_value', 'MOG2: значення тіні', 'int', 127, 0, 255, 1, '',
        'Яскравість маски тіні.',
        'Яскравіша маска тіні помітніша, але може заважати.',
        'Темніша маска менше заважає, але тінь важче помітити.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_shadow_threshold', 'MOG2: поріг тіні', 'float', 0.5, 0.0, 1.0, 0.1, '',
        'Поріг класифікації пікселя як тіні.',
        'Більше пікселів стає тінями: менше хибних об’єктів, більше пропусків.',
        'Менше тіней: більше хибних об’єктів.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='MOG2', algorithm='mog2',
    ),
    _spec(
        'mog2_learning_rate', 'MOG2: швидкість навчання', 'float', -1.0, -1.0, 1.0, 0.01, '',
        'Швидкість оновлення фону; -1 означає автоматичний вибір.',
        'Швидше адаптується, але може «забути» об’єкт.',
        'Повільніше адаптується: стабільніший фон, гірша реакція на зміни.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='MOG2', algorithm='mog2',
    ),
    # 7. GSOC
    _spec(
        'gsoc_motion_compensation', 'GSOC: компенсація руху', 'choice', 0, 0, 1, 1, '',
        'Вмикає компенсацію руху камери в GSOC.',
        'Краще на рухомій камері, але дорожче.',
        'Швидше на статичній камері, але рух камери дає хибні тривоги.',
        PIPELINE_ORDER[6], group='Advanced', impact='both',
        apply_mode='restarts_model', subsection='GSOC', algorithm='gsoc',
        options=(0, 1),
    ),
    _spec(
        'gsoc_samples', 'GSOC: зразки', 'int', 20, 1, 1000, 1, 'зразків',
        'Кількість зразків у моделі фону GSOC.',
        'Стабільніший фон, але більше пам’яті й повільніший старт.',
        'Швидший старт, але фон менш надійний.',
        PIPELINE_ORDER[6], impact='accuracy', apply_mode='restarts_model',
        subsection='GSOC', algorithm='gsoc',
    ),
    _spec(
        'gsoc_replace_rate', 'GSOC: частота заміни', 'float', 0.003, 0.0, 1.0, 0.1, '',
        'Як часто GSOC замінює зразки фону.',
        'Швидше оновлює фон, але може втратити повільний об’єкт.',
        'Повільніше оновлює: стабільніший фон, гірша адаптація.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_propagation_rate', 'GSOC: швидкість поширення', 'float', 0.01, 0.0, 1.0, 0.1, '',
        'Швидкість поширення оновлень сусіднім пікселям.',
        'Швидше адаптується, але може поширити хибну тривогу.',
        'Повільніше: менше хибних тривог, повільніша адаптація.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_hits_threshold', 'GSOC: поріг хітів', 'int', 32, 1, 10000, 1, 'хітів',
        'Скільки хітів потрібно для підтвердження фонового зразка.',
        'Більше хитів: менше хибних тривог, повільніше навчання.',
        'Менше хитів: швидше навчання, більше хибних тривог.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_alpha', 'GSOC: alpha', 'float', 0.01, 0.0, 1.0, 0.1, '',
        'Параметр швидкості оновлення фону GSOC.',
        'Швидше адаптується, але менш стабільний фон.',
        'Стабільніший фон, але повільніша адаптація.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_beta', 'GSOC: beta', 'float', 0.0022, 0.0, 1.0, 0.1, '',
        'Параметр пригнічення мерехтіння GSOC.',
        'Сильніше пригнічує мерехтіння, але може пропустити об’єкт.',
        'Менше пригнічення: чутливіший детектор, більше шуму.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_blinking_suppression_decay', 'GSOC: затухання мерехтіння', 'float', 0.1, 0.0, 1.0, 0.1, '',
        'Як швидко зникає стан мерехтіння.',
        'Швидше забуває мерехтіння: більше хибних тривог.',
        'Повільніше забуває: менше хибних тривог, можна пропустити об’єкт.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_blinking_suppression_multiplier', 'GSOC: множник мерехтіння', 'float', 0.1, 0.0, 1.0, 0.1, '',
        'Сила пригнічення мерехтливих пікселів.',
        'Сильніше пригнічення: менше хибних тривог, більше пропусків.',
        'Слабше пригнічення: чутливіший детектор.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_noise_removal_background', 'GSOC: шум фону', 'float', 0.0004, 0.0, 1.0, 0.0001, '',
        'Поріг видалення шуму з фону.',
        'Більше шуму видаляється: чистіший фон, можливі пропуски.',
        'Менше видаляється: більше хибних тривог.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_noise_removal_foreground', 'GSOC: шум переднього плану', 'float', 0.0008, 0.0, 1.0, 0.0001, '',
        'Поріг видалення шуму з переднього плану.',
        'Більше шуму видаляється: менше хибних об’єктів.',
        'Менше видаляється: чутливіший детектор, більше шуму.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='GSOC', algorithm='gsoc',
        apply_mode='restarts_model',
    ),
    _spec(
        'gsoc_learning_rate', 'GSOC: швидкість навчання', 'float', -1.0, -1.0, 1.0, 0.01, '',
        'Швидкість навчання GSOC; -1 означає автоматичний вибір.',
        'Швидше адаптується, але фон менш стабільний.',
        'Повільніше адаптується: стабільніший фон, гірша реакція на зміни.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        subsection='GSOC', algorithm='gsoc',
    ),
    _spec(
        'gsoc_warmup_frames', 'GSOC: warm-up (legacy)', 'int', 30, 0, 300, 1, 'кадрів',
        'Застаріле джерело значення спільного warm-up для GSOC.',
        'Більше значення раніше подовжувало прогрівання GSOC.',
        'Менше значення раніше прискорювало старт GSOC.',
        PIPELINE_ORDER[6], impact='accuracy',
        ui=False,
    ),
    # 7. SuBSENSE
    _spec(
        'subsense_rel_lbsp_threshold', 'SuBSENSE: LBSP', 'float', 0.333, 0.0, 1.0, 0.001, '',
        'Відносний поріг LBSP для SuBSENSE.',
        'Більш жорстка порівняльність: менше хибних тривог, більше пропусків.',
        'М’якший поріг: чутливіший детектор, більше шуму.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='SuBSENSE', algorithm='subsense',
        apply_mode='restarts_model',
    ),
    _spec(
        'subsense_desc_dist_threshold_offset', 'SuBSENSE: зсув дескриптора', 'int', 3, 0, 20, 1, '',
        'Додатковий зсув порога відстані дескрипторів.',
        'Більший зсув: менше хибних тривог, більше пропусків.',
        'Менший зсув: чутливіший детектор.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='SuBSENSE', algorithm='subsense',
        apply_mode='restarts_model',
    ),
    _spec(
        'subsense_min_color_dist_threshold', 'SuBSENSE: колірна відстань', 'int', 25, 1, 255, 1, '',
        'Мінімальна колірна відстань для оновлення зразка.',
        'Більша відстань: стабільніший фон, менше хибних тривог.',
        'Менша відстань: швидша адаптація, більше шуму.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='SuBSENSE', algorithm='subsense',
        apply_mode='restarts_model',
    ),
    _spec(
        'subsense_bg_samples', 'SuBSENSE: зразки фону', 'int', 20, 1, 200, 1, 'зразків',
        'Кількість зразків у моделі SuBSENSE.',
        'Стабільніший фон, але повільніший старт.',
        'Швидший старт, але менш надійний фон.',
        PIPELINE_ORDER[6], impact='accuracy', apply_mode='restarts_model',
        subsection='SuBSENSE', algorithm='subsense',
    ),
    _spec(
        'subsense_required_bg_samples', 'SuBSENSE: потрібні зразки', 'int', 1, 1, 50, 1, 'зразків',
        'Скільки зразків потрібно для підтвердження фону.',
        'Більше зразків: менше хибних тривог, повільніше навчання.',
        'Менше зразків: швидше навчання, більше хибних тривог.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy',
        apply_mode='restarts_model', subsection='SuBSENSE', algorithm='subsense',
    ),
    _spec(
        'subsense_samples_for_moving_avgs', 'SuBSENSE: ковзні середні', 'int', 75, 10, 500, 1, 'зразків',
        'Глибина ковзних середніх SuBSENSE.',
        'Стабільніші середні, але повільніша реакція.',
        'Швидша реакція, але більше шуму.',
        PIPELINE_ORDER[6], group='Advanced', impact='accuracy', guessed=True,
        subsection='SuBSENSE', algorithm='subsense',
        apply_mode='restarts_model',
    ),
    _spec(
        'subsense_color_input', 'SuBSENSE: кольоровий вхід', 'bool', False, 0, 1, 1, '',
        'Подає в SuBSENSE кольоровий кадр (BGR) замість сірого. Краще відокремлює об’єкти, '
        'схожі на фон за яскравістю, але іншого кольору; модель працює повільніше. '
        'Усі пресети й етапи оптимізації налаштовано на сірому вході. Вимкнено (за замовчуванням). '
        'Зміна перезапускає модель (новий warm-up).',
        'Увімкнено: кольоровий вхід, краще розрізнення за кольором, повільніше.',
        'Вимкнено: сірий вхід, як під час налаштування пресетів, швидше.',
        PIPELINE_ORDER[6], group='Advanced', impact='both', new=True,
        subsection='SuBSENSE', algorithm='subsense',
        apply_mode='restarts_model',
    ),
    # 8. Морфологія
    _spec(
        'morph_open_size', 'Морфологія: відкриття', 'int', 5, 0, 30, 1, 'px',
        'Розмір операції відкриття для видалення дрібного шуму. '
        'Використовуються непарні значення (1, 3, 5...); парні збільшуються на 1. '
        '0 = вимкнено.',
        'Більше видаляє шум, але може знищити дрібні об’єкти.',
        'Менше зберігає дрібні об’єкти, 0 повністю вимикає відкриття.',
        PIPELINE_ORDER[7], group='Advanced', impact='accuracy', guessed=True,
        note=SUBSENSE_INTERNAL_FILTER_NOTE,
    ),
    _spec(
        'morph_close_size', 'Морфологія: закриття', 'int', 0, 0, 50, 1, 'px',
        'Розмір операції закриття для заповнення дірок. '
        'Використовуються непарні значення (1, 3, 5...); парні збільшуються на 1. '
        '0 = вимкнено.',
        'Більше зливає сусідні об’єкти, але закриває дірки.',
        'Менше зберігає межі, 0 повністю вимикає закриття.',
        PIPELINE_ORDER[7], group='Advanced', impact='accuracy', guessed=True,
        note=SUBSENSE_INTERNAL_FILTER_NOTE,
    ),
    # 9. Фільтри блобів
    _spec(
        'min_area_px', 'Мінімальна площа', 'int', 80, 0, 1000, 1, 'px',
        'Відсіює блоби менше зазначеної площі.',
        'Більше відсіювання: менше хибних тривог, можна втратити дрібні об’єкти.',
        'Менше відсіювання: більше дрібних об’єктів і шуму.',
        PIPELINE_ORDER[8], impact='accuracy', new=True,
        note=(
            'Одиниця: пікселі кадру обробки (після зменшення до '
            'processing_max_dimension), без жодного перерахунку від розміру '
            'камери. Площа = кількість пікселів маски злитого блоба (після '
            'злиття сусідніх фрагментів), а не площа рамки. Приклад: 80 px '
            'при обробці 320 px ~ людина висотою 16 px (для камери 1920x1080 '
            'це 2880 пікселів джерела). 0 = вимкнено. Старий ключ min_area '
            '(пікселі джерела) з файлів налаштувань перераховується один раз '
            'при завантаженні.'
        ),
    ),
    _spec(
        'blob_merge_distance', 'Відстань злиття блобів', 'int', 16, 0, 40, 1, 'px',
        'Зливає фрагменти маски, розділені невеликим проміжком, в один блоб.',
        'Більше: розірвані частини одного об’єкта і листя зливаються, менше '
        'хибних треків, але два близькі об’єкти можуть стати одним',
        'Менше: об’єкти не злипаються, але один об’єкт може розпастися на '
        'кілька блобів і дати зайві треки',
        PIPELINE_ORDER[8], impact='accuracy', new=True,
        note=(
            'Значення = діаметр еліптичного ядра розширення в пікселях обробки '
            '(не вихідного кадру); зливаються проміжки до значення мінус 1 '
            'пікселя. 0 = без злиття. 16 відтворює поведінку до P0.8 '
            '(виміряно на синтетичних кліпах).'
        ),
    ),
    _spec(
        'max_area', 'Максимальна площа', 'int', 0, 0, 100, 1, '%',
        'Відсіює надто великі блоби; 0 вимикає фільтр.',
        'Менший поріг відсіює великі тіні й хибні області.',
        'Більший поріг пропускає великі області, але менше відсікає хибні.',
        PIPELINE_ORDER[8], impact='accuracy', guessed=True,
        note=(
            'Площа маски в пікселях обробного кадру порівнюється з відсотком площі кадру; '
            '0 вимикає фільтр.'
        ),
    ),
    _spec(
        'fill_ratio', 'Коефіцієнт заповнення', 'float', 0.3, 0.0, 1.0, 0.05, '',
        'Відсіює блоби з низьким співвідношенням площі до меж.',
        'Більший поріг: менше хибних тривог, більше пропусків.',
        'Менший поріг: чутливіший детектор, більше шуму.',
        PIPELINE_ORDER[8], impact='accuracy', guessed=True,
        note=(
            'Співвідношення = площа маски в обробних пікселях '
            '(пікселі маски / площа рамки); не залежить від масштабу кадру.'
        ),
    ),
    # 10. Захист від тіні (S14 S)
    _spec(
        'shadow_filter_enabled', 'Не тривожити на тінь і сонце', 'bool', True, 0, 1, 1, '',
        'Кожна знайдена пляма порівнюється з картинкою порожньої сцени: якщо візерунок і колір місця ті самі, а змінилася лише яскравість, це тінь або сонце, і тривоги не буде. На гладкій стіні чи асфальті без візерунка відрізнити не можна, тоді пляма вважається об’єктом. Уже підтверджений об’єкт не відкидається',
        'увімкнено: менше хибних тривог там, де рухається сонце і тінь',
        'вимкнено: кожна тінь перевіряється лише рухом, етап займає 0 мс',
        PIPELINE_ORDER[9], group='Basic', impact='accuracy', new=True,
    ),
    _spec(
        'shadow_share', 'Тінь: частка плями', 'float', 0.6, 0.3, 1.0, 0.05, '',
        'Яка частка видимого візерунка в плямі має змінити лише яскравість, щоб пляма вважалася тінню чи сонцем',
        'обережніше: відкидаються лише чисті тіні, більше хибних тривог',
        'відкидається більше плям; людина з довгою тінню може дати тривогу пізніше',
        PIPELINE_ORDER[9], group='Advanced', impact='accuracy', new=True, guessed=True,
    ),
    _spec(
        'shadow_correlation', 'Тінь: схожість візерунка', 'float', 0.55, 0.2, 0.95, 0.05, '',
        'Наскільки візерунок місця (вікно 7×7 пікселів) має збігатися з порожньою сценою: 1 — однаковий, 0 — нічого спільного',
        'потрібен точніший збіг: менше ризику сплутати об’єкт із тінню, більше хибних тривог від тіней',
        'тінню вважаються і місця зі зміненим візерунком: менше хибних тривог, більший ризик пропуску',
        PIPELINE_ORDER[9], group='Advanced', impact='accuracy', new=True, guessed=True,
    ),
    _spec(
        'shadow_color_limit', 'Тінь: зміна кольору', 'float', 0.12, 0.02, 0.5, 0.01, '',
        'Наскільки може змінитися відтінок місця (сума змін часток синього, зеленого й червоного), щоб це ще було світло',
        'допускаються синюваті тіні та жовте сонце, але кольоровий об’єкт легше сплутати з тінню',
        'лише зміна яскравості без зміни кольору; більше хибних тривог від синюватих тіней',
        PIPELINE_ORDER[9], group='Advanced', impact='accuracy', new=True, guessed=True,
    ),
    # S15 D1: the mask is cleaned before the blobs are built (mask_cleaner)
    _spec(
        'clean_mask_enabled', 'Прибирати сліди й порожні бокси', 'bool', True, 0, 1, 1, '',
        'Перед пошуком об’єктів детектор порівнює знайдені місця з картинкою порожньої сцени й прибирає зайве: місця, які вже виглядають як порожні; м’яку тінь і відблиск біля людини; тінь на гладкому столі; місце, де хтось стояв під час вивчення фону. Рамка охоплює лише сам об’єкт. Якщо є сумнів, місце лишається об’єктом',
        'увімкнено: рамка не тягнеться слідом і не з’являється на порожньому місці; коштує кілька мілісекунд на кадр',
        'вимкнено: маска лишається такою, як її дав алгоритм фону; етап займає 0 мс',
        PIPELINE_ORDER[9], group='Basic', impact='accuracy', new=True,
    ),
    _spec(
        'clean_same_level', 'Очищення: «як порожня сцена»', 'float', 9.0, 0.0, 40.0, 1.0, 'рівнів',
        'Якщо місце відрізняється від порожньої сцени менше ніж на стільки рівнів яскравості (з 255, середнє по 5×5 пікселях), об’єкта там немає',
        'прибирається більше порожніх рамок, але зникне й об’єкт, майже невидимий на своєму тлі',
        'лишаються слабші відмінності, більше порожніх рамок; 0 вимикає цей крок',
        PIPELINE_ORDER[9], group='Advanced', impact='accuracy', new=True, guessed=True,
    ),
    _spec(
        'clean_soft_pct', 'Очищення: м’яка тінь біля об’єкта', 'float', 50.0, 0.0, 80.0, 5.0, '%',
        'М’яка тінь або відблиск без різкого краю відрізається від об’єкта, якщо місце стало темнішим не більше ніж на стільки відсотків',
        'відрізаються й глибші тіні; рамка вужча',
        'відрізаються лише слабкі тіні; рамка ширша за людину; 0 вимикає цей крок',
        PIPELINE_ORDER[9], group='Advanced', impact='accuracy', new=True, guessed=True,
    ),
    _spec(
        'clean_edge_limit', 'Очищення: різкість краю тіні', 'float', 0.07, 0.0, 0.2, 0.01, '',
        'Наскільки швидко може змінюватися яскравість від пікселя до пікселя (частка на піксель), щоб пляма ще вважалася тінню. У справжнього об’єкта край різкий',
        'прибираються й тіні з різкішим краєм, але зростає ризик пропустити розмитий об’єкт',
        'прибираються лише дуже м’які тіні; 0 вимикає цей крок',
        PIPELINE_ORDER[9], group='Advanced', impact='accuracy', new=True, guessed=True,
    ),
    _spec(
        'clean_spread_limit', 'Очищення: рівномірність тіні', 'float', 0.22, 0.05, 1.0, 0.01, '',
        'Наскільки різним може бути затемнення всередині однієї плями, щоб вона ще вважалася тінню. Об’єкт змінює яскравість нерівномірно',
        'тінню вважаються і строкаті плями: більший ризик пропуску. З 0,33 губилася рука на рівній стіні',
        'тінню вважаються лише рівномірні плями; більше хибних тривог',
        PIPELINE_ORDER[9], group='Advanced', impact='accuracy', new=True, guessed=True,
    ),
    _spec(
        'clean_uncovered_ratio', 'Очищення: місце, звідки пішли', 'float', 1.6, 1.1, 10.0, 0.1, 'разів',
        'Якщо контур нерухомої плями в картинці порожньої сцени у стільки разів чіткіший, ніж зараз, то об’єкт стояв там під час вивчення фону й уже пішов. Рамка зникає, а це місце вивчається заново',
        'потрібна більша різниця: стара рамка може лишатися довше',
        'старе місце прибирається швидше, але можна сплутати з ним нерухомий об’єкт',
        PIPELINE_ORDER[9], group='Advanced', impact='accuracy', new=True, guessed=True,
    ),
    # 11. Придушення хибних тривог
    # 12. Трекінг
    _spec(
        'tracker_type', 'Тип трекера', 'choice', 'simple', 0, 1, 1, '',
        'Вибір простого трекера або OC-SORT.',
        'OC-SORT краще утримує траєкторії, але дорожчий.',
        'Простий трекер швидший, але гірше утримує об’єкти при перетині.',
        PIPELINE_ORDER[11], impact='both',
        options=('simple', 'ocsort'),
        tracker_class=TRACKER_COMMON,
        tracker_reason='Selector applies to both tracker implementations.',
    ),
    _spec(
        'tracker_iou_threshold', 'Трекер: IoU', 'float', 0.3, 0.0, 1.0, 0.05, '',
        'Поріг IoU для зіставлення детекцій із треками.',
        'Вищий поріг: менше помилкових злиттів, більше втрачених треків.',
        'Нижчий поріг: краще утримує треки, але може переплутати їх.',
        PIPELINE_ORDER[11], impact='accuracy',
        subsection='Simple', algorithm='simple',
        tracker_class=TRACKER_SIMPLE,
        tracker_reason='IoU association threshold of the simple tracker.',
    ),
    _spec(
        'tracker_ioumin_threshold', 'Трекер: мінімальний IoU', 'float', 0.2, 0.0, 1.0, 0.05, '',
        'Додатковий мінімальний IoU для підтвердження треку.',
        'Вищий поріг: менше хибних підтверджень, більше пропусків.',
        'Нижчий поріг: швидше підтвердження, більше хибних треків.',
        PIPELINE_ORDER[11], impact='accuracy', guessed=True,
        subsection='Simple', algorithm='simple',
        tracker_class=TRACKER_SIMPLE,
        tracker_reason='Confirmation threshold of the simple tracker.',
    ),
    _spec(
        'tracker_confirm_n', 'Трекер: підтвердження N', 'int', 3, 1, 100, 1, 'кадрів',
        'Скільки кадрів потрібно для створення треку.',
        'Більше кадрів: менше хибних треків, пізніша тривога.',
        'Менше кадрів: швидша тривога, більше хибних треків.',
        PIPELINE_ORDER[11], impact='accuracy', guessed=True,
        subsection='Simple', algorithm='simple',
        tracker_class=TRACKER_SIMPLE,
        tracker_reason='Track birth window of the simple tracker.',
    ),
    _spec(
        'tracker_confirm_m', 'Трекер: підтвердження M', 'int', 5, 1, 100, 1, 'кадрів',
        'Скільки останніх кадрів враховується при підтвердженні.',
        'Більше кадрів: стабільніше підтвердження, повільніша реакція.',
        'Менше кадрів: швидша реакція, менш стабільні треки.',
        PIPELINE_ORDER[11], impact='accuracy', guessed=True,
        subsection='Simple', algorithm='simple',
        tracker_class=TRACKER_SIMPLE,
        tracker_reason='Confirmation window of the simple tracker.',
    ),
    _spec(
        'tracker_displacement_pct', 'Трекер: максимальний зсув (legacy)', 'float', 10.0, 0.0, 100.0, 1.0, '%',
        'Застарілий поріг зсуву відносно діагоналі кадру.',
        'Не впливає на підтвердження руху: використовуйте body-length пороги.',
        'Не впливає на підтвердження руху: використовуйте body-length пороги.',
        PIPELINE_ORDER[11], impact='accuracy', guessed=True,
        note='Застаріле: ігнорується спільним MotionConfirmer. Для сумісності старих налаштувань збережено ключ.',
        ui=False,
    ),
    _spec(
        'tracker_center_gate', 'Трекер: центр-гейт', 'float', 2.5, 0.01, 20.0, 0.1, 'x',
        'Множник розміру блоку для допустимого зсуву центру між кадрами.',
        'Більший множник: краще утримує швидкі об’єкти, більше переплутувань.',
        'Менший множник: менше помилкових злиттів, але швидкі об’єкти втрачаються.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True,
        subsection='Simple', algorithm='simple',
        tracker_class=TRACKER_SIMPLE,
        tracker_reason='Scales the centre association gate of the simple tracker.',
    ),
    _spec(
        'tracker_motion_window', 'Трекер: вікно руху (legacy)', 'int', 6, 1, 100, 1, 'кадрів',
        'Застаріле вікно евристики; не впливає на статистичне підтвердження.',
        'Не впливає: використовуйте tracker_stat_window_min/max.',
        'Не впливає: використовуйте tracker_stat_window_min/max.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=False, guessed=True,
        ui=False,
        note='Застаріле: статистичний тест читає tracker_stat_window_min/max.',
    ),
    _spec(
        'tracker_net_displacement_pct', 'Трекер: чистий зсув (legacy)', 'float', 10.0, 0.0, 100.0, 1.0, '%',
        'Застарілий мінімальний зсув центру відносно діагоналі кадру.',
        'Не впливає на підтвердження руху: використовуйте tracker_min_displacement_bodies.',
        'Не впливає на підтвердження руху: використовуйте tracker_min_displacement_bodies.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        note='Застаріле: ігнорується спільним MotionConfirmer. Для сумісності старих налаштувань збережено ключ.',
        ui=False,
    ),
    _spec(
        'tracker_min_displacement_bodies', 'Трекер: мін. зсув (довжини тіла) (legacy)', 'float', 0.25, 0.0, 5.0, 0.05, 'довжин тіла',
        'Мінімальне відношення «зсув / тіло»: чистий зсув центру, поділений на середню довжину тіла '
        '(більша зі сторін рамки).',
        'Більший поріг: менше хибних тривог, можна пропустити дуже повільний рух.',
        'Менший поріг: чутливіший рух, більше ризику шумових підтверджень.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T2): рух доводять вікна «Доказ руху» в секундах.',
    ),
    _spec(
        'tracker_t_stat_min', 'Трекер: t-статистика руху (legacy)', 'float', 5.0, 0.0, 20.0, 0.5, 'σ',
        'Мінімальне відношення модуля кутової швидкості x(t),y(t) до її стандартної помилки.',
        'Більше: менше хибних підтверджень тремтіння, пізніше підтвердження.',
        'Менше: швидше підтвердження, більше хибних тривог від коливань.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T2): рух доводять вікна «Доказ руху» в секундах.',
    ),
    _spec(
        'tracker_straightness_min', 'Трекер: прямолінійність (legacy)', 'float', 0.7, 0.0, 1.0, 0.05, '',
        'Мінімальне відношення net/path для останніх спостережень центру.',
        'Більше: відсіює зигзаги й хаотичний шум, пропускає маневри.',
        'Менше: толерантніший до маневрів, більше шумових підтверджень.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T2): рух доводять вікна «Доказ руху» в секундах.',
    ),
    _spec(
        'tracker_stat_window_min', 'Трекер: мін. вікно статистики (legacy)', 'int', 4, 2, 100, 1, 'кадрів',
        'Мінімальна кількість спостережень у вікні при 25 FPS; масштабується за FPS захоплення.',
        'Більше: стабільніша оцінка, пізніша реакція.',
        'Менше: швидша реакція, більший ризик шумового підтвердження.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T2): рух доводять вікна «Доказ руху» в секундах.',
    ),
    _spec(
        'tracker_stat_window_max', 'Трекер: макс. вікно статистики (legacy)', 'int', 16, 2, 200, 1, 'кадрів',
        'Максимальна кількість останніх спостережень при 25 FPS; масштабується за FPS захоплення.',
        'Більше: краще бачить повільний рух, довше чекає підтвердження.',
        'Менше: швидше відкидає застарілу історію, можна пропустити повільний рух.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T2): рух доводять вікна «Доказ руху» в секундах.',
    ),
    _spec(
        'tracker_sigma_floor_px', 'Трекер: мінімальний шум', 'float', 0.4, 0.0, 10.0, 0.1, 'px@320',
        'Мінімальне стандартне відхилення залишків у пікселях при ширині 320; масштабується за FPS і шириною обробки.',
        'Більше: консервативніша t-статистика, менше хибних підтверджень.',
        'Менше: чутливіший тест, більше хибних підтверджень шуму.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Noise floor of the slope test, scaled by FPS and frame width.',
    ),
    _spec(
        'tracker_path_efficiency', 'Трекер: ефективність шляху (legacy)', 'float', 0.6, 0.0, 1.0, 0.05, '',
        'Застаріла перевірка шляху; не впливає на статистичне підтвердження.',
        'Не впливає: використовуйте tracker_straightness_min.',
        'Не впливає: використовуйте tracker_straightness_min.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=False, guessed=True,
        ui=False,
        note='Застаріле: замінено на net/path у статистичному тесті.',
    ),
    _spec(
        'tracker_direction_consistency', 'Трекер: узгодженість напрямку (legacy)', 'float', 0.3, -1.0, 1.0, 0.05, '',
        'Застаріла перевірка напрямку; не впливає на статистичне підтвердження.',
        'Не впливає: напрямок оцінюється нахилом x(t),y(t).',
        'Не впливає: напрямок оцінюється нахилом x(t),y(t).',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=False, guessed=True,
        ui=False,
        note='Застаріле: замінено нахилом регресії у статистичному тесті.',
    ),
    _spec(
        'tracker_size_change_weight', 'Трекер: вага зміни розміру (legacy)', 'float', 1.0, 0.0, 5.0, 0.1, 'x',
        'Застаріла адитивна вага зміни площі у порозі руху.',
        'Не впливає на підтвердження руху: зміна розміру сама по собі не рахується рухом.',
        'Не впливає на підтвердження руху: зміна розміру сама по собі не рахується рухом.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        note='Застаріле: ігнорується спільним MotionConfirmer. Розмір підтверджує лише монотонне наближення з майже нерухомим центром.',
        ui=False,
    ),
    _spec(
        'tracker_min_size_growth', 'Трекер: мін. ріст розміру (legacy)', 'float', 1.5, 1.0, 10.0, 0.05, 'x',
        'Мінімальне монотонне зростання площі для підтвердження наближення при майже нерухомому центрі.',
        'Більший поріг: менше хибних підтверджень, повільне наближення може не підтвердитись.',
        'Менший поріг: легше підтверджує наближення, але слабший захист від шуму розміру.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T2): рух доводять вікна «Доказ руху» в секундах.',
    ),
    _spec(
        'tracker_size_growth_cv', 'Трекер: CV росту розміру (legacy)', 'float', 0.8, 0.0, 5.0, 0.05, '',
        'Максимальний коефіцієнт варіації кроків росту площі; більший шум росту відхиляється.',
        'Більший поріг: толерантніший до нерівного росту, більше ризику шуму.',
        'Менший поріг: суворіший до шуму розміру, може пропустити нерівне наближення.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T2): рух доводять вікна «Доказ руху» в секундах.',
    ),
    _spec(
        'tracker_stillness_bodies', 'Трекер: нерухомість центру (legacy)', 'float', 0.2, 0.0, 2.0, 0.01, 'довжин тіла',
        'Максимальний чистий зсув центру, при якому монотонний ріст розміру може підтвердити наближення.',
        'Більший поріг: легше підтверджує наближення з дрейфом центру.',
        'Менший поріг: вимагає майже нерухомого центру для підтвердження лише за ростом.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T2): рух доводять вікна «Доказ руху» в секундах.',
    ),
    _spec(
        'tracker_box_memory_s', 'Трекер: пам’ять бокса (с)', 'float', 3.0, 0.0, 10.0, 0.5, 'с',
        'Скільки секунд пам’ятається вже підтверджений об’єкт, коли його бокс зник (стовп, пауза зв’язку, зміна яскравості). Бокс біля останнього чи очікуваного місця з подібним розміром одразу отримує той самий номер, без нового доказу і без другої тривоги',
        'об’єкт довше впізнається після перешкоди, але інший об’єкт у тому самому місці може на мить отримати його номер (його власний рух потім дає нову тривогу)',
        '0 — без пам’яті: після кожної втрати новий номер і нова тривога',
        PIPELINE_ORDER[11], group='Basic', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Read by the shared object memory.',
    ),
    _spec(
        'large_object_min_pct', 'Великий новий об’єкт (% кадру)', 'float', 4.0, 0.0, 50.0, 0.5, '% кадру',
        'Новий об’єкт, бокс якого займає щонайменше стільки відсотків кадру три кадри поспіль (не менше 0,12 с), дає тривогу одразу, без доказу руху: рука чи машина поруч заходить за чверть секунди і стає. Діє лише в перші 1,5 с життя об’єкта; не діє під час навчання фону, секунду після нього і на стрибку яскравості',
        'лише дуже великі об’єкти дають миттєву тривогу, менше хибних від раптових змін картинки',
        'миттєву тривогу дають і менші об’єкти, більше хибних від світла та гілок; 0 вимикає правило, лишається тільки доказ руху',
        PIPELINE_ORDER[11], group='Basic', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof: a large new object.',
    ),
    _spec(
        'tracker_edge_proof_enabled', 'Ловити об’єкти, що виходять з-за перешкоди', 'bool', True, 0, 1, 1, '',
        'Людина, що виходить з-за стіни, дверей чи машини, з’являється частинами: спершу голова, потім ноги. Центр її рамки тоді стрибає, і звичайний доказ руху не спрацьовує. Якщо рамка за цей час виросла в півтора раза, той самий доказ пробується з верхнім і нижнім краєм рамки. Рахується лише рух убік',
        'увімкнено: на записах на один пропущений об’єкт менше',
        'вимкнено: рух доводиться лише центром і розміром рамки',
        PIPELINE_ORDER[11], group='Basic', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof: the edge of an object that appears in parts.',
    ),
    _spec(
        'tracker_shift_w040', 'Доказ руху за 0,4 с: зсув', 'float', 0.5, 0.05, 3.0, 0.02, 'довжин тіла',
        'На скільки довжин тіла має зсунутися центр бокса за вікно 0,4 с (його доводять швидкі об’єкти). Досить одного з чотирьох вікон',
        'менше хибних тривог від гілок, пізніша тривога',
        'швидша тривога, більше хибних від гілок і тремтіння',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_t_w040', 'Доказ руху за 0,4 с: певність', 'float', 15.0, 0.0, 60.0, 0.5, 'σ',
        'У скільки разів швидкість (пряма через усі центри за 0,4 с) має перевищувати свою похибку',
        'рух має бути рівнішим, менше хибних',
        'досить нерівного руху, більше хибних',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_straight_w040', 'Доказ руху за 0,4 с: прямолінійність', 'float', 0.82, 0.0, 1.0, 0.01, '',
        'Відстань від початку до кінця, поділена на пройдений шлях за 0,4 с: 1 — рівна лінія',
        'лише рівний рух, менше хибних від коливання',
        'дозволяє петляти',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_shift_w065', 'Доказ руху за 0,65 с: зсув', 'float', 0.42, 0.05, 3.0, 0.02, 'довжин тіла',
        'На скільки довжин тіла має зсунутися центр бокса за вікно 0,65 с (його доводять біг, машини). Досить одного з чотирьох вікон',
        'менше хибних тривог від гілок, пізніша тривога',
        'швидша тривога, більше хибних від гілок і тремтіння',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_t_w065', 'Доказ руху за 0,65 с: певність', 'float', 16.0, 0.0, 60.0, 0.5, 'σ',
        'У скільки разів швидкість (пряма через усі центри за 0,65 с) має перевищувати свою похибку',
        'рух має бути рівнішим, менше хибних',
        'досить нерівного руху, більше хибних',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_straight_w065', 'Доказ руху за 0,65 с: прямолінійність', 'float', 0.88, 0.0, 1.0, 0.01, '',
        'Відстань від початку до кінця, поділена на пройдений шлях за 0,65 с: 1 — рівна лінія',
        'лише рівний рух, менше хибних від коливання',
        'дозволяє петляти',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_shift_w100', 'Доказ руху за 1 с: зсув', 'float', 0.28, 0.05, 3.0, 0.02, 'довжин тіла',
        'На скільки довжин тіла має зсунутися центр бокса за вікно 1 с (його доводять звичайна хода). Досить одного з чотирьох вікон',
        'менше хибних тривог від гілок, пізніша тривога',
        'швидша тривога, більше хибних від гілок і тремтіння',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_t_w100', 'Доказ руху за 1 с: певність', 'float', 14.0, 0.0, 60.0, 0.5, 'σ',
        'У скільки разів швидкість (пряма через усі центри за 1 с) має перевищувати свою похибку',
        'рух має бути рівнішим, менше хибних',
        'досить нерівного руху, більше хибних',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_straight_w100', 'Доказ руху за 1 с: прямолінійність', 'float', 0.92, 0.0, 1.0, 0.01, '',
        'Відстань від початку до кінця, поділена на пройдений шлях за 1 с: 1 — рівна лінія',
        'лише рівний рух, менше хибних від коливання',
        'дозволяє петляти',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_shift_w200', 'Доказ руху за 2 с: зсув', 'float', 0.24, 0.05, 3.0, 0.02, 'довжин тіла',
        'На скільки довжин тіла має зсунутися центр бокса за вікно 2 с (його доводять повільна хода). Досить одного з чотирьох вікон',
        'менше хибних тривог від гілок, пізніша тривога',
        'швидша тривога, більше хибних від гілок і тремтіння',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_t_w200', 'Доказ руху за 2 с: певність', 'float', 14.0, 0.0, 60.0, 0.5, 'σ',
        'У скільки разів швидкість (пряма через усі центри за 2 с) має перевищувати свою похибку',
        'рух має бути рівнішим, менше хибних',
        'досить нерівного руху, більше хибних',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_straight_w200', 'Доказ руху за 2 с: прямолінійність', 'float', 0.88, 0.0, 1.0, 0.01, '',
        'Відстань від початку до кінця, поділена на пройдений шлях за 2 с: 1 — рівна лінія',
        'лише рівний рух, менше хибних від коливання',
        'дозволяє петляти',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_growth_w100', 'Доказ за розміром за 1 с: зміна', 'float', 0.23, 0.02, 2.0, 0.01, 'ln',
        'Для руху до камери чи від неї: наскільки мають вирости або зменшитися І ширина, І висота бокса за 1 с (натуральний логарифм: 0,18 = на 20 %)',
        'менше хибних, пізніша тривога для тих, хто йде на камеру',
        'швидша тривога на наближення, більше хибних',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof by size.',
    ),
    _spec(
        'tracker_growth_t_w100', 'Доказ за розміром за 1 с: певність', 'float', 7.0, 0.0, 60.0, 0.5, 'σ',
        'У скільки разів швидкість зміни розміру за 1 с має перевищувати свою похибку',
        'розмір має змінюватися рівно, менше хибних',
        'досить нерівної зміни, більше хибних',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof by size.',
    ),
    _spec(
        'tracker_growth_w200', 'Доказ за розміром за 2 с: зміна', 'float', 0.09, 0.02, 2.0, 0.01, 'ln',
        'Для руху до камери чи від неї: наскільки мають вирости або зменшитися І ширина, І висота бокса за 2 с (натуральний логарифм: 0,18 = на 20 %)',
        'менше хибних, пізніша тривога для тих, хто йде на камеру',
        'швидша тривога на наближення, більше хибних',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof by size.',
    ),
    _spec(
        'tracker_growth_t_w200', 'Доказ за розміром за 2 с: певність', 'float', 6.0, 0.0, 60.0, 0.5, 'σ',
        'У скільки разів швидкість зміни розміру за 2 с має перевищувати свою похибку',
        'розмір має змінюватися рівно, менше хибних',
        'досить нерівної зміни, більше хибних',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof by size.',
    ),
    _spec(
        'tracker_turn_share', 'Доказ руху: рівність третин', 'float', 0.4, 0.0, 0.9, 0.05, '',
        'Вікно ділиться на три частини, і в кожній рух має йти в один бік. Повільніша частина має бути не меншою за цю частку швидшої: те, що гойдається, в одній із них повертає назад',
        'менше хибних від гойдання, але об’єкт, що пригальмував, доводиться пізніше',
        'дозволяє нерівний рух',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof of motion.',
    ),
    _spec(
        'tracker_growth_sides', 'Доказ за розміром: обидві сторони', 'float', 0.6, 0.0, 1.0, 0.05, '',
        'Яку частку середньої зміни розміру має показати кожна зі сторін бокса окремо. Машина, що повертає, змінює лише ширину',
        'менше хибних від поворотів і тіней, але людина, що махає руками, доводиться пізніше',
        '0 — досить, щоб жодна сторона не змінювалася навпаки',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared proof by size.',
    ),
    _spec(
        'tracker_max_step_bodies', 'Трекер: макс. крок (тіла)', 'float', 0.45, 0.3, 2.0, 0.05, 'довжин тіла',
        'Найбільша швидкість центру між сусідніми спостереженнями, у довжинах тіла за 1/25 с (0,45 = 11 тіл за секунду). '
        'Час справжній: загублені кадри не роблять об’єкт швидшим.',
        'Більше: швидші об’єкти зберігають підтвердження, але легше злити окремі блоби в один трек.',
        'Менше: менше хибних злиттів, але швидкі об’єкти можуть не підтвердитися.',
        PIPELINE_ORDER[11], impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Shared implausible-jump guard for both trackers.',
    ),
    _spec(
        'tracker_gating_factor', 'Трекер: гейт-коефіцієнт (legacy)', 'float', 2.0, 1.0, 10.0, 0.1, 'x',
        'Застаріле послаблення порогу біля краю; не впливає на статистичне підтвердження.',
        'Не впливає: край кадру більше не змінює поріг.',
        'Не впливає: край кадру більше не змінює поріг.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=False, guessed=True,
        ui=False,
        note='Застаріле: статистичний тест не має edge-релаксації.',
    ),
    _spec(
        'tracker_max_age', 'Трекер: час життя', 'int', 5, 1, 100, 1, 'кадрів',
        'Скільки аналізованих кадрів трек живе без бокса. Пауза зв’язку до 3 с, коли кадрів немає, трек не старить; після '
        'довшої об’єкт ще шукають до 12 с, далі він вважається новим. '
        'Підтверджений об’єкт після цього ще шукає «пам’ять бокса».',
        'Більше кадрів: краще переживає короткі втрати, довше тримає хибні треки.',
        'Менше кадрів: швидше зникають хибні треки, можна втратити об’єкт.',
        PIPELINE_ORDER[11], impact='accuracy', new=True, guessed=True,
        tracker_class=TRACKER_COMMON,
        tracker_reason='Track lifetime is read by both tracker implementations.',
    ),
    _spec(
        'tracker_identity_reuse_frames', 'Трекер: повторне використання ідентичності (legacy)', 'int', 15, 0, 60, 1,
        'кадрів',
        'Скільки кадрів підтверджений (вже показаний у тривозі) трек може бути втрачений, щоб новий бокс '
        'подібного розміру (площа <= 2x, центр <= 1 висоти) вважався тим самим об’єктом без нової тривоги. '
        'Довша втрата або інший бокс: новий об’єкт, нове підтвердження і нова тривога.',
        'Більше кадрів: менше дублів тривог для мерехтливого об’єкта, але новий об’єкт поруч може '
        'успадкувати стару ідентичність і пропустити тривогу. 15: на кліпах 0/3/8/15 дали однакові пропуски (±1).',
        'Менше кадрів (0 = лише безперервний трек): кожен новий об’єкт дає тривогу, більше дублів.',
        PIPELINE_ORDER[11], impact='accuracy', guessed=True,
        ui=False,
        note='Застаріле (S13 T5): підтверджений об’єкт пам’ятає tracker_box_memory_s.',
    ),
    _spec(
        'ocsort_det_thresh', 'OC-SORT: поріг детекції (legacy)', 'float', 0.8, 0.0, 1.0, 0.05, '',
        'Мінімальна впевненість детекції для OC-SORT.',
        'Вищий поріг: менше хибних детекцій, більше пропусків.',
        'Нижчий поріг: чутливіший трекер, більше хибних треків.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy',
        subsection='OC-SORT', algorithm='ocsort',
        ui=False,
        note='Застаріле (S13 T4): бокс руху не має впевненості, усі детекції рівні; поріг і BYTE не діють.',
    ),
    _spec(
        'ocsort_min_hits', 'OC-SORT: мінімум хітів', 'int', 3, 1, 10, 1, 'хітів',
        'Скільки хітів потрібно для активації треку OC-SORT.',
        'Більше хитів: менше хибних треків, пізніша тривога.',
        'Менше хитів: швидша тривога, більше хибних треків.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy',
        subsection='OC-SORT', algorithm='ocsort',
        tracker_class=TRACKER_OCSORT,
        tracker_reason='Parameter belongs to the OC-SORT implementation.',
    ),
    _spec(
        'ocsort_iou_threshold', 'OC-SORT: IoU', 'float', 0.3, 0.0, 1.0, 0.05, '',
        'Поріг IoU для асоціації OC-SORT.',
        'Вищий поріг: менше переплутувань, більше втрат.',
        'Нижчий поріг: краще утримує треки, але може переплутати їх.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy',
        subsection='OC-SORT', algorithm='ocsort',
        tracker_class=TRACKER_OCSORT,
        tracker_reason='Parameter belongs to the OC-SORT implementation.',
    ),
    _spec(
        'ocsort_ioumin_threshold', 'OC-SORT: частка меншого боксу', 'float', 0.2, 0.0, 1.0, 0.05, '',
        'Пляма належить треку також тоді, коли щонайменше ця частка меншого з двох боксів лежить у більшому: пляма '
        'весь час ділиться, зливається й росте, і звичайний IoU тоді малий. 0 вимикає.',
        'Більша частка: менше переплутувань, але після поділу чи злиття плями об’єкт частіше отримує новий id.',
        'Менша частка: трек краще тримається за частини об’єкта, вищий ризик узяти сусідній об’єкт.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        subsection='OC-SORT', algorithm='ocsort',
        tracker_class=TRACKER_OCSORT,
        tracker_reason='Association rule of the OC-SORT implementation.',
    ),
    _spec(
        'ocsort_center_gate_bodies', 'OC-SORT: центр-гейт (тіла)', 'float', 2.5, 0.0, 10.0, 0.1, 'довжин тіла',
        'Запасний гейт асоціації: допустима відстань між центрами детекції та треку '
        'у довжинах тіла, якщо IoU нижчий за поріг. 0 вимикає запасний гейт.',
        'Більший гейт: краще утримує вузькі й швидкі об’єкти, вищий ризик переплутування.',
        'Менший гейт: менше переплутувань, але швидкі об’єкти можуть отримати новий id.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', new=True, guessed=True,
        subsection='OC-SORT', algorithm='ocsort',
        tracker_class=TRACKER_OCSORT,
        tracker_reason='Centre-distance fallback belongs to the OC-SORT implementation.',
    ),
    _spec(
        'ocsort_delta_t', 'OC-SORT: delta t', 'int', 3, 1, 10, 1, 'кадрів',
        'Інтервал для оцінки швидкості в OC-SORT.',
        'Більший інтервал: стабільніша швидкість, повільніша реакція.',
        'Менший інтервал: швидша реакція, більше шуму в швидкості.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        subsection='OC-SORT', algorithm='ocsort',
        tracker_class=TRACKER_OCSORT,
        tracker_reason='Parameter belongs to the OC-SORT implementation.',
    ),
    _spec(
        'ocsort_asso_func', 'OC-SORT: функція асоціації', 'choice', 'iou', 0, 4, 1, '',
        'Метрика для асоціації детекцій і треків.',
        'GIoU/DIoU/CIoU точніші за IoU, але дорожчі.',
        'IoU найшвидший, але гірше поводиться при перекриттях.',
        PIPELINE_ORDER[11], group='Advanced', impact='both',
        subsection='OC-SORT', algorithm='ocsort',
        tracker_class=TRACKER_OCSORT,
        tracker_reason='Parameter belongs to the OC-SORT implementation.',
        options=('iou', 'giou', 'ciou', 'diou', 'ct_dist'),
    ),
    _spec(
        'ocsort_inertia', 'OC-SORT: інерція', 'float', 0.2, 0.0, 1.0, 0.05, '',
        'Вага напрямку руху при асоціації.',
        'Більша інерція: стабільніші траєкторії, гірша реакція на поворот.',
        'Менша інерція: краще слідує поворотам, більше переплутувань.',
        PIPELINE_ORDER[11], group='Advanced', impact='accuracy', guessed=True,
        subsection='OC-SORT', algorithm='ocsort',
        tracker_class=TRACKER_OCSORT,
        tracker_reason='Parameter belongs to the OC-SORT implementation.',
    ),
    _spec(
        'ocsort_use_byte', 'OC-SORT: BYTE (legacy)', 'bool', False, 0, 1, 1, '',
        'Додає другий етап асоціації для слабких детекцій.',
        'Краще утримує об’єкти, але дорожче й може дати хибні треки.',
        'Швидше й менше хибних треків, але легше втратити об’єкт.',
        PIPELINE_ORDER[11], group='Advanced', impact='both',
        subsection='OC-SORT', algorithm='ocsort',
        ui=False,
        note='Застаріле (S13 T4): бокс руху не має впевненості, усі детекції рівні; поріг і BYTE не діють.',
    ),
    # 12. Тривога та вивід
    _spec(
        'alert_cooldown_s', 'Пауза між тривогами (с)', 'float', 0.1, 0.0, 60.0, 0.1, 'с',
        'Мінімальний інтервал між повторними сповіщеннями.',
        'Більша пауза: менше повторів, можна пропустити нову подію.',
        'Менша пауза: швидші повторні тривоги, більше спаму.',
        PIPELINE_ORDER[12], impact='latency', new=True,
    ),
    _spec(
        'alert_dedup_iou', 'Дедуплікація тривог: IoU', 'float', 0.3, 0.0, 1.0, 0.05, '',
        'Мінімальний IoU з нещодавньою тривогою для придушення повтору.',
        'Більший поріг: менше повторних тривог, можна пропустити нову подію.',
        'Менший поріг: частіші повтори, але чутливіші нові події.',
        PIPELINE_ORDER[12], impact='latency', new=True,
    ),
    _spec(
        'event_ring_frames', 'Скриншоти подій: буфер кадрів', 'int', 15, 5, 60, 1, 'кадрів',
        'Скільки останніх аналізованих кадрів із рамками треків тримається в пам’яті (посилання, без '
        'копій), щоб для нового об’єкта знайти найраніший кадр, де він уже мав рамку (файл _first): '
        'підтвердження руху триває ~1 с, тож кадр підтвердження може бути пізнім. Кадри без жодної '
        'рамки не зберігаються. Пам’ять: до N повних кадрів (1080p ≈ 6 МБ, 4K ≈ 25 МБ кожен), плюс '
        'черга запису до 32 подій по 1–2 повні кадри. Діапазон 5–60, 15 (за замовчуванням) (~0,5 с при 30 к/с, '
        '~1 с при 15 к/с).',
        'Більше: _first ближче до першої появи, але більше пам’яті.',
        'Менше: менше пам’яті, але _first може бути пізнішим.',
        PIPELINE_ORDER[12], impact='latency', new=True, guessed=True,
    ),
    _spec(
        'event_best_window_ms', 'Скриншоти подій: вибір кращого кадру', 'int', 300, 0, 2000, 50, 'мс',
        'Скільки часу потоку після підтвердження нового треку збираються наступні кадри, щоб вибрати '
        'кращий для файлів _full/_annotated/_crop: рамка повністю в кадрі, потім найбільша площа. '
        'Файли пишуться одразу після вікна (або при зупинці/втраті сигналу). На тривогу не впливає. '
        'Діапазон 0–2000 мс, 300 мс (за замовчуванням).',
        'Більше: більший шанс на великий, повний кадр об’єкта, але файли з’являються пізніше.',
        'Менше: файли раніше; 0 — лише вже накопичені кадри до підтвердження включно.',
        PIPELINE_ORDER[12], impact='latency', new=True, guessed=True,
    ),
    _spec(
        'event_jpeg_quality', 'Скриншоти подій: якість JPEG', 'int', 90, 50, 100, 1, '',
        'Якість JPEG для всіх файлів події (_full, _annotated, _crop, _first). Кодування — лише в '
        'потоці запису, не в циклі обробки. Діапазон 50–100, 90 (за замовчуванням).',
        'Більше: чіткіші деталі, більші файли й довше кодування в потоці запису.',
        'Менше: менші файли, більше артефактів стиснення.',
        PIPELINE_ORDER[12], impact='latency', new=True,
    ),
    _spec(
        'event_crop_margin', 'Скриншоти подій: поле обрізки', 'float', 0.15, 0.0, 1.0, 0.05, 'частка',
        'Поле навколо рамки у файлі _crop, частка розміру рамки з кожного боку; обрізка зсувається '
        'всередину кадру. Діапазон 0–1, 0,15 (за замовчуванням).',
        'Більше: більше оточення навколо об’єкта.',
        'Менше: щільніше по об’єкту.',
        PIPELINE_ORDER[12], impact='latency', new=True, guessed=True,
    ),
    _spec(
        'event_crop_min_px', 'Скриншоти подій: мінімальний розмір обрізки', 'int', 160, 32, 1024, 16, 'px',
        'Найменша ширина й висота файлу _crop у пікселях джерела, щоб дрібний об’єкт було видно з '
        'оточенням (не більше за кадр). Діапазон 32–1024 px, 160 px (за замовчуванням).',
        'Більше: більше оточення навколо дрібних об’єктів.',
        'Менше: дрібний об’єкт займає більшу частину обрізки.',
        PIPELINE_ORDER[12], impact='latency', new=True, guessed=True,
    ),
    _spec(
        'alarm_volume_pct', 'Гучність тривоги', 'int', 100, 0, 100, 5, '%',
        'Гучність власного звуку тривоги (assets/alarm.wav: двотон 2,9/1,9 кГц, пік −1 dBFS). '
        'Застосунок може лише зменшити рівень: максимум обмежує системна гучність і гучність '
        'застосунку (python.exe) у мікшері гучності ОС. Діапазон 0–100 %, 100 % (за замовчуванням).',
        'Більше: гучніше, до межі, заданої мікшером ОС.',
        'Менше: тихіше; 0 % — без звуку (для повного вимкнення є «Вимкнути звук тривоги»).',
        PIPELINE_ORDER[12], impact='latency', new=True,
    ),
    _spec(
        'alarm_muted', 'Вимкнути звук тривоги', 'bool', False, 0, 1, 1, '',
        'Повністю вимикає звук тривоги; банер, лічильник подій і скриншоти працюють як завжди. '
        'Поки звук вимкнено, це видно в рядку стану. Окремо від «Підтвердити зміну (вимкнути тривогу)», '
        'яка лише підтверджує поточну тривогу. Вимкнено (за замовчуванням) (звук є).',
        'Увімкнено: тиша при нових об’єктах (ризик не помітити тривогу).',
        'Вимкнено: звук грає до підтвердження, новий об’єкт перезапускає його.',
        PIPELINE_ORDER[12], impact='latency', new=True,
    ),
    # 13. Продуктивність і діагностика
    _spec(
        'analysis_max_stride', 'Пропуск кадрів аналізу: найбільший крок', 'int', 2, 1, 4, 1, 'кадрів',
        'Живе джерело, лише при справжньому перевантаженні: коли p95 повного часу обробки '
        'останніх 30 аналізованих кадрів більший за N періодів кадру (66,7 мс × N при 15 к/с), '
        'аналізується кожен (N+1)-й кадр; назад до N−1 — лише коли p95 нижче 0,8 × (N−1) '
        'періодів. Нижче одного періоду аналізується кожен кадр. Трекер і '
        'підтвердження руху отримують частоту аналізу; max_age у кадрах, тож час утримання '
        'треку зростає з кроком (видно в підказці FPS обробки). Показ відео не пропускає кадрів. '
        '1 вимикає пропуск. Діапазон 1–4, 2 (за замовчуванням).',
        'Більше: тримає навантаження при перевантаженні, але рідший аналіз '
        '(швидкий короткий об’єкт може дати менше спостережень, тривога пізніше на кадр).',
        'Менше: аналізується більше кадрів, але при перевантаженні затримка росте.',
        PIPELINE_ORDER[13], impact='latency', new=True, guessed=True,
    ),
)

PARAM_SPECS = OrderedDict((spec.key, spec) for spec in _SPECS)

RTSP_TIMEOUT_MIGRATION = 'rtsp_timeout_migrated'


def rtsp_open_seconds(settings):
    spec = PARAM_SPECS['rtsp_open_timeout_s']
    return _coerce(spec, settings.get(spec.key, spec.default))


def migrate_rtsp_timeout(stored):
    """Only for unversioned settings. An explicit 5 s after migration stays 5 s."""
    if rtsp_open_seconds(stored) == 5.0:
        stored['rtsp_open_timeout_s'] = PARAM_SPECS['rtsp_open_timeout_s'].default


def model_restart_keys(algorithm):
    """Keys whose change recreates the ``algorithm`` background model."""
    return {
        key
        for key, spec in PARAM_SPECS.items()
        if spec.apply_mode == 'restarts_model' and spec.algorithm in (algorithm, 'all')
    }


def tracker_classification():
    """Return ``(key, class, reason)`` rows for every classified tracker key."""
    return [
        (key, spec.tracker_class, spec.tracker_reason)
        for key, spec in PARAM_SPECS.items()
        if spec.tracker_class
    ]


def visible_tracker_keys(tracker_type):
    """Keys shown for ``tracker_type``: common plus that tracker's own keys."""
    selected = TRACKER_OCSORT if tracker_type == 'ocsort' else TRACKER_SIMPLE
    return frozenset(
        key
        for key, spec in PARAM_SPECS.items()
        if spec.tracker_class in (TRACKER_COMMON, selected)
    )


def print_tracker_classification():
    """Print the tracker applicability table and return its rows."""
    rows = tracker_classification()
    print('key | class | reason')
    for key, tracker_class, reason in rows:
        print('{} | {} | {}'.format(key, tracker_class, reason))
    return rows


# Detection algorithms (P2.1: the legacy CVVideoChange algorithm was removed).
ALGORITHMS = ('mog2', 'gsoc', 'subsense')
DEFAULT_ALGORITHM = 'subsense'
REMOVED_ALGORITHMS = {'cvvideochange': 'CVVideoChange'}
# Settings read only by the removed algorithm: ignored when old settings load.
LEGACY_ONLY_KEYS = frozenset({
    'signal_frames',
    'threshold',
    'artifact_sensitivity',
    'artifact_stable_frames',
    'background_adaptation',
    'corruption_laplacian_threshold',
    'corruption_gradient_std_threshold',
})


def migrate_algorithm(name):
    """(algorithm, message) for a saved algorithm name; message is None unless it changed.

    The removed algorithm falls back to DEFAULT_ALGORITHM; an unknown or empty
    name too. A known name is returned as it is.
    """
    if name in ALGORITHMS:
        return name, None
    if name in REMOVED_ALGORITHMS:
        return DEFAULT_ALGORITHM, (
            'Алгоритм {} вилучено; замість нього вибрано SuBSENSE.'.format(REMOVED_ALGORITHMS[name]))
    if name:
        return DEFAULT_ALGORITHM, 'Невідомий алгоритм «{}»; вибрано SuBSENSE.'.format(name)
    return DEFAULT_ALGORITHM, None


# Internal values are kept for backward compatibility but are implementation
# details, not user controls.
LEGACY_WARMUP_KEYS = ('gsoc_warmup_frames', 'background_frames')
ODD_OR_OFF_KEYS = frozenset({
    'preprocessing_blur_size',
    'morph_open_size',
    'morph_close_size',
})
LEGACY_SUBSENSE_MORPH_KEYS = {
    'morph_open_size': 'subsense_morph_open_size',
    'morph_close_size': 'subsense_morph_close_size',
}
# Kept for backward compatibility with saved settings and old callers.  The
# shared MotionConfirmer intentionally ignores them: motion is measured in body
# lengths and size-only confirmation requires monotonic growth with a nearly
# fixed center.
DEPRECATED_MOTION_KEYS = frozenset({
    'tracker_displacement_pct',
    'tracker_net_displacement_pct',
    'tracker_size_change_weight',
})
INTERNAL_KEYS = frozenset({'ocsort_fixed_score', 'ocsort_max_age'})
INTERNAL_DEFAULTS = {
    'ocsort_fixed_score': 1.0,
    'ocsort_max_age': 15,
}


def default_settings():
    """Build DEFAULT_SETTINGS from the registry, including legacy keys."""
    settings = OrderedDict(
        (key, spec.default) for key, spec in PARAM_SPECS.items()
    )
    settings.update(INTERNAL_DEFAULTS)
    return settings


def migrate_warmup_settings(settings):
    """Copy the first stored legacy warm-up value into ``warmup_frames``.

    The new key always wins.  Legacy keys are preserved so old JSON files and
    QSettings remain loadable, but only ``warmup_frames`` drives the processor.
    """
    result = dict(settings)
    if result.get('warmup_frames') is not None:
        return result
    for key in LEGACY_WARMUP_KEYS:
        if key in result and result[key] is not None:
            result['warmup_frames'] = result[key]
            break
    return result


LEGACY_MIN_AREA_KEY = 'min_area'
# 1920x1080 camera processed at 320x180: one processing pixel = 36 source pixels.
DEFAULT_MIN_AREA_FACTOR = (320.0 * 180.0) / (1920.0 * 1080.0)


DEFAULT_SOURCE_SIZE = (1920, 1080)


def min_area_factor(source_size=None, processing_max_dimension=None):
    """Processing / source area ratio.

    An unknown source is taken as 1920x1080 and an unknown processing size as
    320 px (DEFAULT_MIN_AREA_FACTOR = 1/36).
    """
    if not processing_max_dimension:
        processing_max_dimension = 320
    try:
        width, height = (int(value) for value in (source_size or DEFAULT_SOURCE_SIZE))
    except (TypeError, ValueError):
        return DEFAULT_MIN_AREA_FACTOR
    if width <= 0 or height <= 0:
        return DEFAULT_MIN_AREA_FACTOR
    if max(width, height) <= processing_max_dimension:
        return 1.0
    scale = float(processing_max_dimension) / max(width, height)
    return (max(1, round(width * scale)) * max(1, round(height * scale))) / float(width * height)


def migrate_min_area_settings(settings, source_size=None, processing_max_dimension=None):
    """Convert the old ``min_area`` (source pixels) to ``min_area_px`` once.

    The new key always wins; the old key is dropped so it can never be read
    again with the wrong unit.  A conversion is logged as a warning.
    """
    result = dict(settings)
    old = result.pop(LEGACY_MIN_AREA_KEY, None)
    if old is None or result.get('min_area_px') is not None:
        return result
    try:
        value = float(old)
    except (TypeError, ValueError):
        LOG.warning('Ignoring unreadable old min_area value %r; the default is used', old)
        return result
    if processing_max_dimension is None:
        processing_max_dimension = result.get('processing_max_dimension')
    try:
        processing_max_dimension = int(processing_max_dimension) if processing_max_dimension else None
    except (TypeError, ValueError):
        processing_max_dimension = None
    factor = min_area_factor(source_size, processing_max_dimension)
    result['min_area_px'] = 0 if value <= 0 else max(1, int(round(value * factor)))
    LOG.warning(
        'Converted old min_area=%s (source pixels) to min_area_px=%d (processing pixels, factor %.5f, %s)',
        old, result['min_area_px'], factor,
        'source {}x{}'.format(*source_size) if source_size else 'source unknown: 1920x1080 assumed',
    )
    return result


def migrate_morphology_settings(settings):
    """Map the old SuBSENSE-only kernel sizes onto the shared keys (P2.2).

    A saved shared value wins: the SuBSENSE processor has always run with the
    shared keys, so effective behaviour does not change. The old keys are
    dropped from the result; callers that persist settings remove them once.
    """
    result = dict(settings)
    for key, legacy_key in LEGACY_SUBSENSE_MORPH_KEYS.items():
        legacy = result.pop(legacy_key, None)
        if result.get(key) is None and legacy is not None:
            result[key] = legacy
    return result


def _coerce(spec, value):
    if spec.type == 'bool':
        if isinstance(value, str):
            return value.strip().lower() in ('1', 'true', 'yes')
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return bool(spec.default)
        return bool(min(spec.max, max(spec.min, numeric)))
    if spec.type == 'choice':
        if value in spec.options:
            return value
        try:
            numeric = int(value) if isinstance(spec.default, int) else float(value)
        except (TypeError, ValueError):
            return spec.default
        return numeric if numeric in spec.options else spec.default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return spec.default
    if spec.type == 'int':
        number = int(number)
    return min(spec.max, max(spec.min, number))


def _normalize_odd_or_off(spec, value):
    """Keep kernel and blur sizes odd, with zero reserved for disabled."""
    if spec.key not in ODD_OR_OFF_KEYS or value == 0:
        return value
    value = int(value)
    if value % 2 == 0:
        value += 1
    limit = spec.max if spec.max % 2 else spec.max - 1
    return min(limit, max(1, value))


def sanitize_settings(settings):
    """Clamp and type every registered value; preserve unknown keys."""
    result = dict(settings)
    for key, spec in PARAM_SPECS.items():
        coerced = _coerce(spec, result.get(key, spec.default))
        result[key] = _normalize_odd_or_off(spec, coerced)
    for key, value in INTERNAL_DEFAULTS.items():
        stored = result.get(key, value)
        try:
            if isinstance(value, bool):
                result[key] = str(stored).strip().lower() in ('1', 'true', 'yes') if isinstance(stored, str) else bool(stored)
            elif isinstance(value, float):
                result[key] = float(stored)
            else:
                result[key] = int(stored)
        except (TypeError, ValueError):
            result[key] = value
    variance_keys = ('mog2_var_min', 'mog2_var_init', 'mog2_var_max')
    if all(key in settings for key in variance_keys):
        result['mog2_var_max'] = max(
            result['mog2_var_min'], result['mog2_var_max']
        )
        result['mog2_var_init'] = min(
            result['mog2_var_max'],
            max(result['mog2_var_min'], result['mog2_var_init']),
        )
    return result


# S13 U8: what the Детектор tab shows without «Показати всі параметри»; the rest is 'Advanced'
BASIC_PARAMS = frozenset({
    'corruption_filter_enabled', 'wind_stabilization', 'exposure_guard_enabled', 'brightness_compensation_enabled',
    'preprocessing_blur_size', 'warmup_frames', 'gsoc_replace_rate', 'gsoc_hits_threshold',
    'subsense_min_color_dist_threshold', 'subsense_color_input', 'mog2_var_threshold', 'mog2_history',
    'morph_open_size', 'morph_close_size', 'min_area_px', 'blob_merge_distance', 'fill_ratio',
    'shadow_filter_enabled', 'clean_mask_enabled', 'large_object_min_pct', 'tracker_edge_proof_enabled', 'tracker_type', 'tracker_max_age', 'tracker_box_memory_s', 'alarm_volume_pct', 'alarm_muted', 'analysis_max_stride',
})
for _key, _spec_of in list(PARAM_SPECS.items()):
    if _spec_of.ui:
        PARAM_SPECS[_key] = replace(_spec_of, group='Basic' if _key in BASIC_PARAMS else 'Advanced')
