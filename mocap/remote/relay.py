"""Remote Mode: stands in for one local worker process.

The window starts this instead of the processing worker. It sends the changed
project files, runs the same stage on the worker PC, repeats its messages here
and brings the results back. Exit codes and events match a local worker, so
progress, Cancel and error messages work the same way.
"""
import hashlib
import io
import json
import os
import socket
import sys
import time
from pathlib import Path

from ..paths import HOME
from . import identity, settings
from .files import (ASSET, allowed, duplicate, inside, is_receipt, merge_json, publish, scan, Stamps, temporary_for)
from .protocol import CHUNK, Client, Disconnected, RemoteError, file_digest
from .server import ENVIRONMENT, FLAGS

PREFIX = '@@MOCAP@@'
# The window reads project files for these, so the files must arrive first.
AFTER_FILES = {'complete', 'people_found', 'person_prepared', 'failed', 'blocked'}
BIG = 256 * 1024


def emit(kind, **value):
    print(PREFIX + json.dumps(dict(type=kind, **value), ensure_ascii=False), flush=True)


def size_text(value):
    return f'{value / 1024 ** 2:.1f} MB'


def check_versions(info):
    """Refuse a job when the two PCs would not agree on its result."""
    different = identity.compare(identity.code(), info['code'])
    if different:
        shown = ', '.join(Path(name).name for name in different[:4]) + (' ...' if len(different) > 4 else '')
        raise RemoteError(f"This PC and the worker PC have different RGB MoCap versions ({len(different)} files differ: {shown}). "
                          'Update both PCs to the same version, then restart RGB MoCap on both.')


def connect(worker=None, timeout=None, report=None):
    worker = worker or settings.current_worker()
    if worker is None:
        raise RemoteError('Enter the worker PC address in File > Remote and Backend Mode.')
    if not worker['key']:
        raise RemoteError('Enter the key shown in Backend Mode on the worker PC.')
    client = Client(worker['address'], worker['port'], worker['key'], report=report,
                    **({} if timeout is None else dict(timeout=timeout)))
    return client.open(socket.gethostname())


def report_connection(message):
    if not message:
        message = 'Connected to the worker PC again.'
        emit('info', message=message)
    emit('progress', current=0, total=0, phase='reconnect', message=message)


def cancel(worker, job):
    """Stop a job whose relay was ended here. Without this it would go on for a while."""
    client = connect(worker, timeout=20)
    try:
        client.call('/cancel', dict(job=job))
    finally:
        client.close()


def test(worker):
    """Short description for Test Connection; raises RemoteError with advice."""
    client = connect(worker, timeout=30)
    try:
        info = client.call('/info', {})
        check_versions(info)
        return dict(name=info['name'], gpu=info['gpu'], missing=info['missing'], jobs=info['jobs'])
    finally:
        client.close()


class Progress:
    def __init__(self, message, total):
        self.message, self.total, self.done, self.last = message, total, 0, 0.

    def add(self, size):
        self.done += size
        now = time.monotonic()
        if self.total >= BIG and (now - self.last > .25 or self.done >= self.total):
            self.last = now
            emit('progress', current=min(self.done, self.total), total=self.total, phase=self.message,
                 message=f'{self.message}: {size_text(self.done)} of {size_text(self.total)}')


class Meter(io.RawIOBase):
    """A file body that reports how much was sent."""

    def __init__(self, stream, progress):
        self.stream, self.progress = stream, progress

    def readable(self):
        return True

    def fileno(self):
        return self.stream.fileno()

    def read(self, size=-1):
        data = self.stream.read(CHUNK if size is None or size < 0 else max(size, 64 * 1024))
        self.progress.add(len(data))
        return data


def floor_signatures(data, other):
    """(recorded, here, other PC) signature of a shared scene floor.

    This signature is a hash that includes the body model's file time, so it
    differs between PCs although the floor itself is the same.
    """
    from ..scene_floor import signature
    values = []
    for content in (data, other):
        record = json.loads(content.decode('utf-8'))
        values.append(signature(record['options'], record['inputs'], record['floor']))
    return record['signature'], *values


