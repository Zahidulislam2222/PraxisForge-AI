"""Time-based one-time passwords (RFC 6238, SHA-1, 6 digits, 30 s) and recovery codes.

The shared secret is encrypted with AES-GCM under the configured MFA key before it is stored;
recovery codes are stored only as hashes and each works once. A code is accepted for the
current step or one step either side, and never twice (the last used step is recorded).
"""

import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
from urllib.parse import quote

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# RFC 6238 / RFC 4226 protocol constants (authenticator apps assume these defaults).
STEP_SECONDS = 30
DIGITS = 6
DRIFT_STEPS = 1
SECRET_BYTES = 20
NONCE_BYTES = 12
RECOVERY_CODE_COUNT = 10
# 80 random bits each, so an unsalted SHA-256 hash cannot be brute-forced offline.
RECOVERY_CODE_BYTES = 10
ASSOCIATED_DATA = b"praxis-mfa-v1"
KEY_ID_CHARS = 8


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode().rstrip("=")


def _key(material: str) -> bytes:
    key = base64.urlsafe_b64decode(material.encode())
    if len(key) != 32:
        raise ValueError("MFA key must be 32 bytes, URL-safe base64")
    return key


class KeyUnavailable(Exception):
    """The stored secret was sealed under a key that is not configured any more."""


def key_id(key_material: str) -> str:
    # A short public fingerprint, so a stored secret names the key that sealed it.
    return hashlib.sha256(_key(key_material)).hexdigest()[:KEY_ID_CHARS]


def encrypt(secret: str, key_material: str) -> str:
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(_key(key_material)).encrypt(nonce, secret.encode(), ASSOCIATED_DATA)
    return key_id(key_material) + "." + base64.urlsafe_b64encode(nonce + sealed).decode()


def decrypt(stored: str, keys: list[str]) -> str:
    """Open a sealed secret with whichever configured key sealed it (current first, then previous)."""
    kid, separator, body = stored.partition(".")
    if not separator:
        raise KeyUnavailable("Stored secret has no key identifier")
    for material in keys:
        if material and key_id(material) == kid:
            raw = base64.urlsafe_b64decode(body.encode())
            return AESGCM(_key(material)).decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], ASSOCIATED_DATA).decode()
    raise KeyUnavailable("No configured key matches the stored secret")


def code_at(secret: str, step: int) -> str:
    padded = secret + "=" * (-len(secret) % 8)
    digest = hmac.new(base64.b32decode(padded), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def matching_step(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """Return the accepted step, or None. Steps at or before the last used one are refused."""
    if not (len(code) == DIGITS and code.isdigit()):
        return None
    step = current_step(now)
    for candidate in range(step - DRIFT_STEPS, step + DRIFT_STEPS + 1):
        if last_step is not None and candidate <= last_step:
            continue
        if hmac.compare_digest(code_at(secret, candidate), code):
            return candidate
    return None


def provisioning_uri(secret: str, account: str, issuer: str) -> str:
    label = quote(f"{issuer}:{account}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&digits={DIGITS}&period={STEP_SECONDS}"


def recovery_codes() -> list[str]:
    return [secrets.token_hex(RECOVERY_CODE_BYTES) for _ in range(RECOVERY_CODE_COUNT)]


def code_hash(code: str) -> str:
    return hashlib.sha256(code.strip().lower().encode()).hexdigest()
