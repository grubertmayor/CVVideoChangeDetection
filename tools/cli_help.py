"""Short and advanced help for the robot tools (S6.10.7).

`--help` lists only the keys of normal use. `--help-advanced` (or `--help --all`) also lists the advanced ones, in
their own section. Advanced keys work the same whether or not they are shown.
"""
import argparse
import sys

ADVANCED_TITLE = 'розширені параметри'
ADVANCED_FLAG = '--help-advanced'


class _AdvancedHelp(argparse.Action):
    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        parser.print_advanced_help()
        parser.exit()


class _Formatter(argparse.RawDescriptionHelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        return super().add_usage(usage, actions, groups, 'використання: ' if prefix is None else prefix)


class Parser(argparse.ArgumentParser):
    """ArgumentParser with add_advanced(): an option hidden from --help, shown by --help-advanced; Ukrainian
    headings."""

    def __init__(self, *args, advanced_flag=True, **kwargs):
        kwargs.setdefault('formatter_class', _Formatter)
        kwargs['add_help'] = False
        kwargs.setdefault('allow_abbrev', False)    # «--all» must never become --allow-special (review)
        super().__init__(*args, **kwargs)
        self._positionals.title = 'що вказати'
        self._optionals.title = 'параметри'
        self._advanced = []
        self._advanced_group = None
        self.add_argument('-h', '--help', action='help', default=argparse.SUPPRESS,
                          help='коротка довідка (звичайні параметри)')
        if advanced_flag:
            self.add_argument(ADVANCED_FLAG, action=_AdvancedHelp,
                              help='показати також розширені параметри (те саме: --help --all)')

    def _print_message(self, message, file=None):
        """Ukrainian help also into a redirected stdout in an ANSI code page: unknown characters replaced."""
        if not message:
            return
        file = file or sys.stderr
        try:
            file.write(message)
        except UnicodeEncodeError:
            encoding = getattr(file, 'encoding', None) or 'ascii'
            file.write(message.encode(encoding, 'replace').decode(encoding))
        except (AttributeError, OSError):
            pass

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, '{}: помилка: {}\n'.format(self.prog, message))

    def add_advanced(self, *names, help, **kwargs):
        """An option of the advanced help: hidden from --help, works always."""
        if self._advanced_group is None:
            self._advanced_group = self.add_argument_group(ADVANCED_TITLE)
        action = self._advanced_group.add_argument(*names, help=argparse.SUPPRESS, **kwargs)
        self._advanced.append((action, help))
        return action

    def advanced_names(self):
        return [action.option_strings[0] if action.option_strings else action.dest for action, _ in self._advanced]

    def format_advanced_help(self):
        for action, text in self._advanced:
            action.help = text
        try:
            return self.format_help()
        finally:
            for action, _ in self._advanced:
                action.help = argparse.SUPPRESS

    def print_advanced_help(self, file=None):
        self._print_message(self.format_advanced_help(), file or sys.stdout)

    def parse_known_args(self, args=None, namespace=None):
        argv = sys.argv[1:] if args is None else list(args)
        if '--all' in argv and ('-h' in argv or '--help' in argv):
            self.print_advanced_help()
            self.exit()
        return super().parse_known_args(argv, namespace)


# shared texts
CONNECTION_HELP = ('назва профілю робота (pixi run robot_profile add ...); АДРЕСА ПОРТ — програма сама визначить '
                   'tcp / udp клієнт чи прослуховування (S9.2); serial [COM5] — пошук робота на COM-портах; або явно '
                   'ТРАНСПОРТ АДРЕСА ПОРТ ({}), serial COM5 57600, рядок pymavlink tcp:АДРЕСА:ПОРТ, '
                   'udpout:АДРЕСА:ПОРТ, udpin:[АДРЕСА:]ПОРТ')
REDETECT_HELP = ('NEW. Профіль, визначений автоматично, не підключився за стільки секунд: один раз підказати «pixi run '
                 'robot_profile detect НАЗВА» (транспорт програма сама не змінює). Більше — менше хибних підказок на '
                 'повільному зв’язку; 0 — не підказувати. Діапазон 0..120 с, 10 с (за замовчуванням). [ПРИПУЩЕННЯ]')


def redetect_seconds(text):
    """--redetect-hint-s: 0..120 s."""
    value = float(text)
    if not 0 <= value <= 120:
        raise ValueError('--redetect-hint-s: 0..120 с')
    return value
SHOW_ADDRESSES_HELP = 'показати справжні адресу й порт робота в консолі на цей запуск (журнал і запис лишаються приховані)'
SYSID_HELP = 'sysid робота, якщо відповідає кілька (0 (за замовчуванням) — перший, що відповість)'
MAPPING_DIR_HELP = 'тека налаштувань робота (тека користувача (за замовчуванням); для тестів і другої копії)'
