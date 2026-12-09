"""Temporary project copies on the worker PC, and when they are removed.

Team PCs own their projects. A removed copy is sent again when it is needed.
"""
import os
import re
import shutil
import stat
import time

from . import identity

PROJECT = re.compile(r'[0-9a-f]{16}')
DAY = 24 * 3600
RECENT = 10 * 60             # A team PC may be sending or receiving right now.
ROOM = 10 * 1024 ** 3        # Remove the oldest copies when less space than this is free.


def is_link(path):
    return bool(getattr(os.lstat(path), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) or os.path.islink(path)


def touch(root):
    """Remember when a copy was last used. Its own files keep the owner's times."""
    root.with_suffix('.used').touch()


def last_used(root):
    times = []
    for path in (root, root.with_suffix('.used'), root.with_suffix('.json')):
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            pass
    return max(times, default=0.)


def folders():
    """Copies, least recently used first."""
    try:
        found = [path for path in identity.storage().iterdir()
                 if PROJECT.fullmatch(path.name) and not is_link(path) and path.is_dir()]
    except OSError:
        return []
    return sorted(found, key=last_used)


def remove(root):
    # First the file that marks a complete copy: a team PC never mistakes the
    # rest for a project whose files were deleted on purpose.
    try:
        for path in (root / 'project.json', root.with_suffix('.json')):
            path.unlink(missing_ok=True)
    except OSError:
        return False  # In use. Tried again later.
    target = str(root.resolve())
    shutil.rmtree('\\\\?\\' + target if os.name == 'nt' else target, ignore_errors=True)
    if not root.exists():
        root.with_suffix('.used').unlink(missing_ok=True)
        return True
    return False


def usage():
    """Number of copies and their real size; linked videos count once."""
    total, seen, count = 0, set(), 0

    def visit(folder):
        nonlocal total
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    visit(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    value = os.stat(entry.path)
                    if (value.st_dev, value.st_ino) not in seen:
                        seen.add((value.st_dev, value.st_ino))
                        total += value.st_size
    for root in folders():
        count += 1
        try:
            visit(root)
        except OSError:
            pass  # Files change while a job runs.
    return dict(projects=count, size=total)


def free():
    path = identity.storage()
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free


def clean(remove_copy, days=None):
    """Remove old copies, or all but recent ones when days is 0.

    remove_copy(root) refuses a copy that a job still needs. When the drive is
    nearly full, the least recently used copies go first whatever their age.
    """
    removed, now = 0, time.time()
    for root in folders():
        age = now - last_used(root)
        if age < RECENT:
            break
        if days is not None and age >= days * DAY or free() < ROOM:
            removed += bool(remove_copy(root))
    return removed
