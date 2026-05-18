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
from .email import send_admin_new_signup, send_password_reset_email, send_verification_code, smtp_configured
from .service import (
    SESSION_TTL_HOURS,
    CurrentUser,
    consume_password_reset_token,
    create_password_reset_token,
    create_session,
    create_user,
    delete_session,
    delete_user,
    generate_verification_code,
    get_user_by_email,
    list_all_users,
    list_pending_users,
    resend_pending_signup_code,
    set_user_status,
    store_pending_signup,
    verify_password,
    verify_pending_signup,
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


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    password: str = Field(..., min_length=8, max_length=128)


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
        "captcha_provider": "recaptcha" if captcha_enabled() else None,
        # site key is also exposed via NEXT_PUBLIC_* at web build time;
        # echoed here as a fallback so curl-based debugging works too.
        "captcha_site_key": os.environ.get("NEXT_PUBLIC_RECAPTCHA_SITE_KEY", ""),
        # When SMTP is unconfigured, signup auto-verifies the email so
        # the demo still works end-to-end without setting up Gmail.
        "email_verification_enabled": smtp_configured(),
    }


@router.post("/signup", status_code=201)
async def signup(req: SignupRequest, request: Request):
    """Store a pending signup with email verification code.

    Flow:
      1. POST /auth/signup -> store pending signup, send verification code
      2. User enters 6-digit code on /verify-email
      3. POST /auth/verify-email -> create the user account
      4. Admin reviews + approves -> user can log in
    """
    _validate_password_strength(req.password)
    if captcha_enabled():
        ok = await verify_captcha(req.captcha_token, remote_ip=request.client.host if request.client else None)
        if not ok:
            raise HTTPException(status_code=422, detail="CAPTCHA verification failed. Please retry.")

    from .service import hash_password

    conn = get_conn()
    try:
        if smtp_configured():
            # Generate verification code and store pending signup
            code = generate_verification_code()
            password_hash = hash_password(req.password)

            try:
                store_pending_signup(conn, str(req.email), password_hash, code)
            except ValueError as exc:
                raise HTTPException(
                    status_code=409,
                    detail="An account with that email already exists.",
                ) from exc

            # Send verification code email
            send_verification_code(to_email=str(req.email), code=code)
            log.info(f"[auth] pending signup stored + code sent: email={req.email}")
            return {
                "email": str(req.email),
                "status": "pending_verification",
                "verification_required": True,
                "message": "Check your email for a 6-digit verification code.",
            }
        else:
            # No SMTP — auto-create and verify the user for demo mode
            try:
                user_id = create_user(conn, str(req.email), req.password)
            except ValueError as exc:
                raise HTTPException(
                    status_code=409,
                    detail="An account with that email already exists.",
                ) from exc

            # Auto-verify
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
    """Verify email with the 6-digit code from a pending signup.
    On success: create the user account and notify admin."""
    conn = get_conn()
    try:
        ok, reason = verify_pending_signup(conn, str(req.email), req.code)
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
    """Re-send the verification code to a pending signup (rotated code).
    Always returns 200 — never confirms whether a pending signup exists."""
    if not smtp_configured():
        return {"ok": True, "message": "If a signup is pending, a code will arrive shortly."}

    conn = get_conn()
    try:
        code = generate_verification_code()
        ok, reason = resend_pending_signup_code(conn, str(req.email), code)
        if ok:
            # Actually send the email
            send_verification_code(to_email=str(req.email), code=code)
    finally:
        conn.close()
    return {"ok": True, "message": "If a signup is pending, a new code will arrive shortly."}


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


# ─────────────────────────────────────────────────────────────────────────────
# Password reset flow
# ─────────────────────────────────────────────────────────────────────────────
@router.post("/forgot-password")
def forgot_password(req: ForgotPasswordRequest):
    """Request a password reset link. Email is sent with a reset token.
    Always returns 200 — never confirms whether email exists."""
    log.debug(f"[auth] forgot-password called: email={req.email}")

    if not smtp_configured():
        log.error("[auth] forgot-password called but SMTP not configured - cannot send emails")
        return {"ok": True, "message": "If the email is registered, a reset link will be sent shortly."}

    conn = get_conn()
    try:
        user = get_user_by_email(conn, str(req.email))
        if user is not None:
            log.info(f"[auth] found user for password reset: user_id={user['id']} email={user['email']}")
            try:
                raw_token = create_password_reset_token(conn, user["id"])
                email_sent = send_password_reset_email(to_email=user["email"], reset_token=raw_token)
                if email_sent:
                    log.info(f"[auth] ✓ password reset email sent: user_id={user['id']} email={user['email']}")
                else:
                    log.warning(f"[auth] ✗ password reset email FAILED: user_id={user['id']} email={user['email']}")
            except Exception as exc:
                log.exception(f"[auth] EXCEPTION during password reset: {exc}")
        else:
            # Email isn't a confirmed user. Common case: signup started but
            # the 6-digit verification code was never entered (or expired).
            # Silently no-op'ing here is a dead-end UX — the user can never
            # log in AND never reset, with no signal why. Instead, if the
            # email IS in pending_signups, rotate a fresh verification code
            # so the user can complete signup naturally. External response
            # stays generic to avoid leaking user-existence either way.
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT 1 FROM auth.pending_signups WHERE email = %s",
                    (str(req.email).lower(),),
                )
                is_pending = cur.fetchone() is not None
            finally:
                cur.close()
            if is_pending:
                code = generate_verification_code()
                resend_pending_signup_code(conn, str(req.email), code)
                send_verification_code(to_email=str(req.email), code=code)
                log.info(f"[auth] pending-signup detected on forgot-password — resent verification code to {req.email}")
            else:
                log.debug(f"[auth] no user and no pending signup for forgot-password: email={req.email}")
    finally:
        conn.close()

    return {"ok": True, "message": "If the email is registered, a reset link will be sent shortly."}


@router.post("/reset-password")
def reset_password(req: ResetPasswordRequest):
    """Reset password using a token from the forgot-password email."""
    _validate_password_strength(req.password)

    conn = get_conn()
    try:
        ok, reason = consume_password_reset_token(conn, req.token, req.password)
        if not ok:
            raise HTTPException(status_code=422, detail=reason)
        log.info("[auth] password reset successful via token")
    finally:
        conn.close()

    return {"ok": True, "message": "Password reset successful. You can now sign in."}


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

    # Prevent deleting the bootstrap admin
    bootstrap_admin_email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    conn = get_conn()
    try:
        user_to_delete = get_user_by_email(conn, bootstrap_admin_email) if bootstrap_admin_email else None
        if user_to_delete and user_to_delete["id"] == user_id:
            raise HTTPException(status_code=400, detail="Cannot delete the bootstrap admin account.")
        delete_user(conn, user_id)
    finally:
        conn.close()
    log.warning(f"[auth] admin {admin.email} DELETED user_id={user_id}")
    return {"ok": True, "user_id": user_id, "deleted": True}
