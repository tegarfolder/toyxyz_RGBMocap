"""Backend Mode: run ExMR stages for other PCs on the local network.

This is a separate process owned by the app window. It accepts signed requests
for known processing stages inside its own job folders, and runs them one at a
time through the same worker command as the desktop. It never accepts a command
line, a path outside a job folder or a download from the internet.
"""
import hashlib
import hmac
import ipaddress
import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..paths import HOME, ROOT, worker_command
from . import identity, settings
from .files import ASSET, duplicate, inside, publish, scan, temporary_for
from .protocol import CHUNK, HEARTBEAT, MAX_JSON, PROTOCOL, RemoteError, session_key, sign

PROJECT = re.compile(r'[0-9a-f]{16}')
VALUE = re.compile(r'[A-Za-z0-9_.+-]{1,64}')
FLAGS = {'--force': 0, '--result': 1, '--person-id': 1, '--first-frame': 1, '--end-frame': 1, '--floor': 1,
         '--correction-preset': 1, '--correction-mode': 1, '--foot-lock': 1, '--hand-lock': 1,
         '--body-contact': 1, '--pelvis-offset': 1}
ENVIRONMENT = {'RGB_MOCAP_COMPUTE_MODE', 'RGB_MOCAP_RESOURCE_SAFETY', 'RGB_MOCAP_EXMR_OPTIONS'}
MAX_FILE = 64 * 1024 ** 3
FREE_SPACE = 3 * 1024 ** 3
SESSION_SECONDS = 24 * 3600


def emit(state, **value):
    print('@@MOCAP@@' + json.dumps(dict(type='backend', state=state, **value), ensure_ascii=False), flush=True)


def local_network(address):
    value = ipaddress.ip_address(address.split('%')[0])
    value = getattr(value, 'ipv4_mapped', None) or value
    return value.is_loopback or value.is_private or value.is_link_local


class JobQueue:
    """First come, first served. The worker PC's own jobs wait in the same line."""

    def __init__(self):
        self.condition = threading.Condition()
        self.waiting = []

    def join(self, label):
        ticket = dict(label=label)
        with self.condition:
            self.waiting.append(ticket)
            self.condition.notify_all()
        self.report()
        return ticket

    def leave(self, ticket):
        with self.condition:
            if ticket in self.waiting:
                self.waiting.remove(ticket)
            self.condition.notify_all()
        self.report()

    def wait(self, ticket, seconds):
        """Return how many jobs are ahead and the running job's label."""
        with self.condition:
            if self.waiting[0] is not ticket:
                self.condition.wait(seconds)
            index = next(i for i, other in enumerate(self.waiting) if other is ticket)
            return index, self.waiting[0]['label']

    def labels(self):
        with self.condition:
            return [ticket['label'] for ticket in self.waiting]

    def report(self):
        emit('queue', jobs=self.labels())


