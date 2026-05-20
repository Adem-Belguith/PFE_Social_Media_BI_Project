"""
Integration tests for app/api/auth/service.py — the DB-backed half.

Exercises the real signup → verify → session → reset lifecycle against a
live PostgreSQL. Marked `db`: auto-skipped when no Postgres is reachable
(see tests/conftest.py), so these only truly run in the CI integration job
and on a dev box with the warehouse container up.

Every account is created under the reserved `@pytest.test` domain and torn
down by the db_conn fixture, so the suite is idempotent and re-runnable.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from app.api.auth import service

pytestmark = pytest.mark.db


# ─────────────────────────────────────────────────────────────────────────────
# User CRUD
# ─────────────────────────────────────────────────────────────────────────────
class TestUserCrud:
    def test_create_user_then_lookup(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "pw-123456")
        assert isinstance(uid, int)

        row = service.get_user_by_email(db_conn, unique_email)
        assert row is not None
        assert row["email"] == unique_email
        assert row["status"] == "pending"
        assert row["email_verified"] is False
        # The stored hash must verify the password and not be the plaintext.
        assert service.verify_password("pw-123456", row["password_hash"])

    def test_email_lookup_is_case_insensitive(self, db_conn, unique_email):
        service.create_user(db_conn, unique_email.upper(), "pw-123456")
        # Stored lower-cased; lookup with any casing resolves the same row.
        assert service.get_user_by_email(db_conn, unique_email.lower()) is not None

    def test_duplicate_email_raises(self, db_conn, unique_email):
        service.create_user(db_conn, unique_email, "pw-123456")
        with pytest.raises(ValueError):
            service.create_user(db_conn, unique_email, "another-pw")

    def test_get_unknown_email_returns_none(self, db_conn, unique_email):
        assert service.get_user_by_email(db_conn, unique_email) is None


# ─────────────────────────────────────────────────────────────────────────────
# Sessions
# ─────────────────────────────────────────────────────────────────────────────
class TestSessions:
    def test_create_then_lookup_resolves_user(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "pw-123456")
        token, _expires = service.create_session(db_conn, uid)

        current = service.lookup_session(db_conn, token)
        assert current is not None
        assert current.id == uid
        assert current.email == unique_email

    def test_unknown_token_resolves_to_none(self, db_conn):
        assert service.lookup_session(db_conn, "not-a-real-token") is None

    def test_deleted_session_no_longer_resolves(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "pw-123456")
        token, _ = service.create_session(db_conn, uid)
        service.delete_session(db_conn, token)
        assert service.lookup_session(db_conn, token) is None

    def test_expired_session_resolves_to_none(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "pw-123456")
        token, _ = service.create_session(db_conn, uid)
        # Force the session into the past — lookup_session filters on
        # expires_at > NOW(), so it must now read as invalid.
        cur = db_conn.cursor()
        cur.execute(
            "UPDATE auth.sessions SET expires_at = NOW() - INTERVAL '1 hour' "
            "WHERE token_hash = %s",
            (service._hash_token(token),),
        )
        db_conn.commit()
        cur.close()
        assert service.lookup_session(db_conn, token) is None


# ─────────────────────────────────────────────────────────────────────────────
# Pending signup → email verification → real user
# ─────────────────────────────────────────────────────────────────────────────
class TestPendingSignupFlow:
    def test_correct_code_creates_verified_user(self, db_conn, unique_email):
        pw_hash = service.hash_password("pw-123456")
        code = service.generate_verification_code()
        service.store_pending_signup(db_conn, unique_email, pw_hash, code)

        # Before verification, no real user row exists yet.
        assert service.get_user_by_email(db_conn, unique_email) is None

        ok, _reason = service.verify_pending_signup(db_conn, unique_email, code)
        assert ok is True

        user = service.get_user_by_email(db_conn, unique_email)
        assert user is not None
        assert user["email_verified"] is True
        assert user["status"] == "pending"  # still needs admin approval

    def test_wrong_code_does_not_create_user(self, db_conn, unique_email):
        pw_hash = service.hash_password("pw-123456")
        service.store_pending_signup(db_conn, unique_email, pw_hash, "111111")

        ok, reason = service.verify_pending_signup(db_conn, unique_email, "000000")
        assert ok is False
        assert "Incorrect" in reason
        assert service.get_user_by_email(db_conn, unique_email) is None

    def test_attempts_lock_out_after_five_wrong_codes(self, db_conn, unique_email):
        pw_hash = service.hash_password("pw-123456")
        service.store_pending_signup(db_conn, unique_email, pw_hash, "222222")
        # Five wrong attempts exhaust the cap (VERIFICATION_MAX_ATTEMPTS).
        for _ in range(service.VERIFICATION_MAX_ATTEMPTS):
            service.verify_pending_signup(db_conn, unique_email, "999999")
        ok, reason = service.verify_pending_signup(db_conn, unique_email, "222222")
        assert ok is False
        assert "Too many" in reason

    def test_pending_signup_blocks_duplicate_existing_user(self, db_conn, unique_email):
        service.create_user(db_conn, unique_email, "pw-123456")
        with pytest.raises(ValueError):
            service.store_pending_signup(
                db_conn, unique_email, service.hash_password("x"), "333333"
            )


# ─────────────────────────────────────────────────────────────────────────────
# Admin status transitions
# ─────────────────────────────────────────────────────────────────────────────
class TestStatusTransitions:
    def test_verified_user_appears_in_pending_list(self, db_conn, unique_email):
        pw_hash = service.hash_password("pw-123456")
        code = service.generate_verification_code()
        service.store_pending_signup(db_conn, unique_email, pw_hash, code)
        service.verify_pending_signup(db_conn, unique_email, code)

        emails = [u["email"] for u in service.list_pending_users(db_conn)]
        assert unique_email in emails

    def test_unverified_user_hidden_from_pending_list(self, db_conn, unique_email):
        # create_user leaves email_verified=False; the admin shouldn't see
        # accounts that never proved their address.
        service.create_user(db_conn, unique_email, "pw-123456")
        emails = [u["email"] for u in service.list_pending_users(db_conn)]
        assert unique_email not in emails

    def test_blocking_user_kills_their_sessions(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "pw-123456")
        token, _ = service.create_session(db_conn, uid)
        assert service.lookup_session(db_conn, token) is not None

        service.set_user_status(db_conn, uid, "blocked", approved_by=uid)
        # Session must be revoked immediately, not at cookie expiry.
        assert service.lookup_session(db_conn, token) is None

    def test_bad_status_value_raises(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "pw-123456")
        with pytest.raises(ValueError):
            service.set_user_status(db_conn, uid, "not-a-status", approved_by=uid)


# ─────────────────────────────────────────────────────────────────────────────
# Password reset tokens — one-time use, expiry
# ─────────────────────────────────────────────────────────────────────────────
class TestPasswordReset:
    def test_token_resets_password_once(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "old-password")
        token = service.create_password_reset_token(db_conn, uid)

        ok, _ = service.consume_password_reset_token(db_conn, token, "new-password")
        assert ok is True

        # The new password works; the old one no longer does.
        row = service.get_user_by_email(db_conn, unique_email)
        assert service.verify_password("new-password", row["password_hash"])
        assert not service.verify_password("old-password", row["password_hash"])

    def test_token_cannot_be_reused(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "old-password")
        token = service.create_password_reset_token(db_conn, uid)
        service.consume_password_reset_token(db_conn, token, "first-reset")

        ok, reason = service.consume_password_reset_token(db_conn, token, "second-reset")
        assert ok is False
        assert "used" in reason.lower()

    def test_invalid_token_is_rejected(self, db_conn):
        ok, reason = service.consume_password_reset_token(
            db_conn, "totally-bogus-token", "whatever"
        )
        assert ok is False
        assert "invalid" in reason.lower()

    def test_expired_token_is_rejected(self, db_conn, unique_email):
        uid = service.create_user(db_conn, unique_email, "old-password")
        token = service.create_password_reset_token(db_conn, uid)
        # Push the token past its TTL.
        import hashlib

        cur = db_conn.cursor()
        cur.execute(
            "UPDATE auth.password_reset_tokens SET expires_at = NOW() - INTERVAL '2 hours' "
            "WHERE token_hash = %s",
            (hashlib.sha256(token.encode()).hexdigest(),),
        )
        db_conn.commit()
        cur.close()

        user_id, reason = service.verify_password_reset_token(db_conn, token)
        assert user_id is None
        assert "expired" in reason.lower()
