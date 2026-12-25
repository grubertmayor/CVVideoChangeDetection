"""Print the generated settings sidebar for every algorithm/tracker pair.

Run headlessly with the project's Python environment:

    python tools/dump_ui_tree.py [--output path/to/dump.txt]

Output format: ``section -> subsection -> label (key) [NEW]``.
Only widgets that are actually visible for the selected algorithm/tracker are
printed.  ``--output`` writes UTF-8 directly instead of relying on console
encoding.
"""

import argparse
import os
import sys

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QWidget,
)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import MainWindow, SOURCE_WIDGET_KEYS  # noqa: E402
from params import PARAM_SPECS  # noqa: E402


if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass


def effectively_hidden(widget, root):
    current = widget
    while current is not None and current is not root:
        if current.isHidden():
            return True
        current = current.parentWidget()
    return False


def iter_layout(layout):
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item is None:
            continue
        widget = item.widget()
        if widget is not None:
            yield widget
            child_layout = widget.layout()
            if child_layout is not None:
                yield from iter_layout(child_layout)
        child_layout = item.layout()
        if child_layout is not None:
            yield from iter_layout(child_layout)


def render_sidebar(window, algorithm, tracker):
    """Return the visible sidebar as ``section -> subsection -> control`` lines."""
    window.algorithm_combo.setCurrentIndex(
        window.algorithm_combo.findData(algorithm)
    )
    window.settings_values['tracker_type'] = tracker
    window._update_algorithm_controls()

    lines = ['=== algorithm={} tracker={} ==='.format(algorithm, tracker)]
    section = ''
    subsection = ''
    panel = window.params_panel
    for widget in iter_layout(panel.layout()):
        if effectively_hidden(widget, panel):
            continue
        name = widget.objectName()
        if name == 'paramSectionHeading' and isinstance(widget, QLabel):
            section = widget.text()
            subsection = ''
            continue
        if name.startswith('paramSubsection:') and isinstance(widget, QWidget):
            subsection = name.split(':', 1)[1]
            continue
        labels = [
            child
            for child in widget.findChildren(QLabel)
            if child.objectName().startswith('paramLabel:')
        ]
        if not labels:
            continue
        key = labels[0].objectName().split(':', 1)[1]
        badge = ' [NEW]' if any(
            child.objectName() == 'paramBadge:{}'.format(key)
            for child in widget.findChildren(QLabel)
        ) else ''
        lines.append('{} -> {} -> {} ({}){}'.format(
            section, subsection or '-', labels[0].text(), key, badge
        ))
    lines.append('')
    return lines


def dump_sidebar(window, algorithm, tracker):
    """Print one algorithm/tracker sidebar dump (legacy convenience API)."""
    for line in render_sidebar(window, algorithm, tracker):
        print(line)


def collect_lines(window):
    lines = []
    for algorithm in ('mog2', 'gsoc', 'subsense'):
        for tracker in ('simple', 'ocsort'):
            lines.extend(render_sidebar(window, algorithm, tracker))
    return lines


