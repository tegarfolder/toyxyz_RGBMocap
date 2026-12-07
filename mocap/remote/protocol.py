"""Signed requests between RGB MoCap PCs on one local network.

The shared key never travels: both sides prove that they know it. Each request
is signed with its own counter, so a recorded request cannot be sent again.
Contents are not encrypted. Use this on a trusted local network only.
"""
import hashlib
import hmac
import http.client
import json
import os
import secrets
import socket
import time
from contextlib import contextmanager

PROTOCOL = 2
MAX_JSON = 32 * 1024 ** 2
CHUNK = 1024 * 1024
TIMEOUT = 30
HEARTBEAT = 2
STREAM_TIMEOUT = 15  # The worker writes at least every HEARTBEAT seconds while a job runs.
RECONNECT = 10 * 60  # A team PC tries this long to find its worker again.
REFUSED = 20         # The PC answers, but RGB MoCap is not running there.


class RemoteError(RuntimeError):
    """A message that can be shown to the user as it is."""


class Disconnected(RemoteError):
    """The network failed, not the request. Connecting again can help."""

    def __init__(self, message, refused=False):
        super().__init__(message)
        self.refused = refused


def is_network_error(error):
    if isinstance(error, (ConnectionError, TimeoutError, socket.timeout, socket.gaierror, http.client.HTTPException)):
        return True
    # Windows socket errors such as "network is unreachable" have no class of their own.
    return isinstance(error, OSError) and 10000 <= (getattr(error, 'winerror', None) or error.errno or 0) < 12000


class Patience:
    """Decide how long to keep trying after a lost connection."""

    def __init__(self, report):
        self.report, self.lost, self.refused = report, None, None

    def connected(self):
        if self.lost is not None:
            self.report('')
        self.lost = self.refused = None

    def wait(self, error):
        now = time.monotonic()
        self.lost = self.lost or now
        self.refused = (self.refused or now) if error.refused else None
        if now - self.lost > RECONNECT or self.refused and now - self.refused > REFUSED:
            raise RemoteError(str(error) + ' Run the step again to continue.') from error
        self.report('Connection to the worker PC lost. Reconnecting...')
        time.sleep(1 if now - self.lost < 10 else 3)


def sign(key, *parts):
    text = '\n'.join(map(str, parts))
    return hmac.new(key if isinstance(key, bytes) else key.encode('utf-8'), text.encode('utf-8'), hashlib.sha256).hexdigest()


def session_key(key, client, server):
    return bytes.fromhex(sign(key, 'session', client, server))


def file_digest(path):
    from ..storage import sha256
    return sha256(path)