def replace_signatures(data, table):
    for old, new in table.items():
        data = data.replace(old.encode(), new.encode())
    return data


class Project:
    """One workspace here and its temporary copy on the worker."""

    def __init__(self, client, root, stamps):
        self.client, self.root, self.stamps = client, Path(root).resolve(), stamps
        # The folder name on the worker depends on this PC and project only.
        self.id = hashlib.sha256(f'{socket.gethostname()}|{str(self.root).lower()}'.encode('utf-8')).hexdigest()[:16]
        self.remote_root = None
        self.sent = {}       # Local files as they were sent.
        self.manifest = b''  # Root project.json as it was sent, for merging.

    def call(self, path, **value):
        return self.client.call(path, dict(project=self.id, **value))

    def add_origins(self):
        """Let the app's own relocation rule find paths recorded on either PC."""
        from ..storage import atomic_json
        path = self.root / 'project.json'
        state = json.loads(path.read_text(encoding='utf-8'))
        origins = state.setdefault('origins', [])
        changed = False
        for place in (str(self.root), self.remote_root):
            if not any(o.get('path') == place and o.get('relative', '.') == '.' for o in origins):
                origins.append(dict(path=place, relative='.'))
                changed = True
        if changed:
            atomic_json(path, state)

    def send(self):
        # An earlier run of this project can still be active after a crash here.
        self.call('/cancel')
        opened = self.call('/open')
        self.remote_root = opened['root']
        self.add_origins()
        self.manifest = (self.root / 'project.json').read_bytes()
        local, remote = scan(self.root), opened['files']
        self.floors = self.floor_table(local, to_worker=True)
        # Receipts sent for other file times look unchanged but are outdated there,
        # for example after a model was installed again on the worker.
        outdated = opened['times'] != self.stamps.name()
        changed = [name for name, stamp in local.items()
                   if remote.get(name) != stamp or outdated and is_receipt(name, stamp[0])]
        # People takes link one video. Send it once and link it on the worker.
        available = {(Path(name).name, *stamp): name for name, stamp in local.items()
                     if stamp[0] >= BIG and remote.get(name) == stamp}
        uploads, copies = [], []
        for name in changed:
            stamp = local[name]
            key = (Path(name).name, *stamp)
            if stamp[0] >= BIG and key in available:
                copies.append([name, available[key], stamp])
            else:
                uploads.append(name)
                available.setdefault(key, name)
        total = sum(local[name][0] for name in uploads)
        progress = Progress('Sending to the worker PC', total)
        for name in uploads:
            self.upload(name, local[name], progress)
        # A cancelled job leaves 'unfinished' marks on the worker. Results here are intact.
        deleted = [name for name in remote if name not in local
                   and (name in opened['known'] or name.endswith('_pending.json'))]
        if copies or deleted:
            self.call('/changes', copy=copies, delete=deleted)
        self.call('/commit', files=list(local), times=self.stamps.name())
        self.sent = local
        self.before = self.call('/open')['files']
        wrong = [name for name, stamp in local.items() if self.before.get(name) != stamp]
        if wrong:
            raise RemoteError('The project changed while it was sent. Try again. ' + wrong[0])
        if total >= BIG:
            emit('info', message=f'Sent {size_text(total)} to the worker PC.')

    def upload(self, name, stamp, progress):
        path, before = inside(self.root, name), progress.done
        meta = dict(project=self.id, name=name, stamp=stamp)
        receipt = is_receipt(name, stamp[0])
        if receipt:
            data = replace_signatures(self.stamps.to_worker(path.read_bytes()), self.floors)
        digest = hashlib.sha256(data).hexdigest() if receipt else file_digest(path)

        def work():
            progress.done = before
            if receipt:
                with self.client.network():
                    self.client.request('/put', meta, data, digest).read()
                progress.add(len(data))
                return
            with path.open('rb') as stream, self.client.network():
                self.client.request('/put', meta, Meter(stream, progress), digest).read()
        self.client.attempt(work)

    def fetch(self):
        """Bring back what the worker changed, without touching newer local edits."""
        remote, local = self.call('/open')['files'], scan(self.root)
        if 'project.json' not in remote:
            # Never read a removed copy as "these files were deleted on purpose".
            raise RemoteError('The worker PC no longer has its copy of this project. Run the step again.')
        changed = []
        for name, stamp in remote.items():
            if not allowed(name):
                raise RemoteError('The worker sent an unsupported file name.')
            if local.get(name) == stamp:
                continue
            edited = local.get(name) != self.sent.get(name)
            if edited and self.before.get(name) == stamp:
                continue  # Only this PC changed it.
            changed.append((name, stamp, edited))
        available = {(Path(name).name, *stamp): name for name, stamp in local.items() if stamp[0] >= BIG}
        total = sum(stamp[0] for name, stamp, _ in changed if (Path(name).name, *stamp) not in available)
        progress = Progress('Receiving results', total)
        # Receipts last: an interrupted download then never looks complete.
        for name, stamp, edited in sorted(changed, key=lambda item: (item[0].endswith('.json'), item[0].count('/') == 0, item[0])):
            key = (Path(name).name, *stamp)
            if key in available:
                duplicate(inside(self.root, available[key]), inside(self.root, name), stamp)
                continue
            self.download(name, stamp, progress, merge=edited and name == 'project.json')
            if stamp[0] >= BIG:
                available[key] = name
        for name, stamp in self.sent.items():
            if name in self.before and name not in remote and local.get(name) == stamp:
                inside(self.root, name).unlink(missing_ok=True)
        local = scan(self.root)
        self.refresh(local)
        self.call('/commit', files=list(local), times=self.stamps.name())
        for name in sorted({asset for name in remote if name.endswith('_mesh.json')
                            for asset in self.mesh_asset(name)}):
            self.body_asset(name)
        if total >= BIG:
            emit('info', message=f'Received {size_text(total)} from the worker PC.')

    def floor_table(self, local, to_worker):
        """Signatures to replace in this project's receipts, old -> new."""
        table = {}
        for name in local:
            if name.rsplit('/', 1)[-1] != 'scene_floor_resolved.json':
                continue
            try:
                data = self.stamps.to_local(inside(self.root, name).read_bytes())
                recorded, here, worker = floor_signatures(data, self.stamps.to_worker(data))
            except (ValueError, KeyError, TypeError):
                continue  # Not a finished floor; the app resolves it again.
            # An unknown signature belongs to changed settings and stays outdated.
            if here == worker or recorded not in (here, worker):
                continue
            # Corrections can arrive while the floor file itself stayed the same.
            table.update({here: worker} if to_worker else {worker: here})
        return table

    def refresh(self, local):
        """Receipts kept from an earlier job may name another PC's file times.

        This happens after this PC installs a model it did not have before, or
        when the worker had nothing to recompute. Size and time stay the same.
        """
        floors = self.floor_table(local, to_worker=False)
        for name, stamp in local.items():
            if not is_receipt(name, stamp[0]):
                continue
            path = inside(self.root, name)
            data = path.read_bytes()
            current = replace_signatures(self.stamps.to_local(data), floors)
            if current == data:
                continue
            temporary = temporary_for(path)
            try:
                temporary.write_bytes(current)
                publish(temporary, path, stamp)
            finally:
                temporary.unlink(missing_ok=True)

    def read(self, path, value, progress, opened=None):
        """Yield the content of one file; a cut-off answer counts as a lost connection."""
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        with self.client.network():
            response = self.client.request(path, {}, body, hashlib.sha256(body).hexdigest())
        left = int(response.headers['Content-Length'])
        if opened is not None:
            opened(response)
        while left:
            with self.client.network():
                data = response.read(min(CHUNK, left))
                if not data:
                    raise Disconnected('The connection to the worker PC was closed.')
            left -= len(data)
            progress.add(len(data))
            yield data

    def download(self, name, stamp, progress, merge=False):
        path, before = inside(self.root, name), progress.done

        def work():
            progress.done = before
            chunks = self.read('/get', dict(project=self.id, name=name), progress)
            temporary = temporary_for(path)
            try:
                if is_receipt(name, stamp[0]):
                    data = self.stamps.to_local(b''.join(chunks))
                    if merge:
                        from ..storage import atomic_json
                        return atomic_json(path, merge_json(self.manifest, path.read_bytes(), data))
                    temporary.write_bytes(data)
                else:
                    with temporary.open('wb') as stream:
                        for data in chunks:
                            stream.write(data)
                if temporary.stat().st_size != stamp[0]:
                    raise RemoteError('A result file changed while it was received. Run the step again.')
                publish(temporary, path, stamp)
            finally:
                temporary.unlink(missing_ok=True)
        self.client.attempt(work)

    def mesh_asset(self, name):
        try:
            value = json.loads(inside(self.root, name).read_text(encoding='utf-8')).get('asset')
        except (OSError, ValueError, AttributeError):
            return []
        value = str(value or '').replace('\\', '/').rsplit('/', 1)[-1]
        return [value] if ASSET.fullmatch(value) else []

    def body_asset(self, name):
        """The 3D body surface needs one shared file, stored beside the body model."""
        path = identity.body_assets() / name
        if path.is_file():
            return

        def work():
            header = {}

            def opened(response):
                header.update(stamp=[int(response.headers['Content-Length']), int(response.headers['X-Mocap-Time'])])
                progress.total, progress.done = header['stamp'][0], 0
            progress = Progress('Receiving the body surface (first time only)', 0)
            temporary = temporary_for(path)
            try:
                with temporary.open('wb') as stream:
                    for data in self.read('/asset', dict(name=name), progress, opened):
                        stream.write(data)
                publish(temporary, path, header['stamp'])
            finally:
                temporary.unlink(missing_ok=True)
        self.client.attempt(work)

    # Paths ----------------------------------------------------------------------

    def relative(self, path):
        path = Path(path).resolve()
        return path.relative_to(self.root).as_posix()

    def localize(self, value):
        """Replace the worker's job folder by this project's folder."""
        if isinstance(value, str):
            at = value.lower().find(self.remote_root.lower())
            while at >= 0:
                value = value[:at] + str(self.root) + value[at + len(self.remote_root):]
                at = value.lower().find(self.remote_root.lower(), at + len(str(self.root)))
            return value
        if isinstance(value, list):
            return [self.localize(item) for item in value]
        if isinstance(value, dict):
            return {key: self.localize(item) for key, item in value.items()}
        return value


