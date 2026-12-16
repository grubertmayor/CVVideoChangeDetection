"""The learn / calibrate logic behind `joy_probe --learn / --calibrate` (and later the UI "Пульт" tab).

Pure functions over recorded JoystickState lists, so a console tool and a Qt tab drive the same logic:
- noise_levels(rest): per-axis noise at rest (max deviation from the median);
- pick_control(rest, moved): the axis / button / hat that changed most (axes must beat their own noise
  by NOISE_MARGIN and move at least MIN_AXIS_CHANGE), or None;
- switch_positions(values): the distinct positions of an axis used as a 2/3-position switch (clusters
  of values; thresholds halfway between them);
- learn_switch / learn_analog / learn_slider / learn_levels: a Source / mapping entry for one function;
- learn_aux (S8.2): a user function's control (toggle / hold / levels / analog; the kind from the control when not
  asked: a button -> toggle, a slider -> analog, a 3-position switch -> levels, a 2-position one -> hold);
- calibrate(rest, moved): per-axis [min, center, max].
"""
import dataclasses
import statistics

from robot.control_input import AnalogMap, AuxLevelMap, LevelMap, Source, SwitchMap

MIN_AXIS_CHANGE = 0.2             # an axis must move at least this much to count as "moved"
NOISE_MARGIN = 4.0                # ... and at least this many times its noise at rest
CLUSTER_GAP = 0.15                # axis values further apart than this are different switch positions
MIN_CLUSTER_SAMPLES = 3           # a position must be held for a few reads (not a value passed through)
END_TO_END = 1.5                  # 2 positions this far apart (both axis ends): assume a skipped middle

# what to learn, in order: (key, Ukrainian prompt, kind, recommended control on the user's TX12 model, S4.6.7)
FUNCTIONS = (
    ('throttle', 'ГАЗ', 'analog', 'правий стік вперед / назад (CH2)'),
    ('steering', 'КЕРМО', 'analog', 'лівий стік вліво / вправо (CH4)'),
    ('arm', 'ОЗБРОЄННЯ', 'switch', 'перемикач SF (залиште в положенні ARM, яке оберете; CH6)'),
    ('reverse', 'РЕВЕРС', 'switch', 'кнопка SD (кожне натискання перемикає звичайний / реверс)'),
    ('smoothing_switch', 'ЗГЛАДЖУВАННЯ', 'levels', 'перемикач SB (3 положення: вимкнено / середнє / сильне)'),
    ('camera_swap', 'ЗАПАСНА: зміна камери', 'switch', 'кнопка SA (CH8)'),
)
# the journal's name of the control (DeviceMapping label) when the recommended TX12 control was used
RADIO_NAMES = {'arm': 'SF', 'reverse': 'SD', 'smoothing_switch': 'SB', 'camera_swap': 'SA'}
MIN_SLIDER_STEPS = 5              # a slider sweep passes at least this many distinct values (a switch: 2-3)
SLIDER_STEP = 0.05
MIN_SLIDER_RANGE = 1.5            # ... and covers most of the axis (-1..1)
MAX_LEVEL_STEPS = 9               # a 3-position switch: 3 values + a few passed in between; a slider: many
LEFT_IN_POSITION = ('arm',)       # "leave it in the ON position": that position is ON
DEADMAN = ('deadman', 'DEAD-MAN', 'switch', 'кнопка, яку треба тримати під час руху')


@dataclasses.dataclass
class Pick:
    source: Source
    change: float                 # how far it moved (axes, -1..1 units) or 1.0 (button / hat)
    values: list                  # the axis values seen while moving (for switch detection)


def noise_levels(rest):
    """Per axis: max |value - median| over the at-rest reads."""
    if not rest:
        return []
    axes = len(rest[0].axes)
    out = []
    for i in range(axes):
        values = [s.axes[i] for s in rest]
        median = statistics.median(values)
        out.append(max(abs(v - median) for v in values))
    return out


def pick_control(rest, moved, exclude=()):
    """The control that changed most between `rest` and `moved` reads, ignoring noise and `exclude`
    (Source.describe() strings of controls already assigned). Buttons and hats win over axes: a TX12
    channel >= 9 arrives as a button and is unambiguous."""
    if not rest or not moved:
        return None
    exclude = set(exclude)
    base = rest[-1]
    for i in range(len(base.buttons)):
        src = Source('button', i)
        if src.describe() not in exclude and any(s.buttons[i] != base.buttons[i] for s in moved):
            return Pick(src, 1.0, [])
    for i in range(len(base.hats)):
        for direction, bit in (('up', 1), ('right', 2), ('down', 4), ('left', 8)):
            src = Source('hat', i, direction=direction)
            if src.describe() not in exclude and any(s.hats[i] & bit and not base.hats[i] & bit for s in moved):
                return Pick(src, 1.0, [])
    noise = noise_levels(rest)
    best = None
    for i, level in enumerate(noise):
        if any(d in exclude for d in ('axis {}'.format(i), 'axis {} as 2-position switch'.format(i),
                                       'axis {} as 3-position switch'.format(i))):
            continue
        center = statistics.median(s.axes[i] for s in rest)
        values = [s.axes[i] for s in moved]
        change = max(abs(v - center) for v in values)
        if change < max(MIN_AXIS_CHANGE, NOISE_MARGIN * level):
            continue
        if best is None or change > best.change:
            best = Pick(Source('axis', i), change, values)
    return best


