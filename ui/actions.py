"""S10 U2: program actions that several controls trigger (the U6 catalog grows from here).

STOP is the first: Space in the window, the top bar's button, Pause anywhere in Windows (ui.global_hotkey), later the
remote. Every request is journaled with where it came from; the robot part (neutral + DISARM, TeleopLoop) is
connected in U4 through `stop_handlers`.
"""
import logging

from PySide6.QtCore import QObject, Signal

from ui.journal_model import SOURCE_KEYBOARD, SOURCE_SCREEN, WARNING

log = logging.getLogger(__name__)

STOP_SPACE = (SOURCE_KEYBOARD, 'Пробіл')
STOP_BUTTON = (SOURCE_SCREEN, 'кнопка СТОП')
STOP_PAUSE = (SOURCE_KEYBOARD, 'Pause (глобально)')
NO_ROBOT = 'робота не підключено: нема що зупиняти'


class Actions(QObject):
    stopRequested = Signal(str, str)          # origin, control

    def __init__(self, journal, parent=None):
        super().__init__(parent)
        self.journal = journal
        self.stop_handlers = []               # callables(origin, control) -> True when a robot was stopped
        self.stop_count = 0

    def stop(self, origin, control):
        """STOP from a control: the handlers act, the journal says who asked and what happened."""
        self.stop_count += 1
        stopped = False
        for handler in list(self.stop_handlers):
            try:
                stopped = bool(handler(origin, control)) or stopped
            except Exception as error:        # STOP goes on to the other handlers and the journal
                log.error('STOP handler failed: %s', error)
                self.journal.add(WARNING, 'програма', 'СТОП: помилка обробника: {}'.format(error))
        self.journal.operator(origin, '{} → СТОП{}'.format(control, '' if stopped else ' ({})'.format(NO_ROBOT)))
        self.stopRequested.emit(origin, control)
        return stopped
