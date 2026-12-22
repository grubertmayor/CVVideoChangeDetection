"""S10 U3 review: a camera URL with a password (or an SRT passphrase) never goes on a child process command line,
where any program of this user can read it (Task Manager, wmic). The parent puts it in the child's environment and
passes `env:NAME` instead; the tool reads it back with from_env().

    arg, env = by_env(url, 'FRAMEGUARD_CAMERA_URL')     # ('env:FRAMEGUARD_CAMERA_URL', {...: url})
    url = from_env(args.url)                              # the tool: 'env:NAME' -> os.environ[NAME], else as given
"""
import os

ENV_PREFIX = 'env:'


def from_env(value):
    """'env:NAME' -> the variable's value (ValueError, Ukrainian, when it is missing); anything else as given."""
    if not isinstance(value, str) or not value.startswith(ENV_PREFIX):
        return value
    name = value[len(ENV_PREFIX):]
    try:
        return os.environ[name]
    except KeyError:
        raise ValueError('змінну оточення {} не задано (адресу передають через неї, не в командному рядку)'
                         .format(name)) from None


def by_env(value, name):
    """(the argument to pass, the variables to add to the child's environment)."""
    return ENV_PREFIX + name, {name: value}
