"""
SMTP email sender for the Express FM auth flow.

Two events trigger an email today:
  1. user signs up   -> 6-digit verification code to the user
  2. user verifies   -> notification to ADMIN_NOTIFICATION_EMAIL that a
                        new approved+verified request is waiting in /admin

Provider
--------
Gmail SMTP via app-password auth (smtp.gmail.com:587, STARTTLS). Selected
because it's the credential the user already has on hand. To swap to
Brevo / SendGrid / Mailgun later, change the SMTP_HOST / SMTP_PORT /
SMTP_USER / SMTP_PASSWORD env vars - no code changes.

Templates
---------
Two HTML files in this directory's `templates/` folder. EY-branded with
the yellow accent and the EY logo as a data-URI (so it renders inline in
the email client, no external image hotlinking that some clients block).

Failure handling
----------------
ALL email calls are wrapped in try/except and logged. Email failure
NEVER blocks the auth flow:
  - signup w/ failed verification email -> user can still hit
    /auth/resend-verification later
  - failed admin notify -> admin can still see the user in /admin

Doing it this way means: if Gmail's SMTP has a hiccup, signup still
works and the user can complete verification when the email lands.
"""

from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage
from pathlib import Path

log = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

# Cache the templates in memory after first load. Files are small and
# never change at runtime.
_TEMPLATE_CACHE: dict[str, str] = {}

# EY logo bytes loaded once at import. CID-attached to every outgoing
# branded email so the <img src="cid:ey-logo"> tag renders inline in
# Gmail / Outlook / Apple Mail. data: URIs and <style> blocks are stripped
# by major clients; CID attachments are the only reliable cross-client
# inline-image method.
_EY_LOGO_PATH = _TEMPLATES_DIR / "ey-logo.png"
_EY_LOGO_BYTES: bytes | None = None
try:
    _EY_LOGO_BYTES = _EY_LOGO_PATH.read_bytes()
except FileNotFoundError:
    log.warning(f"[email] EY logo missing at {_EY_LOGO_PATH} — emails will fall back to text branding")


def _load_template(name: str) -> str:
    if name not in _TEMPLATE_CACHE:
        path = _TEMPLATES_DIR / name
        if not path.exists():
            log.error(f"[email] template not found: {path}")
            raise FileNotFoundError(f"Email template not found: {name} at {path}")
        try:
            content = path.read_text(encoding="utf-8")
            _TEMPLATE_CACHE[name] = content
            log.debug(f"[email] loaded template: {name} ({len(content)} bytes)")
        except Exception as e:
            log.error(f"[email] failed to load template {name}: {e}")
            raise
    return _TEMPLATE_CACHE[name]


def _render(template: str, **vars: object) -> str:
    """Tiny replace-in-string templating. We deliberately don't pull
    Jinja2 just for two emails - format() is fine and has zero deps."""
    out = template
    for k, v in vars.items():
        out = out.replace("{{ " + k + " }}", str(v))
    return out


def smtp_configured() -> bool:
    return bool(
        os.environ.get("SMTP_HOST")
        and os.environ.get("SMTP_USER")
        and os.environ.get("SMTP_PASSWORD")
    )


