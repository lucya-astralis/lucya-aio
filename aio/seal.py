# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright © 2026 lucya.systems — https://lucya.systems
"""Encrypted archives (LUCYA_BACKUP_PASSWORD). A backup holds the keys of
every tool, and it often lies on another machine.

A file is a header (magic, salt, nonce prefix) and then chunks of 1 MiB,
each sealed with AES-256-GCM. The key comes from the password with scrypt.
Every nonce holds the chunk's number and whether it is the last one, and
the header and the tool's name are authenticated with it: chunks cannot be
moved, left out or cut off, and one tool's archive is not taken for
another's.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"LUCYABK1"
SALT, PREFIX, TAG = 16, 7, 16
HEAD = len(MAGIC) + SALT + PREFIX
CHUNK = 1024 * 1024
PASSWORD_MIN = 12


class SealError(RuntimeError):
    pass


def _key(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


def _nonce(prefix: bytes, n: int, last: bool) -> bytes:
    return prefix + n.to_bytes(4, "big") + bytes([last])


class Sealer:
    """Write plain bytes, sealed ones go to `out`. Without finish() the file
    has no last chunk, and opening it fails."""

    def __init__(self, out, password: str, name: str):
        salt, self._prefix = os.urandom(SALT), os.urandom(PREFIX)
        head = MAGIC + salt + self._prefix
        self._out, self._aead, self._aad = out, AESGCM(_key(password, salt)), head + name.encode()
        self._buf, self._n = bytearray(), 0
        out.write(head)

    def _put(self, data: bytes, last: bool) -> None:
        self._out.write(self._aead.encrypt(_nonce(self._prefix, self._n, last), data, self._aad))
        self._n += 1

    def write(self, data: bytes) -> None:
        self._buf.extend(data)
        while len(self._buf) > CHUNK:            # one stays back: it may be the last
            self._put(bytes(self._buf[:CHUNK]), False)
            del self._buf[:CHUNK]

    def finish(self) -> None:
        self._put(bytes(self._buf), True)
        self._buf.clear()


def plain_size(path: Path) -> int:
    body = path.stat().st_size - HEAD
    chunks = -(-body // (CHUNK + TAG))
    if body < TAG:
        raise SealError("Die Sicherung ist abgeschnitten.")
    return body - chunks * TAG


def opened(path: Path, password: str, name: str) -> Iterator[bytes]:
    """The plain bytes, chunk by chunk, each one checked before it comes."""
    with open(path, "rb") as f:
        head = f.read(HEAD)
        if len(head) != HEAD or not head.startswith(MAGIC):
            raise SealError("Das ist keine verschlüsselte Sicherung.")
        salt, prefix = head[len(MAGIC):-PREFIX], head[-PREFIX:]
        aead, aad = AESGCM(_key(password, salt)), head + name.encode()
        n, chunk = 0, f.read(CHUNK + TAG)
        while True:
            following = f.read(CHUNK + TAG)
            try:
                yield aead.decrypt(_nonce(prefix, n, not following), chunk, aad)
            except (InvalidTag, ValueError):
                raise SealError("Die Sicherung lässt sich nicht entschlüsseln: Das Passwort passt nicht, "
                                "oder die Datei ist beschädigt." if n == 0 else "Die Sicherung ist beschädigt.") from None
            if not following:
                return
            n, chunk = n + 1, following


def check(path: Path, password: str, name: str, whole: bool = True) -> None:
    """Raises SealError unless the password fits and (whole) nothing is damaged."""
    if not password:
        raise SealError("Diese Sicherung ist verschlüsselt: Der Helfer braucht dafür LUCYA_BACKUP_PASSWORD.")
    for _ in opened(path, password, name):
        if not whole:
            return
