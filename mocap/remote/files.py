"""Which project files travel, and how two PCs agree that a file is unchanged.

RGB MoCap trusts a saved result while the exact size and modified time of its
inputs match. Both PCs therefore keep identical sizes and times. Receipts also
record the app's own code and model files, whose times differ per PC. Those
pairs are exchanged on the way in and out (Stamps), never recomputed.
"""
import json
import os
import re
import uuid
from pathlib import Path, PurePosixPath

# Frames are extracted again on the worker; preview caches belong to one PC.
SKIP_FOLDERS = {'exmr_frames', '.preview_cache', '__pycache__'}
MAX_FILES = 50000
MAX_NAME = 400
MAX_RECEIPT = 64 * 1024 ** 2
ASSET = re.compile(r'\.mesh-lbs-v1-\d{1,12}-\d{1,20}\.npz')
RESERVED = re.compile(r'(?i)(con|prn|aux|nul|com\d|lpt\d)(\.|$)')


def allowed(name, tool='exmr'):
    """Root JSON plus the model's own folder; nothing else in a workspace."""
    if not isinstance(name, str) or not 0 < len(name) <= MAX_NAME or '\\' in name or ':' in name or '\0' in name:
        return False
    parts = name.split('/')
    if any(part in ('', '.', '..') or part != part.rstrip(' .') or RESERVED.match(part)
           or any(c in '<>"|?*' or ord(c) < 32 for c in part) for part in parts):
        return False
    if any(part in SKIP_FOLDERS for part in parts[:-1]) or name.endswith('.tmp') or '.partial' in parts[-1]:
        return False
    return parts[0] == tool if len(parts) > 1 else name.endswith('.json')


def inside(root, name, tool='exmr'):
    """Resolve a name sent by the other PC without ever leaving root."""
    if not allowed(name, tool):
        raise ValueError('Unsupported project file name: ' + repr(name)[:120])
    root = Path(root).resolve()
    path = root.joinpath(*PurePosixPath(name).parts)
    if not path.parent.resolve().is_relative_to(root):
        raise ValueError('Project file is outside its folder.')
    return path


def scan(root, tool='exmr'):
    root = Path(root)
    found = {}

    def visit(folder, prefix):
        with os.scandir(folder) as entries:
            for entry in entries:
                name = prefix + entry.name
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIP_FOLDERS and (prefix or entry.name == tool):
                        visit(entry.path, name + '/')
                elif entry.is_file(follow_symlinks=False) and allowed(name, tool):
                    # scandir caches times for hard links; os.stat reads the file.
                    stat = os.stat(entry.path)
                    found[name] = [stat.st_size, stat.st_mtime_ns]
                    if len(found) > MAX_FILES:
                        raise ValueError('The project has too many files to send.')
    if root.is_dir():
        visit(root, '')
    return found


def publish(temporary, path, stamp):
    """Replace path in one step, with the modified time of the other PC."""
    import time
    os.utime(temporary, ns=(stamp[1], stamp[1]))
    for attempt in range(8):
        try:
            os.replace(temporary, path)
            break
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(.01 * 2 ** attempt)
    stat = os.stat(path)
    if [stat.st_size, stat.st_mtime_ns] != list(stamp):
        raise OSError('This drive cannot keep exact file times, which saved results need: ' + str(path))


def temporary_for(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.parent / (uuid.uuid4().hex[:12] + '.tmp')


def duplicate(source, path, stamp):
    """People takes share one video. Link it instead of sending it again."""
    temporary = temporary_for(path)
    try:
        try:
            os.link(source, temporary)
        except OSError:
            import shutil
            shutil.copyfile(source, temporary)
        publish(temporary, path, stamp)
    finally:
        temporary.unlink(missing_ok=True)


class Stamps:
    """Exchange [size, modified time] of identical app files between two PCs.

    Only pairs whose SHA-256 matched are exchanged. Both times have the same
    number of digits, so a receipt keeps its own size and stays valid.
    """
    # [size, time] in a list, or "x_size": size, "x_mtime_ns": time.
    PAIR = re.compile(rb'(?<![\w.])(\d{1,15})(\s*,\s*(?:"\w*mtime_ns"\s*:\s*)?)(\d{16,20})(?![\w.])')

    def __init__(self, pairs, earlier=()):
        self.out, self.back = {}, {}
        # Earlier times of a file that has since been installed on this PC.
        for local, old in earlier:
            if self.comparable(local, old):
                self.back[tuple(old)] = tuple(local)
        for local, remote in pairs:
            if self.comparable(local, remote):
                self.out[tuple(local)], self.back[tuple(remote)] = tuple(remote), tuple(local)

    @staticmethod
    def comparable(a, b):
        return a[0] == b[0] and len(str(a[1])) == len(str(b[1]))

    def _apply(self, data, table):
        def change(match):
            value = table.get((int(match[1]), int(match[3])))
            return match[0] if value is None else match[1] + match[2] + str(value[1]).encode()
        return self.PAIR.sub(change, data)

    def name(self):
        """Changes when a file that receipts mention gets another time on the worker."""
        import hashlib
        return hashlib.sha256(repr(sorted(self.out.items())).encode()).hexdigest()

    def to_worker(self, data):
        return self._apply(data, self.out)

    def to_local(self, data):
        return self._apply(data, self.back)


def is_receipt(name, size):
    return name.endswith('.json') and size <= MAX_RECEIPT


def merge_json(base, mine, theirs):
    """Both sides changed a manifest: keep mine, plus the fields they changed."""
    base, mine, theirs = (json.loads(value.decode('utf-8')) for value in (base, mine, theirs))
    if not all(isinstance(value, dict) for value in (base, mine, theirs)):
        raise ValueError('Unexpected project metadata.')
    for key in {*base, *theirs}:
        if base.get(key) != theirs.get(key) or (key in base) != (key in theirs):
            if key in theirs:
                mine[key] = theirs[key]
            else:
                mine.pop(key, None)
    return mine
