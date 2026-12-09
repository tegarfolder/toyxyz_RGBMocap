"""Backend Mode: run ExMR stages for other PCs on the local network.

This is a separate process owned by the app window. It accepts signed requests
for known processing stages inside its own job folders, and runs them one at a
time through the same worker command as the desktop. It never accepts a command
line, a path outside a job folder or a download from the internet.

A job belongs to this process, not to the connection that started it. A team PC
that loses the network can connect again and continue reading the same job.
"""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..paths import HOME, ROOT, worker_command
from . import copies, identity, settings
from .files import ASSET, duplicate, inside, publish, scan, temporary_for
from .protocol import CHUNK, HEARTBEAT, MAX_JSON, PROTOCOL, RemoteError, session_key, sign

JOB = re.compile(r'[0-9a-f]{32}')
VALUE = re.compile(r'[A-Za-z0-9_.+-]{1,64}')
FLAGS = {'--force': 0, '--result': 1, '--person-id': 1, '--first-frame': 1, '--end-frame': 1, '--floor': 1,
         '--correction-preset': 1, '--correction-mode': 1, '--foot-lock': 1, '--hand-lock': 1,
         '--body-contact': 1, '--pelvis-offset': 1}
ENVIRONMENT = {'RGB_MOCAP_COMPUTE_MODE', 'RGB_MOCAP_RESOURCE_SAFETY', 'RGB_MOCAP_EXMR_OPTIONS'}
MAX_FILE = 64 * 1024 ** 3
FREE_SPACE = 3 * 1024 ** 3
SESSION_SECONDS = 24 * 3600
GRACE = 15 * 60           # A job without its team PC is stopped after this time.
KEEP_RESULT = 12 * 3600   # A finished job waits this long to be collected.
MAX_OUTPUT = 32 * 1024 ** 2
GONE = ('The worker PC no longer has this job. RGB MoCap was restarted there, or the connection was lost for too long. '
        'Run the step again to continue from the last finished part.')


printing = threading.Lock()


def emit(state, **value):
    with printing:
        print('@@MOCAP@@' + json.dumps(dict(type='backend', state=state, **value), ensure_ascii=False), flush=True)


def local_network(address):
    value = ipaddress.ip_address(address.split('%')[0])
    value = getattr(value, 'ipv4_mapped', None) or value
    return value.is_loopback or value.is_private or value.is_link_local


class Ticket:
    """A place in the line. The worker PC's own jobs use this directly."""

    def __init__(self, pc, stage=''):
        self.pc, self.stage = pc, stage
        self.since, self.percent = time.monotonic(), None

    def connected(self):
        return True


class JobQueue:
    """First come, first served. The worker PC's own jobs wait in the same line."""

    def __init__(self):
        self.condition = threading.Condition()
        self.line = []
        self.running = None

    def join(self, ticket):
        with self.condition:
            self.line.append(ticket)
        self.changed()

    def leave(self, ticket):
        with self.condition:
            if ticket in self.line:
                self.line.remove(ticket)
            if self.running is ticket:
                self.running = None
        self.changed()

    def turn(self, ticket, seconds):
        """Take the next turn if it is ours; otherwise wait a moment for a change."""
        with self.condition:
            if self.running is None:
                # A PC that lost its connection keeps its place but holds nobody up.
                if next((other for other in self.line if other.connected()), None) is ticket:
                    self.running, ticket.since = ticket, time.monotonic()
                    self.line.remove(ticket)
                    self.line.insert(0, ticket)
                    started = True
                else:
                    started = False
            else:
                started = False
            if not started:
                self.condition.wait(seconds)
        if started:
            self.changed()
        return started

    def ahead(self, ticket):
        """How many jobs come first, and the PC of the next or running one."""
        with self.condition:
            if ticket not in self.line:
                return 0, ''
            return self.line.index(ticket), self.line[0].pc

    def describe(self):
        now = time.monotonic()
        with self.condition:
            return [dict(pc=ticket.pc, stage=ticket.stage, running=ticket is self.running, connected=ticket.connected(),
                         seconds=round(now - ticket.since), percent=ticket.percent) for ticket in self.line]

    def changed(self):
        with self.condition:
            self.condition.notify_all()
        emit('queue', jobs=self.describe())


