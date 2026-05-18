"""
/auth/* endpoints — signup, login, logout, me, and admin approval.

Cookie semantics:
  - Name:    expressfm_session
  - HttpOnly: yes (JS can't read it → XSS-resistant)
  - SameSite: lax  (allows top-level navigations, blocks CSRF on POST
                    from cross-site contexts)
  - Secure:   true in prod, false in dev (env var COOKIE_SECURE)
  - Path:     /
  - Max-Age:  matches SESSION_TTL_HOURS in service.py

Errors are returned as plain JSON `{detail: "..."}` rather than HTML so
the React forms can render them inline. Status codes follow REST norms:
  401 — bad credentials / no session
  403 — pending approval / non-admin trying admin route
  409 — email already registered
  422 — validation (CAPTCHA failed, weak password, malformed email)
"""

from __future__ import annotations

import logging
import os
import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field

from etl.db import get_conn

from .captcha import captcha_enabled, verify_captcha
from .deps import SESSION_COOKIE, current_admin, current_user
from .email import send_admin_new_signup, send_verification_code, smtp_configured
from .service import (
    SESSION_TTL_HOURS,
    CurrentUser,
    create_session,
    create_user,
    delete_session,
    delete_user,
    generate_verification_code,
    get_user_by_email,
    list_all_users,
    list_pending_users,
    set_user_status,
    store_verification_code,
    verify_email_code,
    verify_password,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() == "true"
# Same-domain dev (localhost:3000 → localhost:8001) needs SameSite=Lax,
# not None, to actually send the cookie back. None requires Secure=true
# which only works over HTTPS.
COOKIE_SAMESITE: str = "lax"


# ─────────────────────────────────────────────────────────────────────────────
# Pydantic request/response models
# ─────────────────────────────────────────────────────────────────────────────
class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    captcha_token: str | None = None


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)
    captcha_token: str | None = None


class VerifyEmailRequest(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=4, max_length=8)


class ResendVerificationRequest(BaseModel):
    email: EmailStr


class UserResponse(BaseModel):
    id: int
    email: str
    role: str
    status: str


class PendingUserResponse(BaseModel):
    id: int
    email: str
    created_at: str


class AdminUserResponse(BaseModel):
    id: int
    email: str
    role: str
    status: str
    email_verified: bool
    created_at: str
    last_login_at: str | None
    approved_at: str | None


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────
_PASSWORD_HAS_DIGIT = re.compile(r"\d")
_PASSWORD_HAS_LETTER = re.compile(r"[A-Za-z]")


def _validate_password_strength(pw: str) -> None:
    """Cheap-but-real password policy. Don't over-engineer for a thesis
    demo — most cracking risk is bcrypt-rounds + uniqueness, not
    keyspace tweaks."""
    if len(pw) < 8:
        raise HTTPException(status_code=422, detail="Password must be at least 8 characters.")
    if not _PASSWORD_HAS_DIGIT.search(pw) or not _PASSWORD_HAS_LETTER.search(pw):
        raise HTTPException(
            status_code=422,
            detail="Password must contain at least one letter and one digit.",
        )


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_TTL_HOURS * 3600,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE, path="/")


# ─────────────────────────────────────────────────────────────────────────────
# Public endpoints
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/config")
def auth_config():
    """Front-end config: whether CAPTCHA + email verification are
    enabled. Returned without auth so the signup/login pages know
    which UI controls to render."""
    return {
        "captcha_enabled": captcha_enabled(),
        "captcha_provider": "hcaptcha" if captcha_enabled() else None,
        # site key is also exposed via NEXT_PUBLIC_* at web build time;
        # echoed here as a fallback so curl-based debugging works too.
        "captcha_site_key": os.environ.get("HCAPTCHA_SITE_KEY", ""),
        # When SMTP is unconfigured, signup auto-verifies the email so
        # the demo still works end-to-end without setting up Gmail.
        "email_verification_enabled": smtp_configured(),
    }