def switch_positions(values):
    """Clusters of axis values (a switch held in each position for a few reads) -> sorted centers,
    or [] when the values look like a moving stick (no clear clusters)."""
    clusters = []
    for v in sorted(values):
        if clusters and v - clusters[-1][-1] <= CLUSTER_GAP:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    held = [c for c in clusters if len(c) >= MIN_CLUSTER_SAMPLES]
    return [statistics.median(c) for c in held]


def thresholds(centers):
    return [round((a + b) / 2, 4) for a, b in zip(centers, centers[1:])]


def learn_switch(pick, final_state=None, rest_state=None, left_in_position=False):
    """A SwitchMap from a pick. An axis with 2 or 3 held positions becomes `axis N as switch`; ON is the
    position the control was left in (arm: "leave it in the ARM position") or, for a momentary control
    that went back, every position but the rest one."""
    src = pick.source
    if src.kind == 'axis':
        rest_values = [rest_state.axes[src.index]] * MIN_CLUSTER_SAMPLES if rest_state is not None else []
        centers = switch_positions(pick.values + rest_values)
        if len(centers) not in (2, 3):
            raise ValueError('{}: {} distinct positions seen ({}), expected 2 or 3'.format(
                src.describe(), len(centers), ', '.join('{:+.2f}'.format(c) for c in centers)))
        if len(centers) == 2 and centers[1] - centers[0] >= END_TO_END:
            # a 3-position switch flicked past its middle, or a real 2-position one: either way a middle
            # value (TX12: exactly 0.0) must be a position of its own, not land on a threshold
            centers = [centers[0], (centers[0] + centers[1]) / 2, centers[1]]
        src = Source('axis_switch', src.index, positions=len(centers), thresholds=thresholds(centers))
    src.validate()
    rest_pos = src.position(rest_state) if rest_state is not None else 0
    final_pos = src.position(final_state) if final_state is not None else None
    if left_in_position and final_pos is not None and final_pos == rest_pos:
        # it rested in the ON position already: "every other position" would invert it (review S4.6.6)
        raise ValueError('{}: закінчили в тому ж положенні, з якого почали ({}); почніть з іншого положення '
                         'і залиште в положенні «увімкнено»'.format(src.describe(), final_pos))
    if final_pos is not None and final_pos != rest_pos:
        on = [final_pos]                                   # left in the ON position (arm)
    else:
        count = src.positions if src.kind == 'axis_switch' else 2
        on = [p for p in range(count) if p != rest_pos]    # momentary: anything but rest
    return SwitchMap(src, on)


def learn_analog(pick, invert=False):
    if pick.source.kind != 'axis':
        raise ValueError('{} is not an axis: an analog function needs a stick or slider'.format(
            pick.source.describe()))
    return AnalogMap(Source('axis', pick.source.index), invert=invert)


def learn_slider(pick, final_state):
    """S4.6.6: a slider (S1) moved from the bottom to the top: an AnalogMap with top = +1 (invert when the
    axis falls towards the top). A switch (2-3 held values) or a button is refused."""
    if pick.source.kind != 'axis':
        raise ValueError('{} is not an axis: smoothing needs a slider'.format(pick.source.describe()))
    steps = {round(v / SLIDER_STEP) for v in pick.values}
    if len(steps) < MIN_SLIDER_STEPS:
        raise ValueError('{}: only {} distinct values, a switch rather than a slider; move the slider slowly '
                         'from the bottom to the top'.format(pick.source.describe(), len(steps)))
    if max(pick.values) - min(pick.values) < MIN_SLIDER_RANGE:
        raise ValueError('{}: пройдено лише {:.0%} ходу; ведіть від мінімуму до максимуму'.format(
            pick.source.describe(), (max(pick.values) - min(pick.values)) / 2))
    # the direction of the sweep (minimum first): where the axis was at its ends, in time order
    lo_at = pick.values.index(min(pick.values))
    hi_at = pick.values.index(max(pick.values))
    return AnalogMap(Source('axis', pick.source.index), invert=hi_at < lo_at)