class Stopped(Exception):
    pass


class Job(Ticket):
    """One requested stage, its numbered output, and the PC that is reading it."""

    def __init__(self, name, root, value, pc):
        super().__init__(pc, str(value.get('stage'))[:40])
        self.name, self.root, self.value = name, root, value
        self.condition = threading.Condition()
        self.output, self.size, self.next = deque(), 0, 0
        self.reader, self.lost = None, time.monotonic()
        self.reason, self.done = None, False

    def connected(self):
        return self.reader is not None

    def add(self, item, done=False):
        if item.get('out', '').startswith('@@MOCAP@@'):
            self.read_progress(item['out'])
        with self.condition:
            line = json.dumps(dict(n=self.next, **item), ensure_ascii=False).encode('utf-8') + b'\n'
            self.output.append(line)
            self.next += 1
            self.size += len(line)
            while self.size > MAX_OUTPUT and len(self.output) > 1:
                self.size -= len(self.output.popleft())
            self.done = self.done or done
            self.condition.notify_all()

    def read_progress(self, line):
        try:
            event = json.loads(line[len('@@MOCAP@@'):])
            if event.get('type') == 'progress':
                total = event.get('total') or 0
                self.percent = min(100, int(100 * event.get('current', 0) / total)) if total > 0 else None
        except (ValueError, TypeError, AttributeError):
            pass

    def attach(self, reader):
        with self.condition:
            self.reader = reader  # A reader left over from a lost connection ends itself.
            self.condition.notify_all()

    def detach(self, reader):
        with self.condition:
            if self.reader is reader:
                self.reader, self.lost = None, time.monotonic()

    def read(self, reader, after, seconds):
        """Lines from number `after`, or none after `seconds`. None: nothing follows."""
        with self.condition:
            if after >= self.next and not self.done and self.reader is reader:
                self.condition.wait(seconds)
            if self.reader is not reader:
                return None, after
            if after >= self.next:
                return (None if self.done else []), after
            count = min(self.next - after, len(self.output))
            return [self.output[i] for i in range(-count, 0)], self.next

    def stop(self, reason):
        self.reason = self.reason or reason

    def check(self):
        if self.reason is None and not self.connected() and time.monotonic() - self.lost > GRACE:
            self.stop('The connection was lost for too long.')
        if self.reason is not None:
            raise Stopped()


