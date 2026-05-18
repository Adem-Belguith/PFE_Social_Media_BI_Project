"""
Password hashing + session token lifecycle + user CRUD helpers.

Hashing
-------
bcrypt via passlib's CryptContext, with `deprecated="auto"` so future
algorithm rotations transparently re-hash on next successful login.

Session tokens
--------------
- 32 bytes from secrets.token_urlsafe → ~43 char URL-safe string.
- The SHA-256 hash of the token is stored as the PK of auth.sessions;
  the raw token is set as an HttpOnly cookie. DB read => can't forge.
- TTL: SESSION_TTL_HOURS env (default 168 = 7 days). `last_used_at` is
  bumped on every authenticated request so an active user doesn't get
  logged out mid-session, but an idle session still expires.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt

log = logging.getLogger(__name__)


# bcrypt directly (not passlib) because passlib 1.7 is incompatible with
# bcrypt 5.x — it crashes on `_bcrypt.__about__.__version__` which the
# upstream lib removed. bcrypt's own API is small and stable, so the
# passlib abstraction doesn't pay for itself here.
#
# rounds=12 ≈ 250ms per hash on modern CPUs — slow enough to defeat
# offline cracking, fast enough to not bottleneck login. Bump if hardware
# gets faster (existing hashes keep working, they encode their own cost).
BCRYPT_ROUNDS = 12

# bcrypt's hard limit — anything past 72 bytes is silently truncated by
# the underlying C function, which is a footgun (two different passwords
# can collide). We reject explicitly so the user knows.
_BCRYPT_MAX_BYTES = 72


def hash_password(plaintext: str) -> str:
    pw = plaintext.encode("utf-8")
    if len(pw) > _BCRYPT_MAX_BYTES:
        raise ValueError(
            f"Password is too long (max {_BCRYPT_MAX_BYTES} bytes)."
        )
    return bcrypt.hashpw(pw, bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("utf-8")


def verify_password(plaintext: str, hashed: str) -> bool:
    try:
        pw = plaintext.encode("utf-8")
        # bcrypt silently truncates >72 bytes on check too. Reject so a
        # too-long password can't accidentally match a shorter prefix.
        if len(pw) > _BCRYPT_MAX_BYTES:
            return False
        return bcrypt.checkpw(pw, hashed.encode("utf-8"))
    except Exception:
        # Malformed stored hash or encoding error — treat as "wrong
        # password" instead of leaking a 500.
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Sessions
# ─────────────────────────────────────────────────────────────────────────────
SESSION_TTL_HOURS = int(os.environ.get("SESSION_TTL_HOURS", "168"))  # 7 days


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class CurrentUser:
    id: int
    email: str
    role: str
    status: str


def create_session(
    conn,
    user_id: int,
    *,
    user_agent: str | None = None,
    ip: str | None = None,
) -> tuple[str, datetime]:
    """Create a new session row and return (raw_token, expires_at).

    The caller writes raw_token into an HttpOnly cookie. The DB only
    sees the SHA-256 hash.
    """
    raw_token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=SESSION_TTL_HOURS)
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO auth.sessions
                (token_hash, user_id, expires_at, user_agent, ip)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (_hash_token(raw_token), user_id, expires_at, user_agent, ip),
        )
        cur.execute(
            "UPDATE auth.users SET last_login_at = NOW() WHERE id = %s",
            (user_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
    return raw_token, expires_at


def lookup_session(conn, raw_token: str) -> CurrentUser | None:
    """Resolve a raw cookie token to a user (or None if invalid/expired).
    Also bumps `last_used_at` so active sessions stay alive."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT u.id, u.email, u.role, u.status
            FROM auth.sessions s
            JOIN auth.users    u ON u.id = s.user_id
            WHERE s.token_hash = %s
              AND s.expires_at > NOW()
            """,
            (_hash_token(raw_token),),
        )
        row = cur.fetchone()
        if row is None:
            return None
        cur.execute(
            "UPDATE auth.sessions SET last_used_at = NOW() WHERE token_hash = %s",
            (_hash_token(raw_token),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
    return CurrentUser(id=row[0], email=row[1], role=row[2], status=row[3])


def delete_session(conn, raw_token: str) -> None:
    cur = conn.cursor()
    try:
        cur.execute(
            "DELETE FROM auth.sessions WHERE token_hash = %s",
            (_hash_token(raw_token),),
        )
        conn.commit()
    finally:
        cur.close()


# ─────────────────────────────────────────────────────────────────────────────
# User CRUD helpers used by routes
# ─────────────────────────────────────────────────────────────────────────────
def get_user_by_email(conn, email: str) -> dict[str, Any] | None:
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT id, email, password_hash, role, status, email_verified FROM auth.users WHERE email = %s",
            (email.lower(),),
        )
        row = cur.fetchone()
    finally:
        cur.close()
    if row is None:
        return None
    return {
        "id": row[0],
        "email": row[1],
        "password_hash": row[2],
        "role": row[3],
        "status": row[4],
        "email_verified": row[5],
    }


def create_user(conn, email: str, password: str) -> int:
    """Insert a new user with status='pending', email_verified=False.
    Raises ValueError if the email already exists. Returns user_id."""
    if get_user_by_email(conn, email) is not None:
        raise ValueError("email already registered")
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO auth.users (email, password_hash, role, status, email_verified)
            VALUES (%s, %s, 'user', 'pending', FALSE)
            RETURNING id
            """,
            (email.lower(), hash_password(password)),
        )
        new_id = cur.fetchone()[0]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
    return new_id


