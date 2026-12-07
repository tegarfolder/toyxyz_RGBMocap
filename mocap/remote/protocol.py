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

PROTOCOL = 1
MAX_JSON = 32 * 1024 ** 2
CHUNK = 1024 * 1024
TIMEOUT = 30  # The worker writes at least every HEARTBEAT seconds while a job runs.
HEARTBEAT = 2


class RemoteError(RuntimeError):
    """A message that can be shown to the user as it is."""


def sign(key, *parts):
    text = '\n'.join(map(str, parts))
    return hmac.new(key if isinstance(key, bytes) else key.encode('utf-8'), text.encode('utf-8'), hashlib.sha256).hexdigest()


def session_key(key, client, server):
    return bytes.fromhex(sign(key, 'session', client, server))


def file_digest(path):
    from ..storage import sha256
    return sha256(path)


class Client:
    """One relay's connection. Requests are sequential; a running job has its own socket."""

    def __init__(self, address, port, key, timeout=TIMEOUT):
        self.address, self.port, self.key, self.timeout = address, port, key, timeout
        self.session = self.secret = None
        self.counter = 0
        self.connection = None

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
        self.counter += 1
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

    def open(self, name):
        """Connect and prove that both PCs use the same key."""
        nonce = secrets.token_hex(16)
        value = self.call('/session', dict(protocol=PROTOCOL, nonce=nonce, name=name))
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
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        response = self.request(path, {}, body, hashlib.sha256(body).hexdigest())
        data = response.read(MAX_JSON + 1)
        if len(data) > MAX_JSON:
            raise RemoteError('The worker sent too much data.')
        try:
            return json.loads(data.decode('utf-8'))
        except ValueError:
            raise RemoteError(f'Another program answered at {self.address}:{self.port}.') from None

    def request(self, path, meta, body, digest):
        try:
            if self.connection is None:
                self.connection = http.client.HTTPConnection(self.address, self.port, timeout=self.timeout)
            return self._send(path, meta, body, digest, self.connection)
        except (OSError, http.client.HTTPException) as error:
            self.close()
            raise RemoteError(self.describe(error)) from error
        except RemoteError:
            self.close()
            raise

    def stream(self, path, value):
        """Yield one JSON object per line from a long-running request."""
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        connection = http.client.HTTPConnection(self.address, self.port, timeout=self.timeout)
        try:
            response = self._send(path, {}, body, hashlib.sha256(body).hexdigest(), connection)
            while True:
                line = response.readline(MAX_JSON)
                if not line:
                    return
                yield json.loads(line.decode('utf-8'))
        except (OSError, http.client.HTTPException) as error:
            raise RemoteError(self.describe(error) + ' Run the step again to continue.') from error
        finally:
            connection.close()

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None
