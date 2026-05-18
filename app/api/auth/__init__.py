"""
Authentication subsystem for the Engagement Intelligence platform.

Layout:
  - schema.py    — auth.users + auth.sessions DDL + bootstrap admin
  - service.py   — password hashing, session token lifecycle, user lookups
  - captcha.py   — hCaptcha verification (no-op when HCAPTCHA_SECRET unset)
  - routes.py    — FastAPI router: /auth/signup, /login, /logout, /me,
                   /admin/pending, /admin/approve/{id}, /admin/reject/{id}
  - deps.py      — Depends() injectors: current_user, current_admin

Cookie-based sessions (HttpOnly, SameSite=Lax) rather than localStorage
JWT — protects against XSS exfiltration and lets the same session work
across browser tabs without JS coordination. Token format: opaque random
32-byte secret; only the SHA-256 hash is stored in DB so a DB leak can't
forge sessions.
"""
