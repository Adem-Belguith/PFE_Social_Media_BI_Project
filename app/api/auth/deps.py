"""
FastAPI dependency injectors for auth.

  Depends(current_user)  — 401 if cookie missing/invalid; returns CurrentUser
  Depends(current_admin) — additionally 403 if role != 'admin'
  Depends(optional_user) — None if no cookie; the user if cookie valid
"""

from __future__ import annotations

import logging

from fastapi import Cookie, HTTPException

from etl.db import get_conn

from .service import CurrentUser, lookup_session

log = logging.getLogger(__name__)

SESSION_COOKIE = "expressfm_session"


def optional_user(
    expressfm_session: str | None = Cookie(default=None),
) -> CurrentUser | None:
    """Returns the current user if a valid session cookie is present,
    otherwise None. Use on routes that are content-aware of who's
    asking but don't require login."""
    if not expressfm_session:
        return None
    conn = get_conn()
    try:
        return lookup_session(conn, expressfm_session)
    finally:
        conn.close()


def current_user(
    expressfm_session: str | None = Cookie(default=None),
) -> CurrentUser:
    """Require a valid session. 401 if cookie missing/expired/invalid."""
    user = optional_user(expressfm_session)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    if user.status != "approved":
        raise HTTPException(
            status_code=403,
            detail="Your account is awaiting administrator approval.",
        )
    return user


def current_admin(
    expressfm_session: str | None = Cookie(default=None),
) -> CurrentUser:
    """Require an authenticated admin. 401/403 otherwise."""
    user = current_user(expressfm_session)
    if user.role != "admin":
        raise HTTPException(
            status_code=403, detail="Administrator role required."
        )
    return user
