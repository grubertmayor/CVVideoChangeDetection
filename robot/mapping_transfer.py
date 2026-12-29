"""Copy a robot's RC mapping to another robot (S6.10.4): find the source, mark the copy unverified, compare robots.

The source is a robot profile name, a connection ("tcp_client HOST PORT", "tcp:HOST:PORT") or a mapping file
(written by robot_setup --export, S6.10.5). A profile or connection is looked up WITHOUT connecting: the robot keys
known for its address (the identity memory, S6.9.1, else the address key) and their stored mapping. The copy is
saved for the target robot as source 'copied' (unverified): teleop drives it at once with
warnings (S8.0); robot_setup --check marks it verified.
The joystick mapping (robot.control_input) is never touched.
"""
import dataclasses
import json
import math
import os

from robot import vehicle_config as vc
from robot.rc_override import RcMapping, RcMappingStore
from robot.robot_profiles import ProfileStore, resolve

FILE_FORMAT = 'frameguard-rc-mapping'
FILE_VERSION = 1
COPIED = 'copied'


@dataclasses.dataclass(frozen=True)
class Source:
    mapping: RcMapping
    label: str                     # «robot1», a masked connection or the file name: shown and stored
    params: dict = None            # the source robot's SERVOn_FUNCTION... (cache / file), for compare(); None unknown
    keys: tuple = ()               # every key known for the source connection (a profile / connection); () for a file
    uids: tuple = ()               # the board uids among them (identity memory): --with-identity exports only these
    key: str = None                # the key whose mapping was chosen


def known_keys(settings, directory=None):
    """Robot keys known for this connection: sysidN-uid from the identity memory (S6.9.1), then sysidN-address
    (a robot whose board uid was never read keeps its mapping under that key). No target_sysid and no expected_sysid = any sysid."""
    address, sysid = settings.address, settings.target_sysid or settings.expected_sysid
    keys = []
    for slot, entry in sorted(vc.IdentityStore(directory)._read().items()):
        sysid_part, _, slot_address = slot.partition('@')
        uid = entry.get('uid') if isinstance(entry, dict) else None
        if slot_address == address and isinstance(uid, str) and uid and (not sysid or sysid_part == 'sysid{}'.format(sysid)):
            keys.append('{}-{}'.format(sysid_part, uid))
    keys += [k for k in sorted(RcMappingStore(directory)._all())
             if k.endswith('-' + address) and (not sysid or k == 'sysid{}-{}'.format(sysid, address))]
    return keys


