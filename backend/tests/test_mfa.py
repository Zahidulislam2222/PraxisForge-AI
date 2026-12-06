"""TOTP against the RFC 6238 SHA-1 test vectors, replay refusal and secret sealing."""

import base64
import os

import pytest
from cryptography.exceptions import InvalidTag
from helpers import check

from praxis import mfa

RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize(("seconds", "expected"), [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (2000000000, "279037")])
def test_rfc6238_vectors(seconds, expected):
    check(mfa.code_at(RFC_SECRET, seconds // mfa.STEP_SECONDS) == expected, f"RFC vector at {seconds}")


def test_drift_window_and_replay_refusal():
    now = 1234567890.0
    step = mfa.current_step(now)
    previous = mfa.code_at(RFC_SECRET, step - 1)
    check(mfa.matching_step(RFC_SECRET, previous, None, now) == step - 1, "one step of clock drift accepted")
    check(mfa.matching_step(RFC_SECRET, previous, step - 1, now) is None, "a used step is never accepted again")
    check(mfa.matching_step(RFC_SECRET, mfa.code_at(RFC_SECRET, step - 2), None, now) is None, "older codes refused")
    check(mfa.matching_step(RFC_SECRET, "12345a", None, now) is None, "non-digit codes refused")


def test_secret_is_sealed_and_bound_to_the_key():
    key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    other = base64.urlsafe_b64encode(os.urandom(32)).decode()
    secret = mfa.new_secret()
    sealed = mfa.encrypt(secret, key)
    check(secret not in sealed, "stored form does not contain the secret")
    check(sealed.startswith(mfa.key_id(key) + "."), "stored form names the sealing key")
    check(mfa.decrypt(sealed, [key]) == secret, "round trip with the right key")
    with pytest.raises(mfa.KeyUnavailable):
        mfa.decrypt(sealed, [other])
    with pytest.raises(mfa.KeyUnavailable):
        mfa.decrypt(sealed.split(".", 1)[1], [key])
    with pytest.raises(ValueError):
        mfa.encrypt(secret, base64.urlsafe_b64encode(b"short").decode())


def test_rotation_opens_secrets_sealed_under_the_previous_key():
    old = base64.urlsafe_b64encode(os.urandom(32)).decode()
    new = base64.urlsafe_b64encode(os.urandom(32)).decode()
    secret = mfa.new_secret()
    sealed = mfa.encrypt(secret, old)
    check(mfa.decrypt(sealed, [new, old]) == secret, "previous key still opens its secrets")
    with pytest.raises(mfa.KeyUnavailable):
        mfa.decrypt(sealed, [new, ""])


def test_tampered_secret_is_rejected():
    key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    kid, body = mfa.encrypt(mfa.new_secret(), key).split(".", 1)
    raw = bytearray(base64.urlsafe_b64decode(body))
    raw[-1] ^= 1
    with pytest.raises(InvalidTag):
        mfa.decrypt(kid + "." + base64.urlsafe_b64encode(bytes(raw)).decode(), [key])


def test_recovery_codes_are_unique_and_hashed():
    codes = mfa.recovery_codes()
    check(len(set(codes)) == mfa.RECOVERY_CODE_COUNT, "codes are unique")
    check(all(len(code) == mfa.RECOVERY_CODE_BYTES * 2 for code in codes), "80-bit codes")
    check(mfa.code_hash(" " + codes[0].upper() + " ") == mfa.code_hash(codes[0]), "hash ignores case and spaces")


def test_provisioning_uri_encodes_issuer_and_account():
    uri = mfa.provisioning_uri("ABC", "owner@example.test", "PraxisForge AI")
    check(uri.startswith("otpauth://totp/PraxisForge%20AI%3Aowner%40example.test?secret=ABC"), uri)
