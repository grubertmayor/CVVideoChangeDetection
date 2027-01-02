"""S10 U0: where every console command and key lives in the UI (Appendix B of the S10 plan).

    cli_keys('teleop')        # {'--record', '--arm', ...}: read from the tool's own argparse, advanced keys included
    unplaced_keys()           # [(tool, key), ...] with no UI place: must stay empty

A key is placed by an exact entry (tool, key) or by the tool's wildcard (tool, '*'). Interactive console keys
(teleop's Space, SF, R, ...) are entries 'key:<name>'. `Place.step` says which S10 step brings the place; `done`
turns True when it is there: the U10 test requires every place to be done.

Simulation and test tools (fake_robot, sim_rover, ...) run whole from Налаштування → Сервіс (SERVICE_TOOLS);
developer tools stay console only (CONSOLE_ONLY), as the plan decided.
"""
import argparse
import collections
import contextlib
import importlib
import os

Place = collections.namedtuple('Place', 'where step done')

# tool -> module; 'app' is app.py's own command line
TOOLS = {
    'app': 'app',
    'teleop': 'tools.teleop',
    'robot_profile': 'tools.robot_profile',
    'mav_probe': 'tools.mav_probe',
    'joy_probe': 'tools.joy_probe',
    'robot_audit': 'tools.robot_audit',
    'robot_setup': 'tools.robot_setup',
    'robot_aux': 'tools.robot_aux',
    'ride_report': 'tools.ride_report',
    'video_link_check': 'tools.video_link_check',
    'path_mtu_check': 'tools.path_mtu_check',
    'onvif_read': 'tools.onvif_read',
    'rtsp_check': 'tools.rtsp_check',
    'srt_gateway': 'tools.relay.srt_gateway',
}

# started whole as a subprocess from Налаштування → Сервіс (U8)
SERVICE_TOOLS = ('sim_rover', 'sim_rover_wipe', 'fake_robot', 'sim_smoke', 'lossy_relay', 'udp_impair_proxy',
                 'rtsp_impair_proxy', 'bench_camera', 'robot_deps')

CONSOLE_ONLY = ('tools/opt', 'presets', 'eval_events', 'eval_corruption', 'eval_exposure_guard', 'make_eval_clips',
                'latency_bench', 'gst_decoder_bench', 'track_bench', 'obvious_bench', 'session_bench', 'room_bench', 'video_bench', 'ui_paint_bench', 'gst_lock_diff', 'video_clock', 'test', 'build_bgs',
                'install_bgs', 'dump_ui_tree', 'make_alarm_wav', 'setup_gstreamer.ps1', 'tools/relay/install_board.sh',
                'test_frame_processor',
                # SITL probes and bench drivers of the robot work (tools/sim): developer checks
                'arm_probe', 'aux_link_loss_probe', 'command_age', 'detect_check', 'failsafe_probe', 'jerk_probe',
                'manual_probe', 'rc_override_probe', 'reconnect_drive', 'teleop_drive',
                # S12: the link model (fit from ride records)
                'fit_link', 'link_model', 'link_bench',
                # S17: the virtual network of many robots, its long runs, three SITL rovers with one number
                'robot_net', 'robot_soak', 'sitl_net',
                # S20: tools/comparator, training and measuring the comparator network; not part of the program
                'alerts', 'changes', 'choose_own', 'collect', 'dataset', 'describe', 'exam', 'export', 'fetch', 'made', 'measure',
                'pixels', 'sheets', 'sort_window', 'train', 'videos',
                # S21: the catalogue of the false alerts on the real videos
                'false_alerts')

# pixi tasks that are another name of a tool above
PIXI_ALIASES = {'run': 'app', 'run_webcam': 'app'}


def classified(name):
    """True when a tool (module stem or pixi task) has its decision: a UI place, Сервіс, or console only."""
    name = PIXI_ALIASES.get(name, name)
    return name in TOOLS or name in SERVICE_TOOLS or name in CONSOLE_ONLY

