"""One worker PC's address, port and key in a password-protected file.

Windows encrypts it (AES-256-GCM), so a wrong password or a changed file is always
noticed. The password is random and is never written into the file.
"""
import base64
import ctypes
import hashlib
import json
import secrets
from ctypes import wintypes
from pathlib import Path

from . import settings

FORMAT = 'RGB MoCap worker'
SUFFIX = '.rgbremote'
FILTER = f'RGB MoCap worker (*{SUFFIX})'
LIMIT = 16 * 1024
WRONG = 'The password is wrong, or the file is damaged.'
NOT_A_FILE = 'This is not an RGB MoCap worker file.'


class _Mode(ctypes.Structure):
    """BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO"""
    _fields_ = [('cbSize', wintypes.ULONG), ('dwInfoVersion', wintypes.ULONG),
                ('pbNonce', ctypes.c_void_p), ('cbNonce', wintypes.ULONG),
                ('pbAuthData', ctypes.c_void_p), ('cbAuthData', wintypes.ULONG),
                ('pbTag', ctypes.c_void_p), ('cbTag', wintypes.ULONG),
                ('pbMacContext', ctypes.c_void_p), ('cbMacContext', wintypes.ULONG),
                ('cbAAD', wintypes.ULONG), ('cbData', ctypes.c_ulonglong), ('dwFlags', wintypes.ULONG)]


def _aes_gcm(key, nonce, data, header, tag=None):
    """Encrypt and return (data, tag), or decrypt with a tag. ValueError if the tag is wrong."""
    library = ctypes.WinDLL('bcrypt')
    pointer, size = ctypes.c_void_p, wintypes.ULONG

    def call(name, types, *arguments):
        function = getattr(library, name)
        function.argtypes, function.restype = types, ctypes.c_ulong
        status = function(*arguments)
        if status == 0xC000A002:  # STATUS_AUTH_TAG_MISMATCH
            raise ValueError(WRONG)
        if status:
            raise OSError(f'Windows encryption failed ({name}, 0x{status:08X}).')

    algorithm, handle = pointer(), pointer()
    call('BCryptOpenAlgorithmProvider', [ctypes.POINTER(pointer), wintypes.LPCWSTR, wintypes.LPCWSTR, size],
         ctypes.byref(algorithm), 'AES', None, 0)
    try:
        mode = ctypes.create_unicode_buffer('ChainingModeGCM')
        call('BCryptSetProperty', [pointer, wintypes.LPCWSTR, pointer, size, size],
             algorithm, 'ChainingMode', mode, ctypes.sizeof(mode), 0)
        call('BCryptGenerateSymmetricKey', [pointer, ctypes.POINTER(pointer), pointer, size, pointer, size, size],
             algorithm, ctypes.byref(handle), None, 0, key, len(key), 0)
        # Keep these buffers in variables: the structure holds only their addresses.
        nonce_buffer, header_buffer = ctypes.create_string_buffer(nonce, len(nonce)), ctypes.create_string_buffer(header, len(header))
        tag_buffer = ctypes.create_string_buffer(tag or bytes(16), 16)
        info = _Mode(cbSize=ctypes.sizeof(_Mode), dwInfoVersion=1,
                     pbNonce=ctypes.addressof(nonce_buffer), cbNonce=len(nonce),
                     pbAuthData=ctypes.addressof(header_buffer), cbAuthData=len(header),
                     pbTag=ctypes.addressof(tag_buffer), cbTag=16)
        output, written = ctypes.create_string_buffer(len(data)), size()
        call('BCryptEncrypt' if tag is None else 'BCryptDecrypt',
             [pointer, pointer, size, pointer, pointer, size, pointer, size, ctypes.POINTER(size), size],
             handle, data, len(data), ctypes.byref(info), None, 0, output, len(data), ctypes.byref(written), 0)
        return (output.raw, tag_buffer.raw) if tag is None else output.raw
    finally:
        if handle:
            call('BCryptDestroyKey', [pointer], handle)
        call('BCryptCloseAlgorithmProvider', [pointer, size], algorithm, 0)


def new_password():
    return settings.new_key()[:14]  # 60 random bits, slowed down further by scrypt.


def _key(password, salt):
    password = settings.clean_key(password).replace('-', '')
    return hashlib.scrypt(password.encode('utf-8'), salt=salt, n=2 ** 15, r=8, p=1, maxmem=2 ** 26, dklen=32)


def _header(version):
    return f'{FORMAT} {version}'.encode('utf-8')


def pack(worker, password):
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    text = json.dumps({name: worker[name] for name in ('address', 'port', 'key', 'name')}).encode('utf-8')
    data, tag = _aes_gcm(_key(password, salt), nonce, text, _header(1))
    encode = lambda value: base64.b64encode(value).decode('ascii')
    return json.dumps(dict(format=FORMAT, version=1, salt=encode(salt), nonce=encode(nonce), tag=encode(tag),
                           data=encode(data)), indent=2).encode('ascii')


def read(path):
    """Check the file before asking for its password."""
    with open(path, 'rb') as stream:
        content = stream.read(LIMIT + 1)
    try:
        value = json.loads(content) if len(content) <= LIMIT else None
        if not isinstance(value, dict) or value.get('format') != FORMAT:
            raise ValueError
        if value.get('version') != 1:
            raise RuntimeError
        parts = {name: base64.b64decode(value[name], validate=True) for name in ('salt', 'nonce', 'tag', 'data')}
        if [len(parts[name]) for name in ('salt', 'nonce', 'tag')] != [16, 12, 16] or not parts['data']:
            raise ValueError
        return parts
    except RuntimeError:
        raise ValueError('A newer RGB MoCap made this file. Update RGB MoCap on this PC first.') from None
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError(NOT_A_FILE) from None


def unpack(parts, password):
    text = _aes_gcm(_key(password, parts['salt']), parts['nonce'], parts['data'], _header(1), parts['tag'])
    try:
        worker = settings.clean_worker(json.loads(text))
    except ValueError:
        worker = None
    if worker is None or not worker['key']:
        raise ValueError(NOT_A_FILE)
    return worker


def save(path, worker, password):
    path = Path(path)
    if path.suffix.lower() != SUFFIX:
        path = path.with_name(path.name + SUFFIX)
    path.write_bytes(pack(worker, password))
    return path