@router.post("/signup", status_code=201)
async def signup(req: SignupRequest, request: Request):
    """Create a pending+unverified user, send the verification code.

    Flow on the front-end:
      1. POST /auth/signup -> "check email"
      2. user enters 6-digit code on /verify-email
      3. POST /auth/verify-email -> flips email_verified=true; admin gets
         notification email and the user appears in /admin's pending list
      4. admin approves -> user can log in
    """
    _validate_password_strength(req.password)
    if captcha_enabled():
        ok = await verify_captcha(req.captcha_token, remote_ip=request.client.host if request.client else None)
        if not ok:
            raise HTTPException(status_code=422, detail="CAPTCHA verification failed. Please retry.")

    conn = get_conn()
    try:
        try:
            user_id = create_user(conn, str(req.email), req.password)
        except ValueError:
            raise HTTPException(status_code=409, detail="An account with that email already exists.")

        if smtp_configured():
            # Generate + store a 6-digit code, then send it. Email
            # failure is non-fatal — user can hit /resend-verification.
            code = generate_verification_code()
            store_verification_code(conn, user_id, code)
            send_verification_code(to_email=str(req.email), code=code)
            log.info(f"[auth] signup + code dispatched: user_id={user_id} email={req.email}")
            return {
                "id": user_id,
                "email": str(req.email),
                "status": "pending_verification",
                "verification_required": True,
                "message": "Account created. Check your email for a 6-digit verification code.",
            }
        else:
            # No SMTP — auto-verify so the demo still works without
            # any email setup. Notification of pending admin row goes
            # nowhere; admin will see it next time they hit /admin.
            cur = conn.cursor()
            try:
                cur.execute("UPDATE auth.users SET email_verified = TRUE WHERE id = %s", (user_id,))
                conn.commit()
            finally:
                cur.close()
            log.info(f"[auth] signup auto-verified (no SMTP): user_id={user_id} email={req.email}")
            return {
                "id": user_id,
                "email": str(req.email),
                "status": "pending",
                "verification_required": False,
                "message": "Account created. An administrator will review your request shortly.",
            }
    finally:
        conn.close()


@router.post("/verify-email")
def verify_email(req: VerifyEmailRequest):
    """Confirm the user's email with the 6-digit code from signup.
    On success: notify admin so the request shows up in /admin."""
    conn = get_conn()
    try:
        ok, reason = verify_email_code(conn, str(req.email), req.code)
        if not ok:
            raise HTTPException(status_code=422, detail=reason)

        admin_email = os.environ.get("ADMIN_NOTIFICATION_EMAIL", "").strip()
        if admin_email and smtp_configured():
            send_admin_new_signup(admin_email=admin_email, user_email=str(req.email))
    finally:
        conn.close()
    return {"ok": True, "message": "Email verified. An administrator will review your request shortly."}


@router.post("/resend-verification")
def resend_verification(req: ResendVerificationRequest):
    """Re-send the verification code (rotated, NOT the same one).
    Always returns 200 — never confirms whether an email exists."""
    if not smtp_configured():
        return {"ok": True, "message": "If the address is registered, a code will arrive shortly."}
    conn = get_conn()
    try:
        user = get_user_by_email(conn, str(req.email))
        # Return success regardless of whether the user exists — leaking
        # account existence here would defeat the same protection on /login.
        if user is None or user.get("email_verified"):
            return {"ok": True, "message": "If the address is registered, a code will arrive shortly."}
        code = generate_verification_code()
        store_verification_code(conn, user["id"], code)
        send_verification_code(to_email=str(req.email), code=code)
    finally:
        conn.close()
    return {"ok": True, "message": "A new verification code has been sent."}


@router.post("/login")
async def login(req: LoginRequest, request: Request, response: Response):
    if captcha_enabled():
        ok_captcha = await verify_captcha(req.captcha_token, remote_ip=request.client.host if request.client else None)
        if not ok_captcha:
            raise HTTPException(status_code=422, detail="CAPTCHA verification failed. Please retry.")

    conn = get_conn()
    try:
        user = get_user_by_email(conn, str(req.email))
        if user is None or not verify_password(req.password, user["password_hash"]):
            # Same error for both cases — don't leak whether the email exists.
            raise HTTPException(status_code=401, detail="Invalid email or password.")
        if not user.get("email_verified"):
            raise HTTPException(status_code=403, detail="Please verify your email before signing in. Check your inbox for the 6-digit code.")
        if user["status"] == "pending":
            raise HTTPException(status_code=403, detail="Your account is awaiting administrator approval.")
        if user["status"] == "rejected":
            raise HTTPException(status_code=403, detail="Your account request was not approved.")
        if user["status"] == "blocked":
            raise HTTPException(status_code=403, detail="Your account has been blocked. Contact your administrator.")
        if user["status"] != "approved":
            raise HTTPException(status_code=403, detail="Account is not active.")

        token, _expires = create_session(
            conn,
            user["id"],
            user_agent=request.headers.get("user-agent"),
            ip=request.client.host if request.client else None,
        )
        _set_session_cookie(response, token)
    finally:
        conn.close()

    log.info(f"[auth] login ok: user_id={user['id']} email={user['email']} role={user['role']}")
    return {
        "id": user["id"],
        "email": user["email"],
        "role": user["role"],
        "status": user["status"],
    }