_START = 'Стартове вікно'
_PLAN = (
    # app.py
    ('app', 'run', _START, 'U2'),
    ('app', '--input', _START + ' → «Відеофайл»', 'U2'),
    ('app', '--webcam', _START + ' → «Веб-камера»', 'U2'),
    ('app', '--rtsp', 'Робот → Профіль → Камери → HD URL', 'S11'),
    ('app', '--transport', 'Налаштування → Відео → «Транспорт» або ПКМ на камері → TCP / UDP', 'S11'),
    ('app', '--sub-url', 'Робот → Профіль → Камери → SD URL', 'S11'),
    ('app', '--weak-link', 'Камера: ПКМ → «HD / SD»; Керування → «Пауза додаткових камер»', 'U3'),
    ('app', '--output', 'Класичне вікно (відеофайл): «Вихідне відео» → шлях', 'U8'),
    ('app', '--fps', 'Класичне вікно (відеофайл): «Вихідне відео» → «Частота вихідного відео»', 'U8'),
    ('app', '--no-loop', 'Класичне вікно: відео обробляється один раз (цикл не потрібен)', 'U8'),
    # robot tools: all keys of a tool in one place, as Appendix B says
    ('robot_profile', '*', 'Робот → Профіль → Створити / Редагувати профіль, перейменування, камери, «око». '
                           'Зв’язок → Знайти робота', 'S11'),
    ('mav_probe', '*', "Робот → Зв'язок", 'U5'),
    ('path_mtu_check', '*', "Робот → Зв'язок; Налаштування → Перевірка відео", 'U5'),
    ('joy_probe', '*', 'Робот → Пульт; Робот → Функції і кнопки', 'U5'),
    ('robot_audit', '*', 'Робот → Безпека обриву → Перевірити без змін / Переглянути й виправити', 'S11'),
    ('robot_setup', '*', 'Робот → Схема коліс → Спосіб, схема, підсумок', 'S11'),
    ('robot_aux', '*', 'Робот → Функції і кнопки → Дія', 'S11'),
    ('teleop', '*', 'Робот → Параметри керування', 'U5'),
    ('teleop', '--record', 'Керування → «Запис поїздки»', 'U4'),
    ('teleop', '--journal', 'Керування → журнал; Журнал', 'U4'),
    ('teleop', 'key:Space', 'Пробіл / кнопка СТОП верхньої панелі; Pause — глобально', 'U2'),
    ('teleop', 'key:SF', 'Пульт SF (ARM); верхня панель ARM', 'U4'),
    ('teleop', 'key:R', 'Керування → «Готовність» (у вікні G, R редагує зони)', 'S11'),
    ('teleop', 'key:P', 'Робот → Безпека обриву (діалог «Так» / «Скасувати»)', 'U5'),
    ('teleop', 'key:S', 'Робот → Схема коліс → перевірка на підставці', 'U5'),
    ('teleop', 'key:questions', 'Діалоги «Так» / «Скасувати» над відео', 'U4'),
    ('teleop', 'key:status', 'HUD; верхня панель; Журнал → поїздка', 'U4'),
    ('ride_report', '*', 'Журнал → «Звіт поїздки»', 'U8'),
    ('video_link_check', '*', 'Налаштування → Перевірка відео; ПКМ на камері → «Перевірити потік…»', 'U8'),
    ('onvif_read', '*', 'Налаштування → Перевірка відео', 'U8'),
    ('rtsp_check', '*', 'Налаштування → Перевірка відео; ПКМ на камері → «Перевірити потік…»', 'U8'),
    ('srt_gateway', '*', 'Запускається програмою для SRT-камер; Налаштування → Відео', 'U3'),
)

DONE = {                 # (tool, key) whose place exists; filled as the steps land
    ('app', 'run'), ('app', '--input'), ('app', '--webcam'), ('app', '--rtsp'),   # U2: start window
    ('teleop', 'key:Space'),                                                      # U2: Space / Pause / СТОП
    ('app', '--transport'), ('app', '--sub-url'), ('app', '--weak-link'),         # U3: cameras
    ('srt_gateway', '*'),                                                         # U3: started for SRT cameras
    ('teleop', '--record'), ('teleop', '--journal'), ('teleop', 'key:SF'),       # U4: the robot process
    ('teleop', 'key:R'), ('teleop', 'key:questions'), ('teleop', 'key:status'),
    ('robot_profile', '*'), ('mav_probe', '*'), ('path_mtu_check', '*'), ('joy_probe', '*'),   # U5: Робот tab
    ('robot_audit', '*'), ('robot_setup', '*'), ('robot_aux', '*'), ('teleop', '*'),
    ('teleop', 'key:P'), ('teleop', 'key:S'),
    ('app', '--output'), ('app', '--fps'), ('app', '--no-loop'),                  # U8: the classic window's output
    ('ride_report', '*'),                                                         # U8: Журнал → «Звіт поїздки»
    ('video_link_check', '*'), ('onvif_read', '*'), ('rtsp_check', '*'),          # U8: Налаштування → Перевірка
}