class Client:
    """One relay's connection. Requests are sequential; a running job has its own socket.

    With `report`, a lost connection is opened again. Repeated requests must then
    be safe to run twice, which all file requests are.
    """

    def __init__(self, address, port, key, timeout=TIMEOUT, report=None):
        self.address, self.port, self.key, self.timeout = address, port, key, timeout
        self.session = self.secret = None
        self.counter = 0
        self.connection = None
        self.name, self.report = '', report

    def describe(self, error):
        place = f'{self.address}:{self.port}'
        if isinstance(error, socket.gaierror):
            return f'Cannot find a PC named {self.address} on this network.'
        if isinstance(error, ConnectionRefusedError):
            return f'No RGB MoCap worker answered at {place}. Open RGB MoCap on the worker PC and turn on Backend Mode.'
        if isinstance(error, (TimeoutError, socket.timeout)):
            return (f'The worker PC at {place} did not answer. Check the address, that the PC is on, '
                    'and that Windows Firewall allows RGB MoCap there.')
        if isinstance(error, (ConnectionError, http.client.HTTPException)):
            return f'The connection to the worker PC at {place} was closed. Check that RGB MoCap is still open there with Backend Mode on.'
        return f'Connection to the worker PC at {place} failed: {error}'

    def _send(self, path, meta, body, digest, connection):
        self.counter += 1  # Also for a repeated request: each signature is used once.
        meta = json.dumps(meta, ensure_ascii=True)
        headers = {'X-Mocap-Meta': meta, 'X-Mocap-Body': digest, 'Content-Type': 'application/octet-stream'}
        if self.secret is not None:
            headers.update({'X-Mocap-Session': self.session, 'X-Mocap-Count': str(self.counter),
                            'X-Mocap-Sign': sign(self.secret, self.counter, path, meta, digest)})
        if not isinstance(body, bytes):
            headers['Content-Length'] = str(os.fstat(body.fileno()).st_size)
        connection.request('POST', path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            try:
                message = json.loads(response.read(MAX_JSON).decode('utf-8'))['error']
            except (ValueError, KeyError, TypeError):
                message = f'Unexpected answer ({response.status}). Is another program using port {self.port}?'
            raise RemoteError(str(message))
        return response

    @contextmanager
    def network(self):
        """Turn connection problems into Disconnected, and drop the broken socket."""
        try:
            yield
        except (OSError, http.client.HTTPException) as error:
            self.close()
            if is_network_error(error):
                raise Disconnected(self.describe(error), isinstance(error, ConnectionRefusedError)) from error
            raise
        except RemoteError:
            self.close()
            raise

    def attempt(self, work):
        """Run work, and again after a lost connection."""
        if self.report is None:
            return work()
        patience = Patience(self.report)
        while True:
            try:
                if patience.lost is not None:
                    self.open(self.name)
                result = work()
                patience.connected()
                return result
            except Disconnected as error:
                patience.wait(error)

    def open(self, name):
        """Connect and prove that both PCs use the same key."""
        self.close()
        self.name, self.session, self.secret = name, None, None
        nonce = secrets.token_hex(16)
        value = self.ask('/session', dict(protocol=PROTOCOL, nonce=nonce, name=name))
        try:
            proof, server = value['proof'], value['nonce']
            valid = hmac.compare_digest(proof, sign(self.key, 'server', nonce, server))
        except (KeyError, TypeError):
            raise RemoteError(f'Another program answered at {self.address}:{self.port}.') from None
        if not valid:
            raise RemoteError('The key does not match the one shown in Backend Mode on the worker PC.')
        self.session, self.secret = value['session'], session_key(self.key, nonce, server)
        return self

    def call(self, path, value):
        return self.attempt(lambda: self.ask(path, value))

    def ask(self, path, value):
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        with self.network():
            response = self.request(path, {}, body, hashlib.sha256(body).hexdigest())
            data = response.read(MAX_JSON + 1)
        if len(data) > MAX_JSON:
            raise RemoteError('The worker sent too much data.')
        try:
            return json.loads(data.decode('utf-8'))
        except ValueError:
            if response.length:
                raise Disconnected('The connection to the worker PC was closed.') from None
            raise RemoteError(f'Another program answered at {self.address}:{self.port}.') from None

    def request(self, path, meta, body, digest):
        """Send one request. Use it and read its answer inside network()."""
        if self.connection is None:
            self.connection = http.client.HTTPConnection(self.address, self.port, timeout=self.timeout)
        return self._send(path, meta, body, digest, self.connection)

    def stream(self, path, value):
        """Yield one JSON object per line from a long-running request."""
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        connection = http.client.HTTPConnection(self.address, self.port, timeout=STREAM_TIMEOUT)
        try:
            with self.network():
                response = self._send(path, {}, body, hashlib.sha256(body).hexdigest(), connection)
            while True:
                with self.network():
                    line = response.readline(MAX_JSON)
                if not line.endswith(b'\n'):
                    return  # The last line can be cut off. It is sent again after reconnecting.
                yield json.loads(line.decode('utf-8'))
        finally:
            connection.close()

    def run(self, request):
        """Yield a job's output. After a lost connection, continue where it stopped."""
        patience = Patience(self.report)
        after, started = 0, False
        while True:
            try:
                if patience.lost is not None:
                    self.open(self.name)
                    self.close()
                for item in self.stream('/run', {**request, 'after': after, 'started': started}):
                    patience.connected()
                    after = item.pop('n', after - 1) + 1
                    started = started or 'start' in item
                    yield item
                    if 'exit' in item or 'error' in item:
                        return
                raise Disconnected('The connection to the worker PC was closed.')
            except Disconnected as error:
                patience.wait(error)

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None
