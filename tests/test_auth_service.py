"""
Unit tests for app/api/auth/service.py — the pure (no-DB) half.

Covers the security-critical primitives that don't touch Postgres:
password hashing, constant-shape token hashing, and verification-code
generation. The DB-backed lifecycle (sessions, signup, reset tokens) is
exercised separately in test_auth_db.py.

No database required — these run in the fast CI `tests` job.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from app.api.auth.service import (
    _BCRYPT_MAX_BYTES,
    _hash_token,
    generate_verification_code,
    hash_password,
    verify_password,
)


class TestPasswordHashing:
    def test_hash_then_verify_round_trips(self):
        h = hash_password("correct horse battery staple")
        assert verify_password("correct horse battery staple", h) is True

    def test_wrong_password_is_rejected(self):
        h = hash_password("the-real-password")
        assert verify_password("not-the-password", h) is False

    def test_hash_is_not_plaintext(self):
        # The stored hash must never contain the password verbatim.
        pw = "super-secret-123"
        assert pw not in hash_password(pw)

    def test_salt_makes_each_hash_unique(self):
        # bcrypt salts every hash — same password hashed twice must differ,
        # yet both must verify. Guards against an accidental switch to an
        # unsalted digest.
        pw = "same-password"
        h1, h2 = hash_password(pw), hash_password(pw)
        assert h1 != h2
        assert verify_password(pw, h1) and verify_password(pw, h2)

    def test_unicode_password_round_trips(self):
        pw = "mΩt-de-passé-🔐-عربي"
        assert verify_password(pw, hash_password(pw)) is True

    def test_password_at_byte_limit_is_allowed(self):
        pw = "a" * _BCRYPT_MAX_BYTES  # 72 ASCII bytes — exactly the limit
        assert verify_password(pw, hash_password(pw)) is True

    def test_password_over_byte_limit_is_rejected_on_hash(self):
        # bcrypt silently truncates past 72 bytes (a real collision footgun);
        # the service rejects explicitly instead.
        with pytest.raises(ValueError):
            hash_password("a" * (_BCRYPT_MAX_BYTES + 1))

    def test_over_limit_password_never_verifies(self):
        # Even against a hash of the truncated prefix, an over-limit candidate
        # must not authenticate.
        h = hash_password("a" * _BCRYPT_MAX_BYTES)
        assert verify_password("a" * (_BCRYPT_MAX_BYTES + 1), h) is False

    def test_malformed_hash_returns_false_not_error(self):
        # A corrupt stored hash must read as "wrong password", never a 500.
        assert verify_password("anything", "not-a-bcrypt-hash") is False


class TestTokenHashing:
    def test_hash_is_deterministic(self):
        # Session lookup depends on hashing the cookie token to the same
        # digest every time — otherwise no session would ever resolve.
        assert _hash_token("abc123") == _hash_token("abc123")

    def test_distinct_tokens_hash_distinctly(self):
        assert _hash_token("token-a") != _hash_token("token-b")

    def test_hash_is_sha256_hex(self):
        # 64 lowercase hex chars = SHA-256. The raw token must not survive
        # into the digest (DB-leak protection).
        digest = _hash_token("a-raw-session-token")
        assert len(digest) == 64
        assert all(c in "0123456789abcdef" for c in digest)


class TestVerificationCode:
    def test_code_is_six_digits(self):
        for _ in range(200):
            code = generate_verification_code()
            assert len(code) == 6
            assert code.isdigit()

    def test_low_values_keep_leading_zeros(self):
        # randbelow can return small ints; the format must zero-pad so the
        # user always types exactly six characters.
        # Sampling many codes, at least the format invariant must always hold.
        assert all(len(generate_verification_code()) == 6 for _ in range(500))

    def test_codes_vary(self):
        # Not a randomness proof — just a smoke check that we're not emitting
        # a constant. 50 draws colliding to one value is astronomically
        # unlikely for a uniform 0..999999.
        codes = {generate_verification_code() for _ in range(50)}
        assert len(codes) > 1