# S10 U0: what each hand-written widget of today's window drives, and its place in the S10 plan.
# (feature, new place). Generated parameter rows take both from PARAM_SPECS.
DETECTOR = 'Детектор'
VIDEO = 'Налаштування → Відео'
FEATURES = {
    'video_transport': ('S13 U6: the transport «Застосувати» gives to every camera of the profile', VIDEO + ' → «Крок 2»'),
    'driving_shortcut': ('S13 U4: Q, «Режим їзди» on / off', 'Керування → «Режим їзди»'),
    'leave_driving_shortcut': ('S13 U4: Esc leaves «Режим їзди»', 'Керування → «Режим їзди»'),
    'save_layout_shortcut': ('S13 U3: C saves the camera layout', 'Керування → «Зберегти як розкладку цього робота»'),
    'video_pair_reset': ('S12 P1: reset the shown pair to its recommended values', VIDEO + ' → «Повернути рекомендовані»'),
    'source_type_combo': ('start form: input source (webcam / video file / RTSP)',
                          'Стартове вікно: «Веб-камера» / «Відеофайл» / «IP-камери і робот»'),
    'algorithm_combo': ('start form: background-subtraction algorithm', DETECTOR + ' → алгоритм'),
    'processing_mode_combo': ('start form: processing_max_dimension (320 / 640 / full)',
                              DETECTOR + ' → розмір обробки'),
    'choose_setup_button': ('start form: open the configuration page', 'Стартове вікно → «Почати»'),
    'hud_kbps': ('S10 U3: video kbit/s on the HUD (display only)', 'Налаштування → Відео → «Показувати кбіт/с»'),
    'ip_profile_combo': ('S10 U2 start form: the robot profile of the IP mode (or cameras only)',
                         'Стартове вікно → «Робот»'),
    'change_setup_button': ('back to the start form (source / algorithm)',
                            'Стартове вікно; у IP-режимі — профіль у верхній панелі'),
    'camera_index': ('webcam device index', 'Класичне вікно (веб-камера), без змін'),
    'connect_camera_button': ('open the webcam', 'Класичне вікно (веб-камера), без змін'),
    'open_video_button': ('choose and open a video file', 'Класичне вікно (відеофайл), без змін'),
    'rtsp_url': ('RTSP URL for this session (not saved)', 'Робот → Профіль → камери (HD URL); U3'),
    'rtsp_sub_url': ("sub-stream URL for «слабкий зв'язок» (not saved)", 'Робот → Профіль → камери (SD URL); U3'),
    'weak_link': ("weak_link_mode: open the sub stream, detector at its native size (<= 640 px)",
                  'прибрати; HD/SD на камеру + «пауза додаткових камер» + кбіт/с у HUD (U3)'),
    'rtsp_transport': ('rtsp_transport TCP / UDP (strict)', 'Робот → Профіль → Камери → Транспорт'),
    'video_apply': ('apply HD/SD options to this profile', VIDEO + ' → Застосувати'),
    'capture_backend': ('capture_backend PyAV / FFmpeg / GStreamer', VIDEO),
    'connect_rtsp_button': ('open the RTSP stream', 'Керування → «Підключити відео» (U3/U4)'),
    'start_detection_button': ('enable detection (warm-up, then detecting)',
                               DETECTOR + ' → увімкнути; верхня панель «Детекція»'),
    'stop_detection_button': ('disable detection', DETECTOR + ' → вимкнути'),
    'pause_button': ('pause / resume a video file', 'Класичне вікно (відеофайл); ' + DETECTOR + ' → пауза'),
    'show_advanced_params': ('show the advanced (rarely changed) parameter rows',
                             DETECTOR + ' → «Показати розширені параметри»'),
    'ignore_mask_button': ('show / hide ROI ignore zones', DETECTOR + ' → ROI'),
    'clear_masks_button': ('clear all ROI ignore zones', DETECTOR + ' → ROI'),
    'apply_roi_button': ('apply the drawn ROI zones to detection', DETECTOR + ' → ROI'),
    'confirm_change_button': ('confirm the change: silence the alarm', DETECTOR + ' → тривога; верхня панель'),
    'stop_source_button': ('stop the source (capture + detection)', 'Керування → «Відключити відео»'),
    'reset_parameters_button': ('reset all parameters to defaults', DETECTOR + ' → «Скинути все»'),
    'save_parameters_button': ('save parameters to a JSON file', DETECTOR + ' → «Зберегти у файл»'),
    'load_parameters_button': ('load parameters from a JSON file', DETECTOR + ' → «Завантажити з файлу»'),
    'output_path': ('annotated AVI output path (video files)', 'Налаштування → Вивід (відеофайл)'),
    'output_fps_spin': ('annotated AVI frame rate (app --fps)', 'Налаштування → Вивід (відеофайл)'),
    'output_browse_button': ('choose the AVI output path', 'Налаштування → Вивід (відеофайл)'),
    'preset_combo': ('optimal preset for the algorithm (day / night ...)', DETECTOR + ' → пресет'),
    'reset_optimal_button': ('reset to the optimal preset', DETECTOR + ' → «Скинути до оптимальних»'),
    'alarm_test_button': ('play the alarm sound for 2 s', DETECTOR + ' → тривога → «Тест звуку»'),
    'roi_shortcut': ('key R: ROI edit mode on / off',
                     DETECTOR + ' → ROI (у IP-режимі R = «Готовність», див. docs/ui_inventory.md)'),
    'readiness_shortcut': ('S10 U4: key R in the IP window: the readiness side panel (the robot process\' check)',
                           'Керування → «Готовність» (R)'),
    'canvas': ('video: ROI drawing (double-click, drag, right-click), boxes, HUD',
               'Керування → камери (подвійний клік лишається для ROI)'),
}
# widgets sharing a row with another setting's widget: their own key
ATTR_KEYS = {'capture_backend': 'capture_backend', 'processing_mode_combo': 'processing_max_dimension',
             'rtsp_transport': 'rtsp_transport'}