def list_pending_users(conn) -> list[dict[str, Any]]:
    """Users awaiting admin approval. Filters out unverified emails
    (they don't show up to the admin until the user proves the address)."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT id, email, created_at
            FROM auth.users
            WHERE status = 'pending'
              AND email_verified = TRUE
            ORDER BY created_at ASC
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
    return [{"id": r[0], "email": r[1], "created_at": r[2]} for r in rows]


def list_all_users(conn) -> list[dict[str, Any]]:
    """All users, ordered most-recently-created first. Used for the
    admin user-management tab."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT id, email, role, status, email_verified,
                   created_at, last_login_at, approved_at
            FROM auth.users
            ORDER BY created_at DESC
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
    return [
        {
            "id": r[0],
            "email": r[1],
            "role": r[2],
            "status": r[3],
            "email_verified": r[4],
            "created_at": r[5],
            "last_login_at": r[6],
            "approved_at": r[7],
        }
        for r in rows
    ]


def set_user_status(conn, user_id: int, status: str, approved_by: int) -> None:
    """Update a user's status. 'blocked' is a permanent ban (login refused);
    can be reversed by setting back to 'approved'."""
    if status not in ("approved", "rejected", "blocked", "pending"):
        raise ValueError(f"bad status: {status}")
    cur = conn.cursor()
    try:
        cur.execute(
            """
            UPDATE auth.users
            SET status = %s,
                approved_at = CASE WHEN %s = 'approved' THEN NOW() ELSE approved_at END,
                approved_by = %s
            WHERE id = %s
            """,
            (status, status, approved_by, user_id),
        )
        # Also clear any active sessions on block/reject so the user gets
        # kicked immediately instead of staying logged in until cookie expiry.
        if status in ("blocked", "rejected"):
            cur.execute("DELETE FROM auth.sessions WHERE user_id = %s", (user_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def delete_user(conn, user_id: int) -> None:
    """Hard delete. The CASCADE on auth.sessions takes the sessions with it.
    Admin can't delete themselves (the route layer enforces that)."""
    cur = conn.cursor()
    try:
        cur.execute("DELETE FROM auth.users WHERE id = %s", (user_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


# ─────────────────────────────────────────────────────────────────────────────
# Email verification — 6-digit codes, 30-min TTL, 5 attempts max
# ─────────────────────────────────────────────────────────────────────────────
import secrets as _secrets  # noqa: E402 — local alias to avoid the param-name clash

VERIFICATION_TTL_MIN = 30
VERIFICATION_MAX_ATTEMPTS = 5


def generate_verification_code() -> str:
    """6-digit numeric code. randbelow gives a uniform distribution; modulo
    on randint would bias the high digits."""
    return f"{_secrets.randbelow(1_000_000):06d}"


def store_verification_code(conn, user_id: int, code: str) -> None:
    """Upsert a verification code for the user. Replaces any prior code
    (so 'resend' doesn't accumulate stale rows)."""
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    expires = datetime.now(timezone.utc) + timedelta(minutes=VERIFICATION_TTL_MIN)
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO auth.email_verifications (user_id, code_hash, expires_at, attempts)
            VALUES (%s, %s, %s, 0)
            ON CONFLICT (user_id) DO UPDATE
                SET code_hash = EXCLUDED.code_hash,
                    expires_at = EXCLUDED.expires_at,
                    attempts = 0,
                    created_at = NOW()
            """,
            (user_id, code_hash, expires),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def verify_email_code(conn, email: str, code: str) -> tuple[bool, str]:
    """Check the code, return (success, reason). On success, flips
    auth.users.email_verified=true and deletes the verification row."""
    user = get_user_by_email(conn, email)
    if user is None:
        return False, "Account not found."
    if user["email_verified"]:
        return True, "Already verified."

    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT code_hash, expires_at, attempts FROM auth.email_verifications WHERE user_id = %s",
            (user["id"],),
        )
        row = cur.fetchone()
        if row is None:
            return False, "No verification code on file. Request a new one."
        code_hash, expires_at, attempts = row

        if attempts >= VERIFICATION_MAX_ATTEMPTS:
            return False, "Too many failed attempts. Request a new code."
        if expires_at < datetime.now(timezone.utc):
            return False, "Verification code has expired. Request a new one."

        if hashlib.sha256(code.encode()).hexdigest() != code_hash:
            cur.execute(
                "UPDATE auth.email_verifications SET attempts = attempts + 1 WHERE user_id = %s",
                (user["id"],),
            )
            conn.commit()
            return False, "Incorrect code."

        # Success — flip the flag, drop the verification row.
        cur.execute(
            "UPDATE auth.users SET email_verified = TRUE WHERE id = %s",
            (user["id"],),
        )
        cur.execute(
            "DELETE FROM auth.email_verifications WHERE user_id = %s",
            (user["id"],),
        )
        conn.commit()
        return True, "Verified."
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