def _send(to: str, subject: str, html_body: str, text_body: str) -> bool:
    """Send a multipart (text + HTML + inline EY logo) email via SMTP.
    Returns True on success, False on any failure (logged). Never raises.

    The EY logo is always CID-attached when present on disk; the HTML
    references it as <img src="cid:ey-logo">. This is the only image-embed
    method that survives Gmail/Outlook stripping."""
    if not smtp_configured():
        log.warning(
            f"[email] SMTP not configured - would have sent '{subject}' to {to}. "
            f"Set SMTP_HOST/USER/PASSWORD to enable."
        )
        return False

    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    from_name = os.environ.get("SMTP_FROM_NAME", "Express FM × EY")
    from_email = os.environ.get("SMTP_FROM_EMAIL", user)

    msg = EmailMessage()
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = to
    msg["Subject"] = subject
    # text fallback first, then HTML alternative — RFC-compliant order.
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    # Attach the EY logo as an inline image referenced by <img src="cid:ey-logo">.
    # add_related on the HTML alternative wraps it in multipart/related so
    # clients treat the image as inline, not as a downloadable attachment.
    if _EY_LOGO_BYTES is not None:
        html_part = msg.get_payload()[-1]
        html_part.add_related(
            _EY_LOGO_BYTES,
            maintype="image",
            subtype="png",
            cid="ey-logo",
            filename="ey-logo.png",
        )

    try:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.starttls()
            server.login(user, password)
            server.send_message(msg)
        log.info(f"[email] sent '{subject}' to {to}")
        return True
    except Exception as exc:
        log.warning(f"[email] failed to send '{subject}' to {to}: {exc}")
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Specific email types
# ─────────────────────────────────────────────────────────────────────────────
def send_verification_code(*, to_email: str, code: str) -> bool:
    """Send the 6-digit verification code to a newly-signed-up user."""
    html = _render(_load_template("verification.html"), code=code, email=to_email)
    text = (
        f"Your Express FM verification code is: {code}\n\n"
        f"Enter this code on the verification page to activate your account.\n"
        f"The code expires in 30 minutes.\n\n"
        f"If you didn't request this, please ignore this email."
    )
    return _send(
        to=to_email,
        subject=f"Your Express FM verification code: {code}",
        html_body=html,
        text_body=text,
    )


def send_admin_new_signup(*, admin_email: str, user_email: str) -> bool:
    """Notify admin that a verified user is now awaiting approval."""
    api_url_for_admin_link = os.environ.get("PUBLIC_WEB_URL", "http://localhost:3000")
    admin_link = f"{api_url_for_admin_link.rstrip('/')}/admin"
    html = _render(
        _load_template("admin_notify.html"),
        user_email=user_email,
        admin_link=admin_link,
    )
    text = (
        f"A new user has requested access to the Express FM platform:\n\n"
        f"  {user_email}\n\n"
        f"They have verified their email and are now awaiting your approval.\n"
        f"Review the request and approve or reject at:\n  {admin_link}\n"
    )
    return _send(
        to=admin_email,
        subject=f"[Express FM] New access request from {user_email}",
        html_body=html,
        text_body=text,
    )


def send_password_reset_email(*, to_email: str, reset_token: str) -> bool:
    """Send a password reset link to the user."""
    try:
        web_url = os.environ.get("PUBLIC_WEB_URL", "http://localhost:3000").rstrip("/")
        reset_link = f"{web_url}/reset-password?token={reset_token}"
        
        log.debug(f"[email] preparing password reset email: to={to_email}, link={reset_link[:50]}...")
        
        # Load and render HTML template
        template = _load_template("password_reset.html")
        html = _render(template, reset_link=reset_link)
        
        if reset_link not in html:
            log.warning(f"[email] reset_link NOT found in rendered HTML - template rendering may have failed")
        
        text = (
            f"Reset your Express FM password\n\n"
            f"You requested a password reset. Click or copy this link:\n"
            f"{reset_link}\n\n"
            f"This link expires in 1 hour.\n\n"
            f"If you didn't request this, ignore this email.\n\n"
            f"---\n"
            f"EY · Engagement Intelligence Platform"
        )
        
        log.debug(f"[email] sending password reset email to {to_email}")
        result = _send(
            to=to_email,
            subject="Reset your Express FM password",
            html_body=html,
            text_body=text,
        )
        
        if result:
            log.info(f"[email] ✓ password reset email sent successfully to {to_email}")
        else:
            log.warning(f"[email] ✗ password reset email send returned False for {to_email}")
        
        return result
        
    except Exception as exc:
        log.exception(f"[email] EXCEPTION in send_password_reset_email: {exc}")
        return False