SECTION_RESET = ('reset one parameter section to defaults', DETECTOR + ' → «Скинути розділ»')


def _setting_key(widget):
    current = widget
    while current is not None:
        prefix, _sep, key = current.objectName().partition(':')
        if prefix in ('paramControl', 'sourceWidget', 'paramRow', 'legacyRow') and key:
            return key
        current = current.parentWidget()
    return ''


def _widget_text(widget):
    if isinstance(widget, QAbstractButton):
        return widget.text()
    if isinstance(widget, QComboBox):
        return ' / '.join(widget.itemText(i) for i in range(widget.count()))
    if isinstance(widget, QLineEdit):
        return widget.placeholderText() or widget.text()
    return ''


def _page_of(window, widget):
    current = widget
    while current is not None:
        name = current.objectName()
        if name.startswith('page:'):
            return name.split(':', 1)[1]
        current = current.parentWidget()
    return 'window'


def inventory_rows(window):
    """Every interactive widget and shortcut of the window: page, kind, attribute, setting key, text, what it drives
    and its new place in the S10 plan."""
    attributes = {}
    for name, value in vars(window).items():
        if isinstance(value, (QWidget, QShortcut)):
            attributes.setdefault(id(value), name)
    rows = []
    interactive = (QAbstractButton, QComboBox, QAbstractSpinBox, QLineEdit)
    widgets = [w for w in window.findChildren(QWidget)
               if isinstance(w, interactive) and not isinstance(w.parentWidget(), (QAbstractSpinBox, QComboBox))]
    ip_page = getattr(window, 'ip_page', None)      # the S10 IP-camera page is the new UI, not today's: skipped
    if ip_page is not None:
        widgets = [w for w in widgets if w is not ip_page and not ip_page.isAncestorOf(w)
                   or attributes.get(id(w))]        # moved panels keep their window attribute: still listed
    widgets.append(window.canvas)
    for widget in widgets:
        attr = attributes.get(id(widget), '')
        key = ATTR_KEYS.get(attr) or _setting_key(widget)
        if attr in FEATURES:
            drives, target = FEATURES[attr]
        elif widget.objectName() == 'paramSectionReset':
            drives, target = SECTION_RESET
        elif key in PARAM_SPECS:
            spec = PARAM_SPECS[key]
            drives = '{}: {}'.format(key, spec.label)
            target = VIDEO if key in SOURCE_WIDGET_KEYS else '{} → {}'.format(DETECTOR, spec.section)
        else:
            drives, target = '', ''
        rows.append({'page': _page_of(window, widget), 'kind': type(widget).__name__, 'attr': attr, 'key': key,
                     'text': _widget_text(widget), 'drives': drives, 'target': target})
    for shortcut in window.findChildren(QShortcut):
        attr = attributes.get(id(shortcut), '')
        drives, target = FEATURES.get(attr, ('', ''))
        rows.append({'page': 'window', 'kind': 'QShortcut ' + shortcut.key().toString(), 'attr': attr, 'key': '',
                     'text': '', 'drives': drives, 'target': target})
    return rows