PLACES = {(tool, key): Place(where, step, (tool, key) in DONE) for tool, key, where, step in _PLAN}


class _Captured(Exception):
    def __init__(self, parser):
        super().__init__('parser captured')
        self.parser = parser


@contextlib.contextmanager
def _capture_parser():
    """parse_args / parse_known_args raise _Captured(parser) instead of parsing: the tool's parser without running
    the tool."""
    names = ('parse_known_args', 'parse_known_intermixed_args')
    originals = {name: getattr(argparse.ArgumentParser, name) for name in names}

    def capture(self, *args, **kwargs):
        raise _Captured(self)

    for name in names:
        setattr(argparse.ArgumentParser, name, capture)
    try:
        yield
    finally:
        for name, original in originals.items():
            setattr(argparse.ArgumentParser, name, original)


def tool_parser(tool):
    module = importlib.import_module(TOOLS[tool])
    if hasattr(module, 'build_parser'):
        return module.build_parser()
    with _capture_parser():
        try:
            if tool == 'app':
                module.parse_arguments([])
            elif hasattr(module, 'parse_args'):
                module.parse_args([])
            else:
                module.main([])
        except _Captured as captured:
            return captured.parser
    raise RuntimeError('{}: no argparse parser found'.format(tool))


_HELP = ('-h', '--help', '--help-advanced')


def _option_name(action):
    longs = [s for s in action.option_strings if s.startswith('--')]
    return (longs or action.option_strings)[0]


def _parser_keys(parser, prefix=''):
    keys = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                keys.add(prefix + name)
                keys |= _parser_keys(sub, prefix + name + ' ')
        elif action.option_strings:
            if not set(action.option_strings) & set(_HELP):
                keys.add(prefix + _option_name(action))
        elif action.choices:
            keys |= {prefix + str(choice) for choice in action.choices}
    return keys


RUN = 'run'             # the tool run as such (path_mtu_check has operands only)


def cli_keys(tool):
    """Every command-line key of a tool: the run itself ('run'), options (advanced too), subcommands ('add') and
    their options ('add --sysid'), choices of positional arguments, the action words a tool reads itself
    (robot_aux: ACTIONS). Plain operands (an address, a file) are not keys."""
    keys = {RUN} | _parser_keys(tool_parser(tool))
    actions = getattr(importlib.import_module(TOOLS[tool]), 'ACTIONS', ())
    return keys | {str(action) for action in actions}


def place_of(tool, key):
    return PLACES.get((tool, key)) or PLACES.get((tool, '*'))


def unplaced_keys():
    missing = []
    for tool in TOOLS:
        for key in sorted(cli_keys(tool)):
            if place_of(tool, key) is None:
                missing.append((tool, key))
    return missing


def coverage_table():
    """Markdown rows «tool | key | place | step | done» for the docs."""
    rows = ['| Консоль | Ключ | Місце в інтерфейсі | Крок | Є |', '| --- | --- | --- | --- | --- |']
    for (tool, key), place in sorted(PLACES.items()):
        rows.append('| {} | {} | {} | {} | {} |'.format(tool, 'усі ключі' if key == '*' else key, place.where,
                                                        place.step, '✓' if place.done else '—'))
    return '\n'.join(rows)