class Backend:
    def __init__(self, key):
        self.key = key
        self.queue = JobQueue()
        self.sessions, self.lock = {}, threading.Lock()
        self.busy = set()
        self.processes = set()
        self.stopping = False
        self.ready = threading.Event()
        self.facts = {}
        threading.Thread(target=self.prepare, daemon=True).start()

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
                'missing': identity.missing_models(), 'jobs': self.queue.labels()}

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
        if not isinstance(name, str) or not PROJECT.fullmatch(name):
            raise RemoteError('Invalid project.')
        return identity.storage() / name

    @contextmanager
    def exclusive(self, root):
        with self.lock:
            if root.name in self.busy:
                raise RemoteError('The worker PC is already processing this project.')
            self.busy.add(root.name)
        try:
            yield
        finally:
            with self.lock:
                self.busy.discard(root.name)

    def open_project(self, value):
        root = self.root(value)
        root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(root).free < FREE_SPACE:
            raise RemoteError('The worker PC is low on disk space. Free at least 3 GB there.')
        try:
            known = json.loads(root.with_suffix('.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            known = []
        return dict(root=str(root.resolve()), files=scan(root), known=known)

    def changes(self, value):
        """Remove files the owner deleted, and link files already stored here."""
        root = self.root(value)
        with self.exclusive(root):
            for name in value.get('delete', []):
                inside(root, name).unlink(missing_ok=True)
            for name, source, stamp in value.get('copy', []):
                duplicate(inside(root, source), inside(root, name), stamp)
        return {}

    def commit(self, value):
        """Remember which files the owner had, to recognise later deletions."""
        from ..storage import atomic_json
        root = self.root(value)
        names = value.get('files')
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            raise RemoteError('Invalid file list.')
        for name in names:
            inside(root, name)
        atomic_json(root.with_suffix('.json'), names)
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

    def run(self, value, label, send):
        root = self.root(value)
        with self.exclusive(root):
            ticket = self.queue.join(label)
            request = None
            try:
                while True:
                    ahead, running = self.queue.wait(ticket, HEARTBEAT)
                    if not ahead:
                        break
                    send(dict(wait=ahead, running=running))
                send(dict(start=True))
                command, request = self.command(root, value)
                return self.process(command, self.environment(value), send)
            finally:
                if request is not None:
                    from ..queue_groups import remove_request
                    remove_request(request)
                self.queue.leave(ticket)

    def process(self, command, environment, send):
        from ..cli_runner import stop_worker
        from ..processing_guard import ProcessingGuard
        process = subprocess.Popen(command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8', errors='replace',
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.processes.add(process)
        lines = queue.Queue(maxsize=512)
        stop = threading.Event()

        def put(item):
            while not stop.is_set():
                try:
                    return lines.put(item, timeout=.5)
                except queue.Full:
                    pass

        def read(stream, name):
            try:
                # tqdm redraws with carriage returns; universal newlines split them.
                for line in stream:
                    put({name: line.rstrip('\n')[:MAX_JSON // 8]})
            finally:
                put(None)
        readers = [threading.Thread(target=read, args=item, daemon=True)
                   for item in ((process.stdout, 'out'), (process.stderr, 'err'))]
        for reader in readers:
            reader.start()
        try:
            try:
                guard = ProcessingGuard(process.pid, resource_safety=environment.get('RGB_MOCAP_RESOURCE_SAFETY') != '0')
            except Exception:
                guard = None
            remaining, check, beat = len(readers), 0., time.monotonic()
            while remaining:
                now = time.monotonic()
                if guard is not None and now >= check:
                    message, check = guard.check(), now + .5
                    if message:
                        raise RemoteError(message)
                try:
                    item = lines.get(timeout=.5)
                except queue.Empty:
                    if now - beat >= HEARTBEAT:
                        send(dict(beat=True))
                        beat = now
                    continue
                if item is None:
                    remaining -= 1
                    continue
                if guard is not None:
                    guard.output()
                send(item)
                beat = now
            return process.wait(timeout=30)
        finally:
            # Reached on completion, and when the other PC cancels or disconnects.
            stop.set()
            stop_worker(process)
            self.processes.discard(process)
            for stream in (process.stdout, process.stderr):
                try:
                    stream.close()
                except OSError:
                    pass

    def hold(self, label, connection, send):
        """Keep this PC's own job in the line until its launcher disconnects."""
        ticket = self.queue.join(label)
        try:
            while True:
                ahead, running = self.queue.wait(ticket, HEARTBEAT)
                if not ahead:
                    break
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
        from ..cli_runner import stop_worker
        self.stopping = True
        for process in list(self.processes):
            stop_worker(process)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'RGBMoCap'
    sys_version = ''
    timeout = 60
    backend = None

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
            if self.path == '/put':
                return self.receive(meta)
            value = self.body()
            if self.path in ('/run', '/hold'):
                streaming = True
                return self.stream(value, session)
            if self.path in ('/get', '/asset'):
                return self.deliver(value)
            actions = {'/info': lambda _: backend.info(), '/open': backend.open_project,
                       '/changes': backend.changes, '/commit': backend.commit}
            if self.path not in actions:
                raise RemoteError('Unknown request.')
            self.answer(actions[self.path](value))
        except (RemoteError, ValueError, KeyError, TypeError, OSError) as error:
            self.close_connection = True
            if streaming or isinstance(error, (ConnectionError, socket.timeout)):
                return
            message = str(error) if isinstance(error, RemoteError) else f'The worker PC could not finish the request: {error}'
            try:
                self.answer(dict(error=message), 400)
            except OSError:
                pass

    def receive(self, meta):
        """Store one uploaded file, only after its whole content was verified."""
        root = self.backend.root(meta)
        path, stamp = inside(root, meta.get('name')), [int(v) for v in meta['stamp']]
        length = self.length(MAX_FILE)
        if length != stamp[0]:
            raise RemoteError('A project file changed while it was sent. Try again.')
        if shutil.disk_usage(HOME).free < length + FREE_SPACE // 3:
            raise RemoteError('The worker PC is low on disk space.')
        with self.backend.exclusive(root):
            temporary = temporary_for(path)
            digest = hashlib.sha256()
            try:
                with temporary.open('wb') as stream:
                    while length:
                        data = self.rfile.read(min(length, CHUNK))
                        if not data:
                            raise ConnectionError('The upload stopped.')
                        digest.update(data)
                        stream.write(data)
                        length -= len(data)
                if digest.hexdigest() != self.headers.get('X-Mocap-Body'):
                    raise RemoteError('A project file was damaged on the way. Try again.')
                publish(temporary, path, stamp)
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
        """Newline-separated JSON until the job ends; closing the socket cancels it."""
        self.close_connection = True
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-ndjson')
        self.send_header('Connection', 'close')
        self.end_headers()

        def send(item):
            if self.backend.stopping:
                raise RemoteError('Backend Mode was turned off on the worker PC.')
            self.wfile.write(json.dumps(item, ensure_ascii=False).encode('utf-8') + b'\n')
        if self.path == '/hold':
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                return
            return self.backend.hold('This PC', self.connection, send)
        label = session['label'] + ' · ' + str(value.get('stage'))[:40]
        started = time.monotonic()
        emit('started', label=label)
        result = 'stopped'
        try:
            code = self.backend.run(value, label, send)
            result = 'finished' if code == 0 else 'failed'
            send(dict(exit=code))
        except (ConnectionError, socket.timeout):
            result = 'cancelled'
        except Exception as error:
            result = 'failed'
            send(dict(error=str(error) if isinstance(error, RemoteError) else f'The worker PC could not run this step: {error}'))
        finally:
            emit('ended', label=label, result=result, seconds=round(time.monotonic() - started, 1))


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
        # Stay awake for team PCs: ES_CONTINUOUS | ES_SYSTEM_REQUIRED. Ends with this process.
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    server.serve_forever()
    return 0
