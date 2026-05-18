"""
auth.users + auth.sessions schema + bootstrap admin.

Run by `ensure_auth_schema(conn)` at FastAPI startup — idempotent
CREATE IF NOT EXISTS + ALTER IF NOT EXISTS, safe to call on every boot.
The bootstrap admin is also created (or its password re-hashed if it
changed in env) so a fresh deployment is immediately usable.
"""

from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)


AUTH_DDL = """
CREATE SCHEMA IF NOT EXISTS auth;

CREATE TABLE IF NOT EXISTS auth.users (
    id              BIGSERIAL    PRIMARY KEY,
    email           CITEXT       NOT NULL UNIQUE,
    password_hash   TEXT         NOT NULL,
    role            TEXT         NOT NULL DEFAULT 'user',     -- user | admin
    status          TEXT         NOT NULL DEFAULT 'pending',  -- pending | approved | rejected | blocked
    email_verified  BOOLEAN      NOT NULL DEFAULT FALSE,
    approved_at     TIMESTAMPTZ,
    approved_by     BIGINT,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    last_login_at   TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_users_status ON auth.users(status);
CREATE INDEX IF NOT EXISTS idx_users_role   ON auth.users(role);

-- Sessions hold the SHA-256 hash of the cookie token, never the token
-- itself. A DB read leak therefore can't be turned into a valid cookie.
CREATE TABLE IF NOT EXISTS auth.sessions (
    token_hash      TEXT         PRIMARY KEY,
    user_id         BIGINT       NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    expires_at      TIMESTAMPTZ  NOT NULL,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    last_used_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    user_agent      TEXT,
    ip              INET
);

CREATE INDEX IF NOT EXISTS idx_sessions_user    ON auth.sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON auth.sessions(expires_at);

-- 6-digit email verification codes for PENDING SIGNUPS (not-yet-created users).
-- Stores the signup request (email + password_hash) until email is verified.
-- On verification, the user is created in auth.users.
CREATE TABLE IF NOT EXISTS auth.pending_signups (
    email           CITEXT       PRIMARY KEY,
    password_hash   TEXT         NOT NULL,
    code_hash       TEXT         NOT NULL,
    code_attempts   INTEGER      NOT NULL DEFAULT 0,
    expires_at      TIMESTAMPTZ  NOT NULL,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pending_signups_expires ON auth.pending_signups(expires_at);

-- Password reset tokens. SHA-256 hash of token stored (not the token itself).
CREATE TABLE IF NOT EXISTS auth.password_reset_tokens (
    token_hash      TEXT         PRIMARY KEY,
    user_id         BIGINT       NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    token_secret    TEXT         NOT NULL,  -- salted hash, used to verify token submission
    expires_at      TIMESTAMPTZ  NOT NULL,
    used_at         TIMESTAMPTZ,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_reset_tokens_user    ON auth.password_reset_tokens(user_id);
CREATE INDEX IF NOT EXISTS idx_reset_tokens_expires ON auth.password_reset_tokens(expires_at);
"""

# Idempotent migrations for existing deployments — ALTER IF NOT EXISTS
# so re-running on a DB that already has the columns is a no-op.
AUTH_MIGRATIONS = [
    "ALTER TABLE auth.users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE",
    # Bootstrap admin should be email_verified=true so it can log in
    # immediately without going through the verification flow.
    "UPDATE auth.users SET email_verified = TRUE WHERE role = 'admin'",
]


def ensure_auth_schema(conn) -> None:
    """Create the auth schema + tables (idempotent) and bootstrap the
    first admin from env vars if it doesn't exist yet.

    The CITEXT extension is required for case-insensitive emails. It
    ships with stock PostgreSQL but isn't loaded by default.
    """
    cur = conn.cursor()
    try:
        # CITEXT first — auth.users uses it for the email column.
        cur.execute("CREATE EXTENSION IF NOT EXISTS citext")
        # Then the rest of the schema.
        for stmt in [s.strip() for s in AUTH_DDL.split(";") if s.strip()]:
            cur.execute(stmt)
        for stmt in AUTH_MIGRATIONS:
            cur.execute(stmt)
        conn.commit()
        log.info("[auth] schema ensured")
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()

    # Bootstrap admin from env (idempotent — only inserts if missing).
    _bootstrap_admin(conn)


def _bootstrap_admin(conn) -> None:
    """If BOOTSTRAP_ADMIN_EMAIL + BOOTSTRAP_ADMIN_PASSWORD are set in env
    and that user doesn't exist, create it with role=admin status=approved.

    If the user already exists, we LEAVE it alone — re-hashing on every
    boot would let anyone with shell access to .env quietly take over the
    account. Operators rotate the password by signing in normally and
    using the change-password endpoint (future) or by going to the DB.
    """
    email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    password = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD", "").strip()
    if not email or not password:
        log.info("[auth] no BOOTSTRAP_ADMIN_EMAIL/PASSWORD — skip bootstrap")
        return

    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM auth.users WHERE email = %s", (email,))
        if cur.fetchone() is not None:
            log.info(f"[auth] bootstrap admin '{email}' already exists — skip")
            return

        # Lazy import — passlib pulls bcrypt's compiled module, only
        # needed once at first boot.
        from .service import hash_password

        cur.execute(
            """
            INSERT INTO auth.users (email, password_hash, role, status, email_verified, approved_at)
            VALUES (%s, %s, 'admin', 'approved', TRUE, NOW())
            """,
            (email, hash_password(password)),
        )
        conn.commit()
        log.warning(
            f"[auth] BOOTSTRAP admin '{email}' created with role=admin, status=approved. "
            f"Sign in once and rotate the password — leaving the env value in place "
            f"is a footgun (anyone with shell access can read it)."
        )
    except Exception as exc:
        conn.rollback()
        log.exception(f"[auth] bootstrap admin insert failed: {exc}")
    finally:
        cur.close()
