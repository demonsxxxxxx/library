"""Authenticated password envelopes for a single approved SMB account."""
from __future__ import annotations

import ctypes as ct
import json
import os
import stat
import sys
from functools import cache
from pathlib import Path


class GrantUnavailable(Exception):
    """A protected key, envelope or crypto operation could not be verified."""


@cache
def _openssl():
    # Use the runtime's OpenSSL 3 EVP interface. Secrets never cross a CLI boundary.
    name = "libcrypto.so.3"
    if sys.platform == "win32":  # Offline tests with the CPython distribution.
        name = str(Path(sys.base_prefix) / "DLLs" / "libcrypto-3-x64.dll")
    elif sys.platform == "darwin":  # Offline tests; the SMB broker is Linux-only.
        name = "libcrypto.3.dylib"
    lib = ct.CDLL(name)
    ptr, integer = ct.c_void_p, ct.c_int
    signatures = {
        "EVP_aes_256_gcm": (ptr, []),
        "EVP_CIPHER_CTX_new": (ptr, []),
        "EVP_CIPHER_CTX_free": (None, [ptr]),
        "EVP_CipherInit_ex": (integer, [ptr, ptr, ptr, ptr, ptr, integer]),
        "EVP_CipherUpdate": (integer, [ptr, ptr, ct.POINTER(integer), ptr, integer]),
        "EVP_CIPHER_CTX_ctrl": (integer, [ptr, integer, integer, ptr]),
        "EVP_CipherFinal_ex": (integer, [ptr, ptr, ct.POINTER(integer)]),
    }
    for symbol, (result, args) in signatures.items():
        fn = getattr(lib, symbol)
        fn.restype, fn.argtypes = result, args
    return lib


def _gcm(key: bytes, nonce: bytes, aad: bytes, data: bytes, tag: bytes | None = None) -> bytes:
    """AES-256-GCM, default 96-bit IV and full 128-bit authentication tag."""
    if len(key) != 32 or len(nonce) != 12 or (tag is not None and len(tag) != 16):
        raise GrantUnavailable
    try:
        lib = _openssl()
    except (OSError, AttributeError):
        raise GrantUnavailable from None
    get_tag, set_tag = 0x10, 0x11  # EVP_CTRL_AEAD_GET_TAG / SET_TAG
    buf = ct.create_string_buffer(len(data) + 16)
    size = ct.c_int()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise GrantUnavailable
    try:
        if (
            lib.EVP_CipherInit_ex(ctx, lib.EVP_aes_256_gcm(), None, key, nonce, int(tag is None)) != 1
            or lib.EVP_CipherUpdate(ctx, None, ct.byref(size), aad, len(aad)) != 1
            or lib.EVP_CipherUpdate(ctx, buf, ct.byref(size), data, len(data)) != 1
            or size.value != len(data)
        ):
            raise GrantUnavailable
        end = ct.byref(buf, len(data))
        if tag is not None and lib.EVP_CIPHER_CTX_ctrl(ctx, set_tag, 16, tag) != 1:
            raise GrantUnavailable
        # Do not release plaintext before authentication succeeds.
        if lib.EVP_CipherFinal_ex(ctx, end, ct.byref(size)) != 1 or size.value != 0:
            raise GrantUnavailable
        if tag is None:
            if lib.EVP_CIPHER_CTX_ctrl(ctx, get_tag, 16, end) != 1:
                raise GrantUnavailable
            return buf.raw
        return buf.raw[:len(data)]
    finally:
        ct.memset(buf, 0, len(buf))
        lib.EVP_CIPHER_CTX_free(ctx)


class OwnerGrant:
    def __init__(self, key_path: Path, home: Path, source: str, origin: str, account: str):
        self._path = key_path
        self._home = home
        self.account = account
        self._aad = json.dumps(["library.share.v1", source, origin, account]).encode("ascii")

    def _key(self) -> bytes:
        try:
            if (
                not self.account or not self._path.is_absolute() or self._path.is_symlink()
                or self._path.resolve(strict=True).is_relative_to(self._home.resolve())
            ):
                raise GrantUnavailable
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            flags |= getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(self._path, flags), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise GrantUnavailable
                if os.name == "posix" and (info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o077):
                    raise GrantUnavailable
                key = stream.read(33)
                if len(key) != 32:
                    raise GrantUnavailable
                return key
        except (OSError, ValueError, RuntimeError):
            raise GrantUnavailable from None

    def seal(self, password: str) -> bytes:
        nonce = os.urandom(12)
        return nonce + _gcm(self._key(), nonce, self._aad, password.encode("utf-8"))

    def open(self, envelope: bytes) -> str:
        if not isinstance(envelope, bytes) or not 28 < len(envelope) <= 28 + 512 * 4:
            raise GrantUnavailable
        return _gcm(self._key(), envelope[:12], self._aad, envelope[12:-16], envelope[-16:]).decode("utf-8")