class Backend:
    def __init__(self, key):
        self.key = key
        self.queue = JobQueue()
        self.sessions, self.lock = {}, threading.Lock()
        self.jobs, self.cancelled = {}, deque(maxlen=256)
        self.files = threading.RLock()  # Held while files or jobs of a project change.
        self.copies = dict(projects=0, size=0)
        self.stopping = False
        self.ready = threading.Event()
        self.facts = {}
        threading.Thread(target=self.prepare, daemon=True).start()
        threading.Thread(target=self.housekeeping, daemon=True).start()

    def prepare(self):
        """Hash the app and any model without a receipt once, before the first job."""
        try:
            identity.models()
            self.facts = dict(gpu=identity.gpu_name(), name=socket.gethostname())
        except Exception as error:
            self.facts = dict(error=f'The worker PC could not check its own files: {error}')
        self.ready.set()

    def info(self):
        if not self.ready.wait(25):
            raise RemoteError('The worker PC is still checking its model files. Try again in a minute.')
        if 'error' in self.facts:
            raise RemoteError(self.facts['error'])
        # Read again: models can be added, or the app updated, while this runs.
        return {**self.facts, 'code': identity.code(), 'models': identity.models(),
                'missing': identity.missing_models(), 'jobs': self.queue.describe()}

    # Sessions -----------------------------------------------------------------

    def open_session(self, value):
        if value.get('protocol') != PROTOCOL:
            raise RemoteError('The two PCs use different RGB MoCap versions. Update both PCs.')
        client = value.get('nonce')
        if not isinstance(client, str) or not re.fullmatch(r'[0-9a-f]{32}', client):
            raise RemoteError('Invalid request.')
        server, name = secrets.token_hex(16), secrets.token_hex(16)
        label = re.sub(r'[^\w .-]', '', str(value.get('name') or ''))[:40] or 'PC'
        now = time.monotonic()
        with self.lock:
            self.sessions = {k: v for k, v in self.sessions.items() if now - v['used'] < SESSION_SECONDS}
            while len(self.sessions) >= 256:
                # Unproven sessions go first, so strangers cannot push out real ones.
                victim = min(self.sessions, key=lambda k: (self.sessions[k]['count'] > 0, self.sessions[k]['used']))
                del self.sessions[victim]
            self.sessions[name] = dict(secret=session_key(self.key, client, server), count=0, used=now, label=label)
        return dict(session=name, nonce=server, proof=sign(self.key, 'server', client, server))

    def authorize(self, headers, path):
        session = self.sessions.get(headers.get('X-Mocap-Session') or '')
        meta, digest = headers.get('X-Mocap-Meta') or '{}', headers.get('X-Mocap-Body') or ''
        try:
            count = int(headers.get('X-Mocap-Count') or 0)
        except ValueError:
            count = 0
        valid = session is not None and hmac.compare_digest(
            sign(session['secret'], count, path, meta, digest).encode(), (headers.get('X-Mocap-Sign') or '').encode('utf-8', 'replace'))
        if valid:
            with self.lock:
                valid = count > session['count']
                if valid:
                    session.update(count=count, used=time.monotonic())
        if not valid:
            time.sleep(.5)
            raise RemoteError('The key does not match the one shown in Backend Mode on the worker PC.')
        return session, json.loads(meta)

    # Job folders --------------------------------------------------------------

    def root(self, value):
        name = value.get('project')
        if not isinstance(name, str) or not copies.PROJECT.fullmatch(name):
            raise RemoteError('Invalid project.')
        return identity.storage() / name

    @contextmanager
    def changing(self, root):
        """Allow file changes only while no job reads or writes this copy."""
        with self.files:
            if any(job.root == root and not job.done for job in self.jobs.values()):
                raise RemoteError('The worker PC is already processing this project. Try again in a minute.')
            yield

    def remove_copy(self, root):
        with self.files:
            # Also keep finished results that a team PC has not collected yet.
            if any(job.root == root for job in self.jobs.values()) or time.time() - copies.last_used(root) < copies.RECENT:
                return False
            return copies.remove(root)

    def clean(self, days=None):
        removed = copies.clean(self.remove_copy, days)
        self.copies = copies.usage()
        return removed

    def housekeeping(self):
        while True:
            try:
                now = time.monotonic()
                with self.files:
                    for job in [job for job in self.jobs.values()
                                if job.done and not job.connected() and now - job.lost > KEEP_RESULT]:
                        del self.jobs[job.name]
                self.clean(settings.load()['backend']['keep_days'])
            except Exception as error:
                print(f'Backend Mode could not clean up: {error}', file=sys.stderr, flush=True)
            time.sleep(600)

    def show_queue(self, _value):
        return dict(name=socket.gethostname(), jobs=self.queue.describe(), copies=self.copies)

    def open_project(self, value):
        root = self.root(value)
        root.mkdir(parents=True, exist_ok=True)
        copies.touch(root)
        if copies.free() < copies.ROOM:
            self.clean()
        if copies.free() < FREE_SPACE:
            raise RemoteError('The worker PC is low on disk space. Free at least 3 GB there.')
        try:
            known = json.loads(root.with_suffix('.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            known = None
        known = known if isinstance(known, dict) else dict(files=[], times='')
        return dict(root=str(root.resolve()), files=scan(root), known=known['files'], times=known['times'])

    def changes(self, value):
        """Remove files the owner deleted, and link files already stored here."""
        root = self.root(value)
        with self.changing(root):
            for name in value.get('delete', []):
                inside(root, name).unlink(missing_ok=True)
            for name, source, stamp in value.get('copy', []):
                duplicate(inside(root, source), inside(root, name), stamp)
        return {}

    def commit(self, value):
        """Remember the owner's files, to recognise later deletions, and the file times in their receipts."""
        from ..storage import atomic_json
        root = self.root(value)
        names, times = value.get('files'), value.get('times')
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            raise RemoteError('Invalid file list.')
        if not isinstance(times, str) or len(times) > 64:
            raise RemoteError('Invalid file list.')
        for name in names:
            inside(root, name)
        atomic_json(root.with_suffix('.json'), dict(files=names, times=times))
        copies.touch(root)
        return {}

    # Processing ---------------------------------------------------------------

    def command(self, root, value):
        """Build the worker command from checked parts only."""
        stage = value.get('stage')
        if stage not in settings.WORKER_STAGES:
            raise RemoteError('The worker PC does not run this step: ' + str(stage)[:40])

        def project(name):
            path = root if name == '.' else inside(root, str(name) + '/project.json').parent
            if not (path / 'project.json').is_file():
                raise RemoteError('The project was not sent completely. Try again.')
            return path.resolve()
        target = project(value.get('path'))
        from ..motion_tools import require_supported_project
        if require_supported_project(target).key not in settings.WORKER_TOOLS:
            raise RemoteError('Remote Mode supports ExMR projects for now.')
        if stage == 'exmr_batch':
            from ..queue_groups import write_request
            batch = value['batch']
            jobs = [dict(project=str(project(job['path'])), result=str(job['result']), force=bool(job['force']))
                    for job in batch['jobs']]
            request = write_request(stage, ['--batch-root', str(project(batch['root'])), '--batch-phase', str(batch['phase']),
                                            '--batch-items', json.dumps(jobs)])
            return worker_command(stage, '--request', str(request), '--project', str(target)), request
        arguments, rest = ['--project', str(target)], list(value.get('arguments', []))
        while rest:
            flag = rest.pop(0)
            if flag not in FLAGS:
                raise RemoteError('Unsupported option: ' + str(flag)[:40])
            arguments.append(flag)
            for _ in range(FLAGS[flag]):
                item = rest.pop(0) if rest else None
                if not isinstance(item, str) or not VALUE.fullmatch(item):
                    raise RemoteError('Invalid value for ' + flag)
                arguments.append(item)
        return worker_command(stage, *arguments), None

    def environment(self, value):
        environment = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
        for name, item in (value.get('environment') or {}).items():
            if name not in ENVIRONMENT or not isinstance(item, str) or len(item) > 4096 or '\0' in item:
                raise RemoteError('Unsupported setting: ' + str(name)[:60])
            environment[name] = item
        return environment

    def job(self, value, pc):
        """Find the job a team PC reads again, or start a new one."""
        name = value.get('job')
        if not isinstance(name, str) or not JOB.fullmatch(name):
            raise RemoteError('Invalid job.')
        with self.files:
            if name in self.jobs:
                return self.jobs[name]
            if value.get('started') or name in self.cancelled:
                raise RemoteError(GONE)
            if self.stopping:
                raise RemoteError('Backend Mode was turned off on the worker PC.')
            root = self.root(value)
            with self.changing(root):
                job = self.jobs[name] = Job(name, root, value, pc)
        threading.Thread(target=self.work, args=(job,), daemon=True).start()
        return job

    def work(self, job):
        request, result, started = None, 'failed', time.monotonic()
        self.queue.join(job)
        emit('started', pc=job.pc, stage=job.stage)
        try:
            while not self.queue.turn(job, 1):
                job.check()
            started = time.monotonic()
            job.add(dict(start=True))
            command, request = self.command(job.root, job.value)
            code = self.process(command, self.environment(job.value), job)
            result, last = 'finished' if code == 0 else 'failed', dict(exit=code)
        except Stopped:
            result, last = 'cancelled', dict(error=job.reason)
        except Exception as error:
            last = dict(error=str(error) if isinstance(error, RemoteError) else f'The worker PC could not run this step: {error}')
        try:
            if request is not None:
                from ..queue_groups import remove_request
                remove_request(request)
            copies.touch(job.root)
        except OSError:
            pass
        self.queue.leave(job)
        job.add(last, done=True)
        emit('ended', pc=job.pc, stage=job.stage, result=result, seconds=round(time.monotonic() - started, 1))

    def cancel(self, value):
        """Stop one job, or clear what an earlier run of the same project left behind."""
        name = value.get('job')
        if name is not None:
            if not isinstance(name, str) or not JOB.fullmatch(name):
                raise RemoteError('Invalid job.')
            with self.files:
                self.cancelled.append(name)
                jobs = [self.jobs[name]] if name in self.jobs else []
        else:
            root = self.root(value)
            with self.files:
                jobs = [job for job in self.jobs.values() if job.root == root and (job.done or not job.connected())]
        for job in jobs:
            job.stop('Cancelled.')
        with self.queue.condition:
            self.queue.condition.notify_all()
        limit = time.monotonic() + 15
        while any(not job.done for job in jobs) and time.monotonic() < limit:
            time.sleep(.05)
        with self.files:
            for job in jobs:
                if job.done:
                    self.jobs.pop(job.name, None)
        return {}

    def process(self, command, environment, job):
        from ..cli_runner import stop_worker
        from ..processing_guard import ProcessingGuard
        process = subprocess.Popen(command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8', errors='replace',
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        guard, readers, shown = None, [], None

        def read(stream, name):
            try:
                # tqdm redraws with carriage returns; universal newlines split them.
                for line in stream:
                    job.add({name: line.rstrip('\n')[:MAX_JSON // 8]})
                    if guard is not None:
                        guard.output()
            except (OSError, ValueError):
                pass  # Closed after the process was stopped.
        try:
            for item in ((process.stdout, 'out'), (process.stderr, 'err')):
                readers.append(threading.Thread(target=read, args=item, daemon=True))
                readers[-1].start()
            try:
                guard = ProcessingGuard(process.pid, resource_safety=environment.get('RGB_MOCAP_RESOURCE_SAFETY') != '0')
            except Exception:
                pass
            while True:
                job.check()
                message = guard.check() if guard is not None else None
                if message:
                    raise RemoteError(message)
                if job.percent != shown:
                    shown = job.percent
                    self.queue.changed()
                try:
                    code = process.wait(timeout=.5)
                    break
                except subprocess.TimeoutExpired:
                    pass
            for reader in readers:
                reader.join(timeout=30)
            return code
        finally:
            stop_worker(process)
            for reader in readers:
                reader.join(timeout=5)
            for stream, reader in zip((process.stdout, process.stderr), readers):
                if not reader.is_alive():
                    stream.close()

    def hold(self, connection, send):
        """Keep this PC's own job in the line until its launcher disconnects."""
        ticket = Ticket('This PC')
        self.queue.join(ticket)
        try:
            while not self.queue.turn(ticket, HEARTBEAT):
                ahead, running = self.queue.ahead(ticket)
                send(dict(wait=ahead, running=running))
            send(dict(start=True))
            connection.settimeout(None)
            while connection.recv(1024):
                pass
        except OSError:
            pass
        finally:
            self.queue.leave(ticket)

    def shutdown(self):
        self.stopping = True
        jobs = [job for job in list(self.jobs.values()) if not job.done]
        for job in jobs:
            job.stop('Backend Mode was turned off on the worker PC. Run the step again to continue.')
        limit = time.monotonic() + 3
        while any(not job.done for job in jobs) and time.monotonic() < limit:
            time.sleep(.05)
        if jobs:
            time.sleep(.3)  # Let the team PCs read the message.


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'RGBMoCap'
    sys_version = ''
    timeout = 60
    backend = None
    unread = 0

    def log_message(self, *_):
        pass

    def answer(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def length(self, limit):
        try:
            length = int(self.headers.get('Content-Length') or '')
        except ValueError:
            length = -1
        if not 0 <= length <= limit:
            raise RemoteError('Invalid request size.')
        return length

    def body(self):
        data = self.rfile.read(self.length(MAX_JSON))
        if hashlib.sha256(data).hexdigest() != self.headers.get('X-Mocap-Body'):
            raise RemoteError('The request was damaged. Try again.')
        value = json.loads(data.decode('utf-8'))
        if not isinstance(value, dict):
            raise RemoteError('Invalid request.')
        return value

    def do_POST(self):
        backend, streaming = self.backend, False
        try:
            if not local_network(self.client_address[0]):
                raise RemoteError('Backend Mode accepts PCs on the local network only.')
            if self.path == '/session':
                if self.length(4096) > 4096:
                    raise RemoteError('Invalid request.')
                return self.answer(backend.open_session(self.body()))
            session, meta = backend.authorize(self.headers, self.path)
            self.unread = 0
            if self.path == '/put':
                return self.receive(meta)
            value = self.body()
            if self.path in ('/run', '/hold'):
                streaming = True
                return self.stream(value, session)
            if self.path in ('/get', '/asset'):
                return self.deliver(value)
            actions = {'/info': lambda _: backend.info(), '/open': backend.open_project, '/cancel': backend.cancel,
                       '/changes': backend.changes, '/commit': backend.commit, '/queue': backend.show_queue}
            if ipaddress.ip_address(self.client_address[0]).is_loopback:
                actions['/clean'] = lambda _: dict(removed=backend.clean(0), copies=backend.copies)
            if self.path not in actions:
                raise RemoteError('Unknown request.')
            self.answer(actions[self.path](value))
        except (RemoteError, ValueError, KeyError, TypeError, OSError) as error:
            self.close_connection = True
            if streaming or isinstance(error, (ConnectionError, socket.timeout)):
                return
            message = str(error) if isinstance(error, RemoteError) else f'The worker PC could not finish the request: {error}'
            try:
                # The other PC reads this answer only after sending its whole file.
                while self.unread:
                    data = self.rfile.read(min(self.unread, CHUNK))
                    if not data:
                        return
                    self.unread -= len(data)
                self.answer(dict(error=message), 400)
            except OSError:
                pass

    def receive(self, meta):
        """Store one uploaded file, only after its whole content was verified."""
        length = self.unread = self.length(MAX_FILE)
        root = self.backend.root(meta)
        path, stamp = inside(root, meta.get('name')), [int(v) for v in meta['stamp']]
        if length != stamp[0]:
            raise RemoteError('A project file changed while it was sent. Try again.')
        if shutil.disk_usage(HOME).free < length + FREE_SPACE // 3:
            self.backend.clean()
            if shutil.disk_usage(HOME).free < length + FREE_SPACE // 3:
                raise RemoteError('The worker PC is low on disk space.')
        copies.touch(root)
        with self.backend.changing(root):
            temporary = temporary_for(path)
        digest = hashlib.sha256()
        try:
            with temporary.open('wb') as stream:
                while self.unread:
                    data = self.rfile.read(min(self.unread, CHUNK))
                    if not data:
                        raise ConnectionError('The upload stopped.')
                    self.unread -= len(data)
                    digest.update(data)
                    stream.write(data)
            if digest.hexdigest() != self.headers.get('X-Mocap-Body'):
                raise RemoteError('A project file was damaged on the way. Try again.')
            with self.backend.changing(root):
                publish(temporary, path, stamp)
            copies.touch(root)
        finally:
            temporary.unlink(missing_ok=True)
        self.answer({})

    def deliver(self, value):
        if self.path == '/asset':
            name = value.get('name')
            if not isinstance(name, str) or not ASSET.fullmatch(name):
                raise RemoteError('Invalid file.')
            path = identity.body_assets() / name
        else:
            path = inside(self.backend.root(value), value.get('name'))
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            self.send_response(200)
            self.send_header('Content-Length', str(stat.st_size))
            self.send_header('X-Mocap-Time', str(stat.st_mtime_ns))
            self.end_headers()
            shutil.copyfileobj(stream, self.wfile, CHUNK)

    def stream(self, value, session):
        """Newline-separated JSON until the job ends. The job outlives this socket."""
        self.close_connection = True
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-ndjson')
        self.send_header('Connection', 'close')
        self.end_headers()

        def send(item):
            self.wfile.write(json.dumps(item, ensure_ascii=False).encode('utf-8') + b'\n')
        queue = self.backend.queue
        if self.path == '/hold':
            if ipaddress.ip_address(self.client_address[0]).is_loopback:
                self.backend.hold(self.connection, send)
            return
        try:
            after = max(0, int(value.get('after') or 0))
            job = self.backend.job(value, session['label'])
        except (RemoteError, ValueError, TypeError) as error:
            return send(dict(error=str(error)))
        reader, seconds = object(), 0
        job.attach(reader)
        queue.changed()
        try:
            while True:
                lines, after = job.read(reader, after, seconds)
                if lines is None:
                    return
                for line in lines:
                    self.wfile.write(line)
                if not lines:
                    waiting = queue.running is not job and not job.done
                    ahead, running = queue.ahead(job) if waiting else (0, '')
                    send(dict(wait=ahead, running=running) if ahead else dict(beat=True))
                seconds = HEARTBEAT
        finally:
            job.detach(reader)
            if not job.done:
                queue.changed()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let two programs share the port.
    allow_reuse_address = False
    request_queue_size = 32

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if not isinstance(error, (ConnectionError, socket.timeout)):
            print(f'Backend Mode request failed: {error}', file=sys.stderr, flush=True)


def local_addresses():
    """Addresses that team PCs can enter, without contacting any host."""
    found = []
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = item[4][0]
            if address not in found and not address.startswith(('127.', '169.254.')):
                found.append(address)
    except OSError:
        pass
    return found


def end_children_with_this_process():
    """If this process is killed, Windows also ends its running job.

    Otherwise the job would go on alone and write beside the next one.
    """
    import ctypes
    from ctypes import wintypes

    class Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [('process_time', ctypes.c_int64), ('job_time', ctypes.c_int64), ('flags', wintypes.DWORD),
                    ('minimum', ctypes.c_size_t), ('maximum', ctypes.c_size_t), ('active', wintypes.DWORD),
                    ('affinity', ctypes.c_size_t), ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD),
                    ('io', ctypes.c_uint64 * 6), ('memory', ctypes.c_size_t * 4)]
    kernel = ctypes.WinDLL('kernel32')
    kernel.CreateJobObjectW.restype = kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
    kernel.AssignProcessToJobObject.argtypes = wintypes.HANDLE, wintypes.HANDLE
    group = kernel.CreateJobObjectW(None, None)  # Stays open until this process ends.
    limits = Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (group and kernel.SetInformationJobObject(group, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(group, kernel.GetCurrentProcess())):
        print('Backend Mode cannot link its jobs to this process.', file=sys.stderr, flush=True)


def main():
    value = settings.load()['backend']
    if len(value['key']) < settings.MIN_KEY:
        emit('failed', message='Backend Mode needs a key. Open Remote and Backend Mode to create one.')
        return 2
    backend = Backend(value['key'])
    Handler.backend = backend
    try:
        server = Server(('0.0.0.0', value['port']), Handler)
    except OSError as error:
        emit('failed', message=f"Backend Mode could not use port {value['port']}: {error.strerror or error}")
        return 2
    emit('listening', port=value['port'], addresses=local_addresses(), name=socket.gethostname())

    def owner_closed():
        # The app holds this pipe open. It ends when the app closes or crashes.
        while sys.stdin.buffer.read(1):
            pass
        backend.shutdown()
        os._exit(0)
    threading.Thread(target=owner_closed, daemon=True).start()
    if os.name == 'nt':
        import ctypes
        end_children_with_this_process()
        # Stay awake for team PCs: ES_CONTINUOUS | ES_SYSTEM_REQUIRED. Ends with this process.
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    server.serve_forever()
    return 0
