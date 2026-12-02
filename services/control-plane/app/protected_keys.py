"""CurrentUser Windows DPAPI persistence. Plaintext keys never leave this process."""
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import secrets


class KeyStorageError(RuntimeError):
    pass


def dpapi(data, purpose, *, decrypt=False):
    if os.name != 'nt':
        raise KeyStorageError('Windows CurrentUser DPAPI is required')
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    def blob(value):
        buffer = ctypes.create_string_buffer(value)
        return Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer
    source, source_buffer = blob(data)
    entropy, entropy_buffer = blob(('fde-supervisor-v1:' + purpose).encode())
    result = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        call = crypt.CryptUnprotectData
        call.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        ok = call(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 1, ctypes.byref(result))
    else:
        call = crypt.CryptProtectData
        call.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.POINTER(Blob),
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        ok = call(ctypes.byref(source), 'FDE supervisor ' + purpose, ctypes.byref(entropy),
                  None, None, 1, ctypes.byref(result))
    call.restype = wintypes.BOOL
    if not ok:
        raise KeyStorageError('DPAPI operation failed')
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def load_key(path, purpose):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size < 16384:
        raise KeyStorageError('protected key file is missing or invalid')
    key = dpapi(path.read_bytes(), purpose, decrypt=True)
    if len(key) != 32:
        raise KeyStorageError('protected key length mismatch')
    return key


def provision_keys(root, purposes=('signing', 'control')):
    root = Path(root).resolve(strict=True)
    result = {}
    if not purposes or any(p not in ('signing', 'control', 'bridge') for p in purposes):
        raise ValueError('unknown protected key purpose')
    for purpose in purposes:
        path = root / (purpose + '.dpapi')
        if not path.exists():
            protected = dpapi(secrets.token_bytes(32), purpose)
            with path.open('xb') as stream:
                stream.write(protected)
                stream.flush()
                os.fsync(stream.fileno())
        key = load_key(path, purpose)
        result[purpose + '_id'] = hashlib.sha256(key).hexdigest()[:16]
    return result