# -- PARAM_SPECS keys (U10) --------------------------------------------------------------------------------------
# A key's place is the window widget named '<prefix><key>' (generated rows, Налаштування → Відео, the classic
# window's own controls), or one of the two tables below.
PARAM_WIDGET_PREFIXES = ('paramRow:', 'sourceWidget:', 'legacyRow:', 'settingControl:')
PARAM_OTHER_PLACES = {   # key -> (window attribute, place)
    'capture_backend': ('capture_backend', 'Налаштування → Відео → «Бекенд захоплення»'),
    'rtsp_transport': ('video_transport', 'Налаштування → Відео → «Транспорт»'),
    'weak_link_mode': ('camera_editor', 'Робот → Профіль → Камери: показаний потік HD / SD кожної камери (старе '
                                        'значення переноситься в камери один раз)'),
}
PARAM_NO_UI = {          # key -> why it has no control: kept only so old saved settings load
    'background_frames': 'стара назва warmup_frames («Кадрів прогрівання»)',
    'gsoc_warmup_frames': 'стара назва warmup_frames («Кадрів прогрівання»)',
    'tracker_displacement_pct': 'legacy: ігнорується (MotionConfirmer)',
    'tracker_motion_window': 'legacy: ігнорується (MotionConfirmer)',
    'tracker_net_displacement_pct': 'legacy: ігнорується (MotionConfirmer)',
    'tracker_path_efficiency': 'legacy: ігнорується (MotionConfirmer)',
    'tracker_direction_consistency': 'legacy: ігнорується (MotionConfirmer)',
    'tracker_size_change_weight': 'legacy: ігнорується (MotionConfirmer)',
    'tracker_gating_factor': 'legacy: ігнорується (MotionConfirmer)',
    'tracker_min_displacement_bodies': 'legacy: ігнорується (S13 T2, вікна «Доказ руху»)',
    'tracker_t_stat_min': 'legacy: ігнорується (S13 T2, вікна «Доказ руху»)',
    'tracker_straightness_min': 'legacy: ігнорується (S13 T2, вікна «Доказ руху»)',
    'tracker_stat_window_min': 'legacy: ігнорується (S13 T2, вікна «Доказ руху»)',
    'tracker_stat_window_max': 'legacy: ігнорується (S13 T2, вікна «Доказ руху»)',
    'tracker_min_size_growth': 'legacy: ігнорується (S13 T2, вікна «Доказ руху»)',
    'tracker_size_growth_cv': 'legacy: ігнорується (S13 T2, вікна «Доказ руху»)',
    'tracker_stillness_bodies': 'legacy: ігнорується (S13 T2, вікна «Доказ руху»)',
    'tracker_identity_reuse_frames': 'legacy: ігнорується (S13 T5, tracker_box_memory_s)',
    'ocsort_det_thresh': 'legacy: ігнорується (S13 T4, бокси руху без впевненості)',
    'ocsort_use_byte': 'legacy: ігнорується (S13 T4, бокси руху без впевненості)',
}


def param_place(window, key):
    """The widget of a PARAM_SPECS key in the window, or None (PARAM_NO_UI keys: always None)."""
    from PySide6.QtWidgets import QWidget
    if key in PARAM_OTHER_PLACES:
        return getattr(window, PARAM_OTHER_PLACES[key][0], None) or getattr(window.ip_page, PARAM_OTHER_PLACES[key][0],
                                                                            None)
    for prefix in PARAM_WIDGET_PREFIXES:
        widget = window.findChild(QWidget, prefix + key)
        if widget is not None:
            return widget
    return None


GUIDE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'docs', 'ui_guide.md')
TABLE_START, TABLE_END = '<!-- coverage-table:start -->', '<!-- coverage-table:end -->'


def guide_with_table(text):
    """docs/ui_guide.md with Appendix B's table regenerated between its markers."""
    head, rest = text.split(TABLE_START, 1)
    _old, tail = rest.split(TABLE_END, 1)
    return '{}{}\n{}\n{}{}'.format(head, TABLE_START, coverage_table(), TABLE_END, tail)


if __name__ == '__main__':          # python -m ui.coverage: rewrite Appendix B of docs/ui_guide.md
    with open(GUIDE, encoding='utf-8') as f:
        updated = guide_with_table(f.read())
    with open(GUIDE, 'w', encoding='utf-8', newline='\n') as f:
        f.write(updated)
    print('{}: {} rows'.format(GUIDE, len(PLACES)))