def read_file(path):
    """(RcMapping, notes, params, identity) from a mapping file; ValueError in Ukrainian for anything else."""
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except OSError as exc:
        raise ValueError('файл {} не прочитано: {}'.format(os.path.basename(path), exc.strerror or exc)) from None
    except ValueError as exc:
        raise ValueError('файл {} — не JSON: {}'.format(os.path.basename(path), exc)) from None
    if not isinstance(data, dict) or data.get('format') != FILE_FORMAT:
        raise ValueError('файл {} — не мапінг робота (немає "format": "{}")'.format(os.path.basename(path),
                                                                                   FILE_FORMAT))
    version = data.get('version')
    if version != FILE_VERSION:
        raise ValueError('файл {}: версія формату {!r}, ця програма читає лише {} — оновіть програму або експортуйте '
                         'ще раз'.format(os.path.basename(path), version, FILE_VERSION))
    try:
        mapping = RcMapping.from_json(data['mapping'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('файл {}: мапінг пошкоджений: {}'.format(os.path.basename(path), exc)) from None
    params = data.get('params') if isinstance(data.get('params'), dict) else None
    if params is not None:              # numbers only: a hand-edited file never breaks the comparison
        params = {str(k): v for k, v in params.items()
                  if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)} or None
    identity = data.get('identity') if isinstance(data.get('identity'), dict) else None
    return mapping, str(data.get('notes') or ''), params, identity


def export_data(source, notes='', with_identity=False):
    """The mapping file (S6.10.5): format, version, mapping, notes, the source's SERVOn_FUNCTION (for the
    comparison on import). Never an address or a port; the board uids only with_identity (address keys never)."""
    params = None                       # unknown (never connected): null, so the import says it was not compared
    if source.params:
        params = {k: v for k, v in source.params.items() if k in vc.FUNCTION_PARAMS} or None
    data = {'format': FILE_FORMAT, 'version': FILE_VERSION, 'robot': source.label, 'notes': notes,
            'mapping': source.mapping.to_json(), 'params': params}
    if with_identity:                   # the chosen robot's uid only, never an address key
        chosen = source.key if source.key and source.key.split('-', 1)[-1] in source.uids else None
        data['identity'] = {'keys': [chosen] if chosen else []}
    return data


def write_file(path, data):
    """Write atomically (a .tmp next to it, then replace)."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:                            # never leave a half-written copy (it may hold addresses) behind
            os.remove(tmp)
        except OSError:
            pass
        raise


def looks_like_file(text):
    """A path (a folder separator or .json), never a bare word: a file named «robot1» in the current folder does
    not hide the profile robot1."""
    return text.lower().endswith('.json') or '/' in text or '\\' in text


def find_source(text, directory=None, target_sysid=0):
    """Source for --copy-from TEXT: an existing file, else a profile name or a connection (no connecting)."""
    text = text.strip()
    if looks_like_file(text):
        mapping, _notes, params, _identity = read_file(text)
        return Source(mapping, os.path.basename(text), params)
    resolved = resolve(text.split(), ProfileStore(directory), target_sysid=target_sysid)
    label = resolved.name or 'робот {}'.format(resolved.settings.transport)
    store, cache = RcMappingStore(directory), vc.ConfigCache(directory)
    keys = known_keys(resolved.settings, directory)
    uids = tuple(entry.get('uid') for entry in vc.IdentityStore(directory)._read().values()
                 if isinstance(entry, dict) and isinstance(entry.get('uid'), str))
    found = {}
    for key in keys:
        mapping = store.load(key)
        if mapping is not None:
            found.setdefault(key, mapping)
    if not found:
        raise ValueError('для {} збереженого мапінгу RC немає: спершу pixi run robot_setup {} (перевірка на '
                         'підставці) або --manual'.format(label, text))
    # the wiring only: the same robot saved under its address key (before its uid was read) and its uid key is one
    distinct = {json.dumps(_wiring(m), sort_keys=True) for m in found.values()}
    if len(distinct) > 1:
        raise ValueError('для {} збережено кілька різних мапінгів ({}): вкажіть sysid (профіль з --sysid) або '
                         'файл (--export)'.format(label, ', '.join(sorted(found))))
    key = sorted(found, key=lambda k: (not found[k].verified, keys.index(k)))[0]      # verified, uid key first
    entry = cache.load(key)
    return Source(found[key], label, entry['params'] if entry else None, tuple(keys), uids, key)


def _wiring(mapping):
    data = mapping.to_json()
    return {'mixing': data['mixing'], 'channels': data['channels']}


def copied(mapping, label):
    """The copy to save for the target robot: never verified, its origin kept."""
    return dataclasses.replace(mapping, verified=False, source=COPIED, copied_from=label)


def compare(mapping, label, source_params, target, target_name='цей робот'):
    """Warnings (never blocking) about copying `mapping` from `label` onto the robot with Outputs `target`."""
    warnings = []
    source = vc.classify(source_params) if source_params else None
    if source is not None and source.method != target.method:
        warnings.append('спосіб керування різний: {} — {}, {} — {}'.format(
            label, vc.METHOD_TEXT[source.method], target_name, vc.METHOD_TEXT[target.method]))
    if target.method == vc.MANUAL_CONTROL:
        warnings.append('{} керується функціями ровера (MANUAL_CONTROL): мапінг RC override teleop для нього не '
                        'використає'.format(target_name))
    elif target.method == vc.RC_OVERRIDE:
        have = set(target.rc_channels)
        need = [c.rc for c in mapping.channels]
        missing = [rc for rc in need if rc not in have]
        if len(have) < len(need):
            warnings.append('у {} менше прохідних каналів ({}: {}), ніж у мапінгу {} ({})'.format(
                target_name, len(have), ', '.join('RC{}'.format(r) for r in sorted(have)) or 'немає', label,
                len(need)))
        if missing:
            warnings.append('канали {} мапінгу не призначено жодному виходу {} (SERVOn_FUNCTION): ці мотори не '
                            'поїдуть'.format(', '.join('RC{}'.format(r) for r in missing), target_name))
        if source is not None and source.method == vc.RC_OVERRIDE:
            kind = {p.rc: p.scaled for p in source.passthrough}
            differ = [p.rc for p in target.passthrough if p.rc in kind and kind[p.rc] != p.scaled]
            if differ:
                warnings.append('канали {}: в одного робота «сирі» (RCINn), в іншого масштабовані (RCINnScaled): '
                                'швидкість і мертва зона можуть відрізнятися'.format(
                                    ', '.join('RC{}'.format(r) for r in sorted(set(differ)))))
    elif target.method == vc.UNKNOWN:
        warnings.append('{}: жоден вихід не призначено мотору чи каналу RC — перевірте SERVOn_FUNCTION'.format(
            target_name))
    return warnings
