"""One worker PC's address, port and key in a file for the team.

The file is not encrypted: whoever has it can use the worker PC.
"""
import json
from pathlib import Path

from . import settings

FORMAT = 'RGB MoCap worker'
VERSION = 2  # Version 1 was encrypted with a password.
SUFFIX = '.rgbremote'
FILTER = f'RGB MoCap worker (*{SUFFIX})'
LIMIT = 16 * 1024


def save(path, worker):
    path = Path(path)
    if path.suffix.lower() != SUFFIX:
        path = path.with_name(path.name + SUFFIX)
    value = dict(format=FORMAT, version=VERSION, **{name: worker[name] for name in ('address', 'port', 'key', 'name')})
    path.write_text(json.dumps(value, indent=2), encoding='utf-8')
    return path


def read(path):
    with open(path, 'rb') as stream:
        content = stream.read(LIMIT + 1)
    try:
        value = json.loads(content) if len(content) <= LIMIT else None
    except (ValueError, RecursionError):
        value = None
    if isinstance(value, dict) and value.get('format') == FORMAT:
        if value.get('version') == 1:
            raise ValueError('This older file needs a password, which RGB MoCap no longer uses. '
                             'Export a new file on the worker PC.')
        if value.get('version') != VERSION:
            raise ValueError('A newer RGB MoCap made this file. Update RGB MoCap on this PC first.')
        worker = settings.clean_worker(value)
        if worker and worker['key']:
            return worker
    raise ValueError('This is not an RGB MoCap worker file.')
