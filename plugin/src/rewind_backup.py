"""Portable encrypted backup; no file, network, or Android UI operations."""
from __future__ import annotations

import hashlib
import json
import os
import struct

from .rewind_core import MAX_RECORDS, validate_row

LEGACY_MAGIC = b"REWIND\x00\x01"
MAGIC = b"REWIND\x00\x02"
QA_MAGIC = b"RWDQA\x00\x00\x02"
VERSION = 2
ITERATIONS = 600_000
MAX_PLAINTEXT = 32 * 1024 * 1024
HEADER = struct.Struct(">8sBII16s12s")
TAG_SIZE = 16
MAX_BACKUP = HEADER.size + MAX_PLAINTEXT + TAG_SIZE


class BackupError(ValueError):
    """Error messages are fixed codes, never backup data or passwords."""


def _key(password, salt):
    if type(password) is not str:
        raise BackupError("invalid_password")
    try:
        data = password.encode("utf-8")
    except UnicodeError:
        raise BackupError("invalid_password") from None
    if not 8 <= len(data) <= 1024:
        raise BackupError("invalid_password")
    return hashlib.pbkdf2_hmac("sha256", data, salt, ITERATIONS, dklen=32)


def _validated(rows):
    if type(rows) is not list or len(rows) > MAX_RECORDS:
        raise BackupError("invalid_rows")
    for row in rows:
        try:
            validate_row(row)
        except (ValueError,TypeError,UnicodeError,OverflowError):
            raise BackupError("invalid_row") from None


def _object(pairs):
    result = {}
    for key,value in pairs:
        if key in result:
            raise BackupError("duplicate_key")
        result[key] = value
    return result


def _invalid_constant(_):
    raise BackupError("invalid_json")


def encode(rows, password, crypto_backend, *, qa=False):
    _validated(rows)
    body = bytearray(b"[")
    for i,row in enumerate(rows):
        try:
            part = json.dumps(row,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(",",":")).encode("utf-8")
        except (TypeError,ValueError,UnicodeError):
            raise BackupError("invalid_row") from None
        if len(body) + len(part) + 2 > MAX_PLAINTEXT:
            raise BackupError("backup_size")
        if i:
            body.extend(b",")
        body.extend(part)
    body.extend(b"]")
    salt,nonce = os.urandom(16),os.urandom(12)
    header = HEADER.pack(QA_MAGIC if qa else MAGIC,VERSION,ITERATIONS,len(body)+TAG_SIZE,salt,nonce)
    key = _key(password,salt)
    try:
        ciphertext = crypto_backend.encrypt(key,nonce,bytes(body),header)
    except Exception:
        raise BackupError("encryption_failed") from None
    finally:
        # Best effort for mutable memory only; Python/backend copies may persist.
        body[:] = b"\x00" * len(body)
    if type(ciphertext) is not bytes or len(ciphertext) != HEADER.unpack(header)[3]:
        raise BackupError("invalid_ciphertext")
    return header + ciphertext


def decode(blob, password, crypto_backend, *, qa=False):
    if type(blob) is not bytes or not HEADER.size+TAG_SIZE <= len(blob) <= MAX_BACKUP:
        raise BackupError("backup_size")
    try:
        magic,version,iterations,size,salt,nonce = HEADER.unpack_from(blob)
    except struct.error:
        raise BackupError("invalid_header") from None
    if magic == LEGACY_MAGIC and version == 1:
        # v1 did not authenticate a build domain. Never silently mix QA and
        # normal data. Preserve the source file for explicit future migration.
        raise BackupError("legacy_backup_ambiguous")
    if magic in (MAGIC,QA_MAGIC) and magic != (QA_MAGIC if qa else MAGIC):
        raise BackupError("backup_build_mismatch")
    if magic != (QA_MAGIC if qa else MAGIC) or version != VERSION or iterations != ITERATIONS:
        raise BackupError("unsupported_format")
    if size != len(blob)-HEADER.size or not TAG_SIZE <= size <= MAX_PLAINTEXT+TAG_SIZE:
        raise BackupError("invalid_length")
    key = _key(password,salt)
    try:
        plaintext = crypto_backend.decrypt(key,nonce,blob[HEADER.size:],blob[:HEADER.size])
    except Exception:
        raise BackupError("authentication_failed") from None
    if type(plaintext) is not bytes or len(plaintext) != size-TAG_SIZE:
        raise BackupError("invalid_plaintext")
    try:
        rows = json.loads(plaintext.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_constant)
    except (ValueError,UnicodeError,RecursionError):
        raise BackupError("invalid_json") from None
    _validated(rows)
    return rows


class AndroidBackupCrypto:
    """JCA AES-GCM with portable password-derived key; no device-key export."""
    @staticmethod
    def _crypt(encrypt, key, nonce, data, aad):
        from java import jarray, jbyte
        from javax.crypto import Cipher
        from javax.crypto.spec import GCMParameterSpec, SecretKeySpec

        def signed(value):
            return jarray(jbyte)(value)

        cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE if encrypt else Cipher.DECRYPT_MODE,
                    SecretKeySpec(signed(key),"AES"),GCMParameterSpec(128,signed(nonce)))
        cipher.updateAAD(signed(aad))
        return bytes(cipher.doFinal(signed(data)))

    def encrypt(self,key,nonce,plaintext,aad):
        return self._crypt(True,key,nonce,plaintext,aad)

    def decrypt(self,key,nonce,ciphertext,aad):
        return self._crypt(False,key,nonce,ciphertext,aad)
