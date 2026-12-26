"""S15 V4: the small plate in the corner of a camera's picture: how far behind (ms), lost packets, bitrate, HD / SD.

    plate = VideoPlate()                                    # one per camera
    canvas.set_hud_text(plate.text(worker, now, 'SD'))      # '' when the worker says nothing about itself

«мс» is how far the picture is behind its own best moment (arrival against the stream's clock): a backlog or a stall is
in it, the constant way from the lens to the screen is not. A state in words only when something is wrong; without
packets no old numbers. Numbers change at most once a second, a state at once.
"""
import re

from video_stats import loss_text

EVERY_S = 1.0
STREAM_LABELS = {'hd': 'HD', 'sd': 'SD'}
STATES = {'catchup': 'наздоганяю', 'loss': 'втрата пакетів', 'no_signal': 'немає сигналу',
          'damaged': 'пошкоджений кадр від камери', 'late': 'затримка потоку',      # S16 B6: TCP loses nothing itself
          'dead': 'з’єднання втрачено', 'reconnect': 'перепідключення'}
WITH_NUMBERS = ('ok', 'loss', 'damaged', 'late', 'catchup')      # data flows in these states
REPAIRED = {'tcp': 'TCP', 'srt': 'SRT'}           # the transport repairs a loss itself: it shows as delay
DIGITS = (('мс', 3), ('%', 2), ('кбіт/с', 4))     # room kept for each number: the plate does not jump with every digit
MENU_TEXT = 'Показувати дані відео'
MENU_TIP = ('[NEW] Маленький підпис у кутку цієї камери: мс — на скільки картинка відстає від свого найкращого моменту '
            '(це не весь шлях від об’єктива); втрати — частка пакетів, що не дійшли за останні 10 с (через TCP і SRT '
            'втрачене надсилається ще раз, тому відсотка немає); кбіт/с — скільки відео приходить. '
            'За замовчуванням: основна камера — так, додаткові — ні.')
FFMPEG_TIP = ' Втрати і кбіт/с: FFmpeg цього не повідомляє, доступно з PyAV і GStreamer.'


def state_words(state, attempt=None):
    if state == 'switch':
        return 'перемикаю на {}'.format(attempt)
    words = STATES.get(state, state)
    return '{} · спроба {}'.format(words, attempt) if state == 'reconnect' and attempt else words


def plate_text(state, lag_ms, numbers, stream, attempt=None):
    """``numbers``: worker.link_numbers() (None: the backend does not say, or nothing arrives)."""
    if state not in WITH_NUMBERS:
        return 'відео: ' + state_words(state, attempt)
    parts, loss = [], (numbers or {}).get('loss')
    held = state in ('loss', 'damaged', 'late') and loss is None       # the picture waits for a key frame; on UDP it goes on, the figure tells
    if state == 'catchup' or held:
        parts.append('відео: ' + state_words(state))
    if lag_ms is not None and not held:
        parts.append('{:.0f} мс'.format(lag_ms))
    if numbers is not None:
        if loss is not None:
            parts.append('втрати ' + loss_text(loss))
        elif numbers.get('kind') in REPAIRED:
            parts.append(REPAIRED[numbers['kind']])
        if numbers.get('kbps') is not None:
            parts.append('{:.0f} кбіт/с'.format(numbers['kbps']))
    if stream:
        parts.append(stream)
    return ' · '.join(parts)


def widest(text):
    """The text with every number at its usual width: what the plate is measured with."""
    for unit, digits in DIGITS:
        text = re.sub(r'(<?\d+)(?= {})'.format(re.escape(unit)), lambda m: '0' * max(digits, len(m.group(1))), text)
    return text


class VideoPlate:
    def __init__(self):
        self._state = self._stream = None
        self._text, self._at = '', None

    def text(self, worker, now, stream, stalled=False, srt=False, pair=None):
        """``stalled``: no new frame for the stall timeout (OpenCV and GStreamer have no state of their own);
        ``srt``: the camera's transport, its local gateway speaks TCP; ``pair``: (state, attempt) already read."""
        state, attempt = pair or worker.hud_state()
        if state in WITH_NUMBERS and stalled:
            state = 'no_signal'
        key = state, attempt if state in ('reconnect', 'switch') else None
        if key == self._state and stream == self._stream and self._at is not None and now - self._at < EVERY_S:
            return self._text
        numbers = worker.link_numbers() if state in WITH_NUMBERS else None
        if numbers is not None and srt:
            numbers = dict(numbers, kind='srt', loss=None)
        self._state, self._stream, self._at = key, stream, now
        self._text = plate_text(state, worker.take_metrics().get('stream_lag_ms'), numbers, stream, attempt)
        return self._text
