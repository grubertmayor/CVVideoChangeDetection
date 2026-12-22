"""Battery warnings for the operator (S5.3), Qt-free.

    watch = BatteryWatch(TelemetrySettings())
    event = watch.update(telemetry.snapshot(), time.perf_counter())   # None or a BatteryEvent to journal
    watch.level                                                         # None (not known yet), 'ok', 'low', 'critical'

The level comes from the same inputs as the telemetry's battery_level (the lowest cell, or pack / cells,
against battery_cell_low_v / battery_cell_crit_v, worsened by the autopilot's remaining %), with two
additions so that it does not flap with the voltage sag while driving:
- a level changes only after it held battery_hold_s (3 s) on fresh data; stale or missing data restarts
  the wait and changes nothing;
- going back up needs the cell battery_hysteresis_v (0.05 V) above the threshold it fell through, and the
  remaining % REMAINING_HYSTERESIS_PCT (2 %) above its threshold (some autopilots estimate it from the voltage);
- while the level keeps changing in one direction (low <-> critical while falling, or anything before the
  first confirmation) the hold is not restarted: after battery_hold_s the mildest level seen in that time is
  confirmed, so a pack sagging between low and critical still gets its warning;
- stale or missing data restarts the wait; current() is then None (never "ok" from old data).

Warnings only: nothing is sent to the robot (user decision 5, docs/robot_params.md). The autopilot's own
battery STATUSTEXT goes to the journal as any STATUSTEXT does.
"""
import dataclasses

from robot.journal import CRITICAL, INFO, WARNING

OK, LOW, CRIT = 'ok', 'low', 'critical'
RANK = {OK: 0, LOW: 1, CRIT: 2}
JOURNAL_LEVEL = {OK: INFO, LOW: WARNING, CRIT: CRITICAL}
TITLE = {LOW: 'Батарея низька', CRIT: 'Батарея критично низька', OK: 'Батарея: заряд відновився'}
EPS = 1e-6
REMAINING_HYSTERESIS_PCT = 2.0


@dataclasses.dataclass(frozen=True)
class BatteryEvent:
    level: str             # the new level: 'ok', 'low', 'critical'
    journal_level: str     # ІНФО / ПОПЕРЕДЖЕННЯ / КРИТИЧНО
    text: str


def describe(snap):
    """'10.35 В (3S оцінка, 3.45 В на банку), 40 %' from a telemetry snapshot."""
    parts = []
    volts = snap.battery_voltage.value
    cells = snap.battery_cells.value
    cell = snap.battery_cell_min.value
    text = '{:.2f} В'.format(volts) if volts is not None else 'напруга невідома'
    if cells and cell is not None:
        if snap.battery_cells_from == 'BATTERY_STATUS':
            text += ' ({}S, мін. банка {:.2f} В)'.format(cells, cell)
        elif snap.battery_cells_from == 'estimated':
            text += ' ({}S оцінка, {:.2f} В на банку)'.format(cells, cell)
        else:
            text += ' ({}S, {:.2f} В на банку)'.format(cells, cell)
    parts.append(text)
    remaining = snap.battery_remaining.value
    if remaining is not None and not snap.battery_remaining.stale:
        parts.append('{:.0f} %'.format(remaining))
    return ', '.join(parts)


class BatteryWatch:
    def __init__(self, settings):
        settings.validate()
        self.settings = settings
        self.level = None              # confirmed level (kept through stale data; see current())
        self.fresh = False             # the last update had fresh battery data
        self._since = None             # start of the hold for a change, None = no change pending
        self._direction = None         # +1 worse / -1 better than the confirmed level, 0 = first level
        self._seen = None              # the mildest level seen in that direction during the hold

    def _level_for(self, cell, remaining):
        """The level these values mean, seen from the confirmed level: leaving a worse level upward needs
        the hysteresis on top of the threshold it fell through."""
        s = self.settings
        rank = RANK.get(self.level, 0)
        crit_v = s.battery_cell_crit_v + (s.battery_hysteresis_v if rank >= 2 else 0.0)
        low_v = s.battery_cell_low_v + (s.battery_hysteresis_v if rank >= 1 else 0.0)
        level = 2 if cell <= crit_v + EPS else 1 if cell <= low_v + EPS else 0
        if remaining is not None:
            crit_pct = s.battery_remaining_crit_pct + (REMAINING_HYSTERESIS_PCT if rank >= 2 else 0.0)
            low_pct = s.battery_remaining_low_pct + (REMAINING_HYSTERESIS_PCT if rank >= 1 else 0.0)
            if remaining <= crit_pct:
                level = max(level, 2)
            elif remaining <= low_pct:
                level = max(level, 1)
        return (OK, LOW, CRIT)[level]

    def update(self, snap, now):
        """Feed one snapshot; returns a BatteryEvent when the confirmed level changes to one the operator must
        read about (any change except the first 'ok'), else None."""
        cell = snap.battery_cell_min
        self.fresh = cell.value is not None and not cell.stale
        if not self.fresh:
            self._since = None
            return None
        remaining = snap.battery_remaining
        pct = remaining.value if remaining.value is not None and not remaining.stale else None
        level = self._level_for(cell.value, pct)
        if level == self.level:
            self._since = None
            return None
        direction = 0 if self.level is None else (1 if RANK[level] > RANK[self.level] else -1)
        if self._since is None or direction != self._direction:
            self._since, self._direction, self._seen = now, direction, level
        elif direction == 1:
            self._seen = min(self._seen, level, key=RANK.get)          # falling: the mildest worse level
        elif direction == -1:
            self._seen = max(self._seen, level, key=RANK.get)          # rising: the least recovered level
        else:
            self._seen = level                                         # first level: the latest
        if now - self._since < self.settings.battery_hold_s - EPS:
            return None
        old, self.level, level = self.level, self._seen, self._seen
        self._since = None
        if old is None and level == OK:
            return None
        title = TITLE[level]
        if level == LOW and old == CRIT:
            title = 'Батарея низька (заряд відновився з критичного)'
        return BatteryEvent(level, JOURNAL_LEVEL[level], '{}: {}'.format(title, describe(snap)))

    def current(self):
        """The confirmed level while the data is fresh, else None (never "ok" from old data)."""
        return self.level if self.fresh else None

    def status_text(self):
        """For the operator's status line: '' when ok or unknown."""
        if self.level == LOW:
            return 'БАТАРЕЯ НИЗЬКА'
        if self.level == CRIT:
            return 'БАТАРЕЯ КРИТИЧНА'
        return ''