@router.post("/logout")
def logout(request: Request, response: Response):
    raw = request.cookies.get(SESSION_COOKIE)
    if raw:
        conn = get_conn()
        try:
            delete_session(conn, raw)
        finally:
            conn.close()
    _clear_session_cookie(response)
    return {"ok": True}


@router.get("/me", response_model=UserResponse)
def me(user: CurrentUser = Depends(current_user)):
    return UserResponse(id=user.id, email=user.email, role=user.role, status=user.status)


# ─────────────────────────────────────────────────────────────────────────────
# Admin endpoints
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/admin/pending", response_model=list[PendingUserResponse])
def list_pending(_: CurrentUser = Depends(current_admin)):
    conn = get_conn()
    try:
        rows = list_pending_users(conn)
    finally:
        conn.close()
    return [
        PendingUserResponse(
            id=r["id"],
            email=r["email"],
            created_at=r["created_at"].isoformat(),
        )
        for r in rows
    ]


@router.post("/admin/approve/{user_id}")
def approve_user(user_id: int, admin: CurrentUser = Depends(current_admin)):
    conn = get_conn()
    try:
        set_user_status(conn, user_id, "approved", approved_by=admin.id)
    finally:
        conn.close()
    log.info(f"[auth] admin {admin.email} approved user_id={user_id}")
    return {"ok": True, "user_id": user_id, "status": "approved"}


@router.post("/admin/reject/{user_id}")
def reject_user(user_id: int, admin: CurrentUser = Depends(current_admin)):
    conn = get_conn()
    try:
        set_user_status(conn, user_id, "rejected", approved_by=admin.id)
    finally:
        conn.close()
    log.info(f"[auth] admin {admin.email} rejected user_id={user_id}")
    return {"ok": True, "user_id": user_id, "status": "rejected"}


@router.get("/admin/users", response_model=list[AdminUserResponse])
def list_users(admin: CurrentUser = Depends(current_admin)):  # noqa: ARG001
    """Full user list for the admin user-management tab."""
    conn = get_conn()
    try:
        rows = list_all_users(conn)
    finally:
        conn.close()
    return [
        AdminUserResponse(
            id=r["id"],
            email=r["email"],
            role=r["role"],
            status=r["status"],
            email_verified=r["email_verified"],
            created_at=r["created_at"].isoformat(),
            last_login_at=r["last_login_at"].isoformat() if r["last_login_at"] else None,
            approved_at=r["approved_at"].isoformat() if r["approved_at"] else None,
        )
        for r in rows
    ]


@router.post("/admin/block/{user_id}")
def block_user(user_id: int, admin: CurrentUser = Depends(current_admin)):
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="You can't block your own account.")
    conn = get_conn()
    try:
        set_user_status(conn, user_id, "blocked", approved_by=admin.id)
    finally:
        conn.close()
    log.warning(f"[auth] admin {admin.email} BLOCKED user_id={user_id}")
    return {"ok": True, "user_id": user_id, "status": "blocked"}


@router.post("/admin/unblock/{user_id}")
def unblock_user(user_id: int, admin: CurrentUser = Depends(current_admin)):
    conn = get_conn()
    try:
        set_user_status(conn, user_id, "approved", approved_by=admin.id)
    finally:
        conn.close()
    log.info(f"[auth] admin {admin.email} unblocked user_id={user_id}")
    return {"ok": True, "user_id": user_id, "status": "approved"}


@router.delete("/admin/user/{user_id}")
def delete_user_endpoint(user_id: int, admin: CurrentUser = Depends(current_admin)):
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="You can't delete your own account.")
    conn = get_conn()
    try:
        delete_user(conn, user_id)
    finally:
        conn.close()
    log.warning(f"[auth] admin {admin.email} DELETED user_id={user_id}")
    return {"ok": True, "user_id": user_id, "deleted": True}