def learn_levels(pick, rest_state):
    """S4.6.7: a 3-position switch (SB) moved off -> medium -> strong: a LevelMap. The positions held in turn
    (the rest position first) must end with an end position, the middle, the other end; the first of those
    three is "off". A slider, a button or a wrong order is refused."""
    src = pick.source
    if src.kind != 'axis':
        raise ValueError('{} is not an axis: smoothing levels need a 3-position switch'.format(src.describe()))
    rest_value = rest_state.axes[src.index]
    values = [rest_value] * MIN_CLUSTER_SAMPLES + list(pick.values)
    if len({round(v / SLIDER_STEP) for v in values}) >= MAX_LEVEL_STEPS:
        raise ValueError('{}: багато різних значень — це повзунок, а не перемикач на 3 положення'.format(
            src.describe()))
    centers = switch_positions(values)
    if len(centers) == 2:                                 # the middle was passed, not held (no END_TO_END guess)
        raise ValueError('{}: середнє положення не втримано; потримайте секунду в кожному з трьох'.format(
            src.describe()))
    if len(centers) != 3:
        raise ValueError('{}: {} distinct positions seen, expected 3 (a 3-position switch)'.format(
            src.describe(), len(centers)))
    switch = Source('axis_switch', src.index, positions=3, thresholds=thresholds(centers)).validate()
    held, run, last = [], 0, None                        # positions held for a few reads, in time order
    for v in values:
        position = sum(1 for cut in switch.cuts() if v > cut)
        run = run + 1 if position == last else 1
        last = position
        if run == MIN_CLUSTER_SAMPLES and (not held or held[-1] != position):
            held.append(position)
    if len(held) < 3 or held[-2] != 1 or held[-3] == 1 or held[-1] != 2 - held[-3]:
        raise ValueError('{}: положення {} — потрібно вимкнено (крайнє) → середнє → сильне (інше крайнє), '
                         'закінчити в «сильне»'.format(src.describe(), ' → '.join(str(p) for p in held)))
    return LevelMap(switch, [held[-3], 1, held[-1]]).validate()


def _held_positions(source, values):
    """The positions of `source` (an axis_switch) held for a few reads, in time order, each change once."""
    held, run, last = [], 0, None
    for v in values:
        position = sum(1 for cut in source.cuts() if v > cut)
        run = run + 1 if position == last else 1
        last = position
        if run == MIN_CLUSTER_SAMPLES and (not held or held[-1] != position):
            held.append(position)
    return held


def learn_aux(pick, kind, rest_state, final_state):
    """S8.2: (kind, entry) for a user function. kind None = from the control: a button / hat -> toggle, an axis with
    many values -> analog (slider), 3 held positions -> levels, 2 -> hold (ON = the position it was left in).
    toggle / hold -> SwitchMap with button_mode; levels -> AuxLevelMap (level 0 = the position it started in, then
    in the order they were held); analog -> AnalogMap (a slider swept from minimum to maximum). ValueError."""
    src = pick.source
    axis = src.kind == 'axis'
    if kind is None:
        if not axis:
            kind = 'toggle'
        elif len({round(v / SLIDER_STEP) for v in pick.values}) >= MAX_LEVEL_STEPS:
            kind = 'analog'
        else:
            rest_values = [rest_state.axes[src.index]] * MIN_CLUSTER_SAMPLES
            kind = 'levels' if len(switch_positions(pick.values + rest_values)) == 3 else 'hold'
    if kind == 'analog':
        if not axis:
            raise ValueError('{} — не повзунок: для analog потрібен повзунок (S1, S2) або стік'.format(src.describe()))
        return kind, learn_slider(pick, final_state)
    if kind == 'levels':
        if not axis:
            raise ValueError('{} — не перемикач: для рівнів потрібен перемикач на 2 або 3 положення'.format(
                src.describe()))
        rest_value = rest_state.axes[src.index]
        values = [rest_value] * MIN_CLUSTER_SAMPLES + list(pick.values)
        centers = switch_positions(values)
        if len(centers) not in (2, 3):
            raise ValueError('{}: {} утриманих положень, потрібно 2 або 3; потримайте секунду в кожному'.format(
                src.describe(), len(centers)))
        if len(centers) == 2 and centers[1] - centers[0] >= END_TO_END:
            # review S8.2: both ends of a 3-position switch, the middle passed: its middle would read as level 0
            raise ValueError('{}: середнє положення не втримано (лише обидва краї); потримайте секунду в кожному з '
                             'трьох'.format(src.describe()))
        switch = Source('axis_switch', src.index, positions=len(centers), thresholds=thresholds(centers)).validate()
        held = _held_positions(switch, values)
        order = list(dict.fromkeys(held))
        if len(order) != len(centers):
            raise ValueError('{}: не всі положення втримано ({}); пройдіть кожне по черзі'.format(
                src.describe(), ' → '.join(str(p) for p in held)))
        return kind, AuxLevelMap(switch, order).validate()
    if kind not in ('toggle', 'hold'):
        raise ValueError('вид функції має бути toggle, hold, levels або analog, а не {!r}'.format(kind))
    entry = learn_switch(pick, final_state=final_state, rest_state=rest_state, left_in_position=axis)
    entry.button_mode = kind
    return kind, entry


def calibrate(rest, moved):
    """Per axis that moved: [min, center, max] (center = median at rest)."""
    out = {}
    if not rest or not moved:                     # nothing arrived (device dropped): no calibration
        return out
    noise = noise_levels(rest)
    for i, level in enumerate(noise):
        center = statistics.median(s.axes[i] for s in rest)
        values = [s.axes[i] for s in moved]
        lo, hi = min(values), max(values)
        if hi - center >= max(MIN_AXIS_CHANGE, NOISE_MARGIN * level) and \
                center - lo >= max(MIN_AXIS_CHANGE, NOISE_MARGIN * level):
            out[str(i)] = [round(lo, 4), round(center, 4), round(hi, 4)]
    return out
