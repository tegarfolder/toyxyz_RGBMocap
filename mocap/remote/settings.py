"""Saved Remote/Backend choices. Nothing here is written into projects.

Remote Mode keeps a list of workers, so another worker PC is one more entry
instead of a new setup. Projects stay complete on the PC that owns them.
"""
import re
import secrets

KEY = 'remote'
DEFAULT_PORT = 47168
OFF, BACKEND, REMOTE = 'off', 'backend', 'remote'
MODES = (OFF, BACKEND, REMOTE)
MIN_KEY = 12
KEEP_DAYS = 7  # Unused project copies on the worker PC.
# Stages of an ExMR project that need AI models or the body model.
WORKER_STAGES = frozenset({'people', 'person', 'track', 'exmr_preprocess', 'exmr_features', 'exmr',
                           'exmr_batch', 'correct', 'export', 'mesh', 'rig'})
WORKER_TOOLS = frozenset({'exmr'})


def new_key():
    # 100 random bits, without characters that are easy to confuse.
    letters = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return '-'.join(''.join(secrets.choice(letters) for _ in range(4)) for _ in range(5))


def clean_key(value):
    """Spaces and letter case never matter when a key is typed by hand."""
    return re.sub(r'\s+', '', value).upper() if isinstance(value, str) else ''


def clean_address(value):
    value = value.strip() if isinstance(value, str) else ''
    if value and not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9])?', value):
        raise ValueError('Enter only the IP address or name of the worker PC, for example 192.168.1.72.')
    return value


def clean_port(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PORT
    return value if 1024 <= value <= 65535 else DEFAULT_PORT


def clean_days(value):
    return value if type(value) is int and 1 <= value <= 365 else KEEP_DAYS


def clean_worker(value):
    if not isinstance(value, dict):
        return None
    try:
        address = clean_address(value.get('address'))
    except ValueError:
        return None
    if not address:
        return None
    return dict(address=address, port=clean_port(value.get('port')), key=clean_key(value.get('key')),
                name=str(value.get('name') or '')[:64])


def normalize(value):
    value = value if isinstance(value, dict) else {}
    mode = value.get('mode')
    backend = value.get('backend') if isinstance(value.get('backend'), dict) else {}
    workers = value.get('workers') if isinstance(value.get('workers'), list) else []
    workers = [worker for worker in map(clean_worker, workers[:32]) if worker]
    selected = value.get('worker')
    if not any(worker['address'] == selected for worker in workers):
        selected = workers[0]['address'] if workers else ''
    from ..team_runtime import is_team
    if is_team():
        mode = REMOTE  # A team PC has no AI packages to process or share.
    return dict(mode=mode if mode in MODES else OFF, worker=selected, workers=workers,
                backend=dict(port=clean_port(backend.get('port')), key=clean_key(backend.get('key')),
                             keep_days=clean_days(backend.get('keep_days')),
                             # Start at login: None until the user has chosen.
                             autostart=backend.get('autostart') if type(backend.get('autostart')) is bool else None))


def load():
    from ..local_choices import saved
    return normalize(saved(KEY))


def save(value):
    from ..resource_safety import update
    value = normalize(value)
    update({KEY: value})
    return value


def remember_worker(value, address, port, key, name=''):
    """Select a worker, updating its entry or adding it in front."""
    address = clean_address(address)
    old = next((w for w in value['workers'] if w['address'].lower() == address.lower()), None)
    entry = dict(address=address, port=clean_port(port), key=clean_key(key), name=name or (old or {}).get('name', ''))
    value['workers'] = [entry, *[w for w in value['workers'] if w is not old]]
    value['worker'] = address
    return value


def current_worker(value=None):
    value = value if value is not None else load()
    return next((w for w in value['workers'] if w['address'] == value['worker']), None)


def uses_worker(tool, stage, value=None):
    """True when Remote Mode sends this stage to the worker PC."""
    value = value if value is not None else load()
    return value['mode'] == REMOTE and tool in WORKER_TOOLS and stage in WORKER_STAGES
