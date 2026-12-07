"""The learn / calibrate logic behind `joy_probe --learn / --calibrate` (and later the UI "Пульт" tab).

Pure functions over recorded JoystickState lists, so a console tool and a Qt tab drive the same logic:
- noise_levels(rest): per-axis noise at rest (max deviation from the median);
- pick_control(rest, moved): the axis / button / hat that changed most (axes must beat their own noise
  by NOISE_MARGIN and move at least MIN_AXIS_CHANGE), or None;
- switch_positions(values): the distinct positions of an axis used as a 2/3-position switch (clusters
  of values; thresholds halfway between them);
- learn_switch / learn_analog: a Source / mapping entry for one function;
- calibrate(rest, moved): per-axis [min, center, max].
"""
import dataclasses
import statistics

from robot.control_input import AnalogMap, Source, SwitchMap

MIN_AXIS_CHANGE = 0.2             # an axis must move at least this much to count as "moved"
NOISE_MARGIN = 4.0                # ... and at least this many times its noise at rest
CLUSTER_GAP = 0.15                # axis values further apart than this are different switch positions
MIN_CLUSTER_SAMPLES = 3           # a position must be held for a few reads (not a value passed through)
END_TO_END = 1.5                  # 2 positions this far apart (both axis ends): assume a skipped middle

# what to learn, in order: (key, Ukrainian prompt, kind, recommended control on the TX12 "Rover" model)
FUNCTIONS = (
    ('throttle', 'ГАЗ', 'analog', 'правий стік вперед / назад (CH2)'),
    ('steering', 'КЕРМО', 'analog', 'лівий стік вліво / вправо (CH1)'),
    ('arm', 'ОЗБРОЄННЯ', 'switch', 'перемикач SF (озброює лише нижнє положення, CH5)'),
    ('mode', 'РЕЖИМ', 'mode', 'перемикач SC: верх = MANUAL, середина = HOLD, низ = запасне (CH6)'),
    ('estop', 'АВАРІЙНА ЗУПИНКА', 'switch', 'кнопка SD (CH7)'),
    ('camera_swap', 'ЗАПАСНА: зміна камери', 'switch', 'кнопка SA (CH8)'),
)
DEADMAN = ('deadman', 'DEAD-MAN', 'switch', 'кнопка, яку треба тримати під час руху')
DEFAULT_MODES = ['MANUAL', 'HOLD', '']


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


def learn_switch(pick, final_state=None, rest_state=None, modes=None):
    """A SwitchMap from a pick. An axis with 2 or 3 held positions becomes `axis N as switch`; ON is the
    position the control was left in (arm: "leave it in the ARM position") or, for a momentary control
    that went back, every position but the rest one. `modes` makes it the mode switch: modes[0] goes to
    the position the switch was left in, the next ones to the positions nearest to it (TX12 SC left up:
    up = MANUAL, middle = HOLD, down = spare, whichever axis end "up" is)."""
    src = pick.source
    made_up_middle = False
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
            made_up_middle = True
        src = Source('axis_switch', src.index, positions=len(centers), thresholds=thresholds(centers))
    src.validate()
    if modes is not None:
        count = src.positions if src.kind == 'axis_switch' else 2
        first = src.position(final_state) if final_state is not None else 0
        order = sorted(range(count), key=lambda p: (abs(p - first), p))
        if made_up_middle:                 # never seen: a 2-position switch names both ends, middle spare
            order = [p for p in order if p != 1]
        names = [''] * count
        for position, name in zip(order, modes):
            names[position] = name
        return SwitchMap(src, list(range(count)), names)
    rest_pos = src.position(rest_state) if rest_state is not None else 0
    final_pos = src.position(final_state) if final_state is not None else None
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
