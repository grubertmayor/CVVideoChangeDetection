"""Compare two pixi.lock files: which already-locked conda packages a solve would change.

Used by tools/setup_gstreamer.ps1 so that adding GStreamer never silently
changes OpenCV, numpy, Python or the libraries they link against.

    python -m tools.gst_lock_diff OLD_LOCK NEW_LOCK [--platform win-64]

Prints one line per changed or removed package and a `pins:` line with
`name==version` specs that keep the old versions; exit code 1 if anything
already locked would change, 0 otherwise.
"""

import argparse
import re
import sys

ALL_PLATFORMS = ('win-64', 'linux-64', 'linux-aarch64', 'osx-64', 'osx-arm64')


def _split_filename(filename):
    """'glib-2.90.1-hac814ba_4.conda' -> ('glib', '2.90.1', 'hac814ba_4')."""
    stem = re.sub(r'\.(conda|tar\.bz2)$', '', filename)
    name, version, build = stem.rsplit('-', 2)
    return name, version, build


def locked_packages(text, platform):
    """{name: (version, build)} of the default environment's conda packages on ``platform``."""
    environment = text.split('environments:', 1)[1].split('\npackages:', 1)[0]
    match = re.search(r'\n      ' + re.escape(platform) + r':\n(.*?)(?=\n      [a-z0-9-]+:\n|\Z)',
                      environment, re.S)
    if match is None:
        return {}
    packages = {}
    for url in re.findall(r'- conda: (\S+)', match.group(1)):
        name, version, build = _split_filename(url.rsplit('/', 1)[1])
        packages[name] = (version, build)
    return packages


def changed_packages(old_text, new_text, platforms=ALL_PLATFORMS):
    """[(platform, name, old (version, build), new (version, build) or None)] for packages that change."""
    changes = []
    for platform in platforms:
        old = locked_packages(old_text, platform)
        new = locked_packages(new_text, platform)
        for name, before in sorted(old.items()):
            after = new.get(name)
            if after != before:
                changes.append((platform, name, before, after))
    return changes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('old_lock')
    parser.add_argument('new_lock')
    parser.add_argument('--platform', action='append', help='default: all platforms')
    args = parser.parse_args(argv)
    with open(args.old_lock, encoding='utf-8') as handle:
        old_text = handle.read()
    with open(args.new_lock, encoding='utf-8') as handle:
        new_text = handle.read()
    changes = changed_packages(old_text, new_text, tuple(args.platform or ALL_PLATFORMS))
    pins = []
    for platform, name, before, after in changes:
        print('{:<14} {:<24} {} -> {}'.format(
            platform, name, '-'.join(before), '-'.join(after) if after else 'REMOVED'))
        pin = '{}=={}'.format(name, before[0])
        if pin not in pins:
            pins.append(pin)
    print('pins: ' + ' '.join(pins))
    return 1 if changes else 0


if __name__ == '__main__':
    sys.exit(main())
