"""Parameter presets: one key per parameter plus a "meta" block.

  python -m tools.presets --commit <sha> --out presets/pre_optimization.json [--compare <ref>]

spec_defaults(commit) reads params.PARAM_SPECS of a commit through
``git show`` (no checkout): the source runs in its own module namespace.
literal_defaults() reads older trees without params.py (DEFAULT_*SETTINGS
dict literals in app.py / frame_processor.py).
"""

import mkl_compat  # noqa: F401  (must precede numpy import)

import argparse
import ast
import json
import logging
import subprocess
import types
from pathlib import Path

LOG = logging.getLogger('presets')
ROOT = Path(__file__).resolve().parents[1]


def git_show(ref, path, root=ROOT):
    return subprocess.run(['git', 'show', '{}:{}'.format(ref, path)], cwd=root, capture_output=True,
                          text=True, encoding='utf-8', check=True).stdout


def commit_info(ref, root=ROOT):
    out = subprocess.run(['git', 'log', '-1', '--format=%H%n%cI%n%s', ref], cwd=root, capture_output=True,
                         text=True, encoding='utf-8', check=True).stdout.splitlines()
    return {'commit': out[0], 'date': out[1], 'subject': out[2]}


def spec_defaults(ref, root=ROOT):
    """{key: default} of PARAM_SPECS in params.py at ``ref``."""
    module = types.ModuleType('params_at_{}'.format(ref.replace('/', '_')))
    module.__file__ = str(Path(root) / 'params.py')
    exec(compile(git_show(ref, 'params.py', root), 'params.py@{}'.format(ref), 'exec'), module.__dict__)
    return {key: spec.default for key, spec in module.PARAM_SPECS.items()}


def literal_defaults(sources):
    """Merged DEFAULT_*SETTINGS dict literals (constants resolved) of the given sources."""
    constants, dicts = {}, {}
    for source in sources:
        for node in ast.parse(source).body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                continue
            name = node.targets[0].id
            if isinstance(node.value, ast.Constant):
                constants[name] = node.value.value
            elif isinstance(node.value, ast.Dict) and name.startswith('DEFAULT') and name.endswith('SETTINGS'):
                values = {}
                for key, value in zip(node.value.keys, node.value.values):
                    if isinstance(value, ast.Name):
                        values[ast.literal_eval(key)] = constants[value.id]
                    else:
                        values[ast.literal_eval(key)] = ast.literal_eval(value)
                dicts[name] = values
    merged = {}
    for name in sorted(dicts, key=lambda n: (n != 'DEFAULT_SETTINGS', n)):
        merged.update(dicts[name])
    return merged


def write_preset(path, values, meta):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict({'meta': meta}, **values), indent=1, ensure_ascii=False) + '\n', encoding='utf-8')


def read_preset(path):
    """(values, meta)."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    meta = data.pop('meta', {})
    return data, meta


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--compare', help='an older ref without params.py (DEFAULT_*SETTINGS literals)')
    parser.add_argument('--note', default='')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    values = spec_defaults(args.commit)
    meta = dict(commit_info(args.commit), note=args.note, source='params.py PARAM_SPECS defaults')
    if args.compare:
        old = literal_defaults([git_show(args.compare, 'app.py'), git_show(args.compare, 'frame_processor.py')])
        meta['compare'] = dict(commit_info(args.compare),
                               differing={k: {'compare': old[k], 'preset': values[k]}
                                          for k in sorted(old) if k in values and old[k] != values[k]},
                               only_in_compare={k: old[k] for k in sorted(old) if k not in values},
                               keys_new_since_compare=len([k for k in values if k not in old]))
    write_preset(args.out, values, meta)
    LOG.info('%s: %d parameters from %s', args.out, len(values), meta['commit'][:7])


if __name__ == '__main__':
    main()