def job_request(project, stage, arguments):
    """Describe the stage with paths relative to the project only."""
    arguments = list(arguments)
    value = dict(stage=stage, project=project.id, arguments=[],
                 environment={name: os.environ[name] for name in ENVIRONMENT if name in os.environ})
    at = arguments.index('--project')
    value['path'] = project.relative(arguments[at + 1])
    del arguments[at:at + 2]
    if stage == 'exmr_batch':
        request = json.loads(Path(arguments[arguments.index('--request') + 1]).read_text(encoding='utf-8'))
        value['batch'] = dict(phase=request['phase'], root=project.relative(request['root']),
                              jobs=[dict(path=project.relative(job['project']), result=job['result'], force=bool(job.get('force')))
                                    for job in request['jobs']])
        return value
    unknown = [item for item in arguments if item.startswith('--') and item not in FLAGS]
    if unknown:
        raise RemoteError('Remote Mode does not support this option yet: ' + unknown[0])
    value['arguments'] = arguments
    return value


def run(job, stage, arguments):
    worker = settings.current_worker()
    place = (worker or {}).get('name') or (worker or {}).get('address') or 'worker PC'
    emit('progress', current=0, total=0, phase='connect', message=f'Connecting to {place}')
    client = connect(worker, report=report_connection)
    info = client.call('/info', {})
    check_versions(info)
    from ..models import STAGE_REQUIREMENTS
    stages = ('exmr_preprocess', 'exmr_features', 'exmr') if stage == 'exmr_batch' else (stage,)
    absent = [key for item in stages for key in STAGE_REQUIREMENTS.get(item, ()) if key not in info['models']]
    if absent:
        raise RemoteError('The worker PC is missing models. Open Model Manager on it and prepare: ' + ', '.join(info['missing'] or absent))
    stamps = Stamps(*identity.stamp_pairs({**identity.code(), **identity.models()}, {**info['code'], **info['models']}))
    from ..project_storage import storage_root
    from ..project_workspace import is_workspace
    target = Path(arguments[arguments.index('--project') + 1]).resolve()
    root = storage_root(target)
    if root is None or not is_workspace(root):
        raise RemoteError('This project uses an older layout. Create a new project from the video to use Remote Mode.')
    project = Project(client, root, stamps)
    project.send()
    request = dict(job_request(project, stage, arguments), job=job)
    client.close()
    held, code, waiting = [], None, None
    for item in client.run(request):
        if 'wait' in item:
            running = 'its own work' if item['running'] == 'This PC' else item['running']
            text = f"Waiting for the worker PC: {item['wait']} job{'s' if item['wait'] != 1 else ''} ahead ({running})"
            if text != waiting:
                emit('info', message=text)
            waiting = text
            emit('progress', current=0, total=0, phase='wait', message=text)
        elif 'out' in item:
            line = item['out']
            if line.startswith(PREFIX):
                event = project.localize(json.loads(line[len(PREFIX):]))
                line = PREFIX + json.dumps(event, ensure_ascii=False)
                if event.get('type') in AFTER_FILES and not event.get('batch_inner'):
                    held.append(line)
                    continue
            else:
                line = project.localize(line)
            print(line, flush=True)
        elif 'err' in item:
            print(project.localize(item['err']), file=sys.stderr, flush=True)
        elif 'error' in item:
            raise RemoteError(item['error'])
        elif 'exit' in item:
            code = item['exit']
        elif 'start' in item:
            emit('progress', current=0, total=0, phase='start', message=f'Processing on {place}')
        else:
            print(flush=True)  # An empty line: the window sees activity, the Console shows nothing.
    # A failed stage also saves its state, and finished parts are not repeated.
    project.fetch()
    for line in held:
        print(line, flush=True)
    client.report = None  # The result is here. Nothing below is worth waiting for.
    try:
        client.call('/cancel', dict(job=job))
    except (RemoteError, OSError):
        pass
    client.close()
    return code


def hold(command):
    """Run one of the worker PC's own jobs when its turn comes."""
    import subprocess
    value = settings.load()['backend']
    stream = None
    try:
        client = Client('127.0.0.1', value['port'], value['key']).open('This PC')
        client.close()
        stream = client.stream('/hold', {})
        for item in stream:
            if 'start' in item:
                break
            text = f"Waiting for {item['wait']} remote job{'s' if item['wait'] != 1 else ''} ({item['running']})"
            emit('progress', current=0, total=0, phase='wait', message=text)
    except RemoteError as error:
        emit('info', message='Running without the Backend Mode queue. ' + str(error))
    try:
        return subprocess.call(command)
    finally:
        if stream is not None:
            stream.close()


def main(arguments):
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(encoding='utf-8', errors='backslashreplace')
    if arguments[0] == 'hold':
        return hold(arguments[1:])
    _, job, stage, *rest = arguments
    try:
        return run(job, stage, rest)
    except RemoteError as error:
        emit('failed', stage=stage, message=str(error))
    except (OSError, ValueError, KeyError) as error:
        import traceback
        traceback.print_exc()
        from ..storage import path_error_message
        emit('failed', stage=stage, message='Remote processing failed. ' + path_error_message(error))
    return 1