def _cell(text):
    return str(text).replace('|', '\\|').replace('\n', ' ')


PLAN_GAPS = """
## Що план S10 не згадує (знайдено в U0)

1. **Копіювання полів перетягуванням** від підпису до підпису (Ctrl+C) — є в сьогоднішній боковій панелі; лишається
   в Детекторі й Налаштуваннях (той самий механізм).
2. **Клавіша R**: сьогодні R = режим редагування ROI, а за планом (U4) R = «Готовність». Пропозиція: у IP-режимі
   R = «Готовність», ROI — подвійним кліком і кнопкою в Детекторі; у класичному вікні R лишається для ROI.
3. **Алгоритм і розмір обробки** вибираються на стартовому екрані. План: «стартове вікно вибирає лише джерело».
   Рішення U2: для веб-камери й відеофайлу вони лишаються на старті (потоки без змін); у IP-режимі вони в Детекторі.
4. **Рядок метрик у заголовку** (кадри/с захоплення, показу, обробки; затримка показу й тривоги; пропуски; биті кадри;
   етапи; «мін. рух») — у плані лише «зрозумілі метрики» Детектора (U8). До U8 рядок переходить у вкладку Детектор
   без змін.
5. **Чип стану** (ГОТОВО / НАЖИВО / ...), рядок стану, лічильник кадрів, кількість регіонів, лічильник подій — у
   плані немає; переходять у Детектор, стан детекції — у верхню панель.
6. **Банер тривоги** з номерами треків — верхня панель «Тривога» + банер над камерою детектора (Керування).
7. **Позначка «ЗВУК ТРИВОГИ ВИМКНЕНО»** у рядку стану — верхня панель «Тривога».
8. **Попередження про викинуті знімки подій** і шлях до папки сесії — Детектор → події (U8).
9. **Мережевий рядок RTSP** (відставання, перепідключення) — HUD камери та верхня панель «Відео».
10. **Перевірка GStreamer** (вибір недоступний, поки триває) — Налаштування → Відео.
11. **`--weak-link` / `--sub-url`** у app.py — у додатку B їх немає; за рішенням користувача `--rtsp` відкриває
    IP-режим із камерою на сеанс (HD = --rtsp, SD = --sub-url, показ SD при --weak-link).
12. **Тест звуку тривоги**, гучність, вимкнення звуку — Детектор → тривога (U8); у плані лише «alarm».
13. **`-nl / --no-loop`** у app.py розбирається, але ніде не використовується (відеофайл і так проходить один раз).
    Місце в UI не потрібне, поки ключ нічого не робить; у реєстрі покриття — Налаштування → Вивід.
"""


def inventory_markdown(window):
    rows = inventory_rows(window)
    lines = ['# Інвентар інтерфейсу app.py (S10 U0)', '',
             'Згенеровано: `python tools/dump_ui_tree.py --inventory --output docs/ui_inventory.md`. '
             'Кожен інтерактивний елемент сьогоднішнього вікна: що він робить і куди переходить за планом S10.', '',
             '| Сторінка | Тип | Атрибут | Ключ налаштування | Текст | Що робить | Нове місце |',
             '| --- | --- | --- | --- | --- | --- | --- |']
    for row in rows:
        lines.append('| {} |'.format(' | '.join(_cell(row[k]) for k in (
            'page', 'kind', 'attr', 'key', 'text', 'drives', 'target'))))
    return '\n'.join(lines) + '\n' + PLAN_GAPS


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', help='write UTF-8 dump to this file')
    parser.add_argument('--inventory', action='store_true',
                        help='S10 U0: every widget of the window and what it drives, as Markdown')
    args = parser.parse_args(argv)

    application = QApplication.instance() or QApplication([])
    window = MainWindow(None, None)
    try:
        if args.inventory:
            payload = inventory_markdown(window)
        else:
            payload = '\n'.join(collect_lines(window)) + '\n'
    finally:
        window.close()
        application.processEvents()

    if args.output:
        with open(args.output, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(payload)
    else:
        sys.stdout.write(payload)


if __name__ == '__main__':
    main()
