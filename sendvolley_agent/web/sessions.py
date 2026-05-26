from __future__ import annotations

# Cookie-backed session helpers (§4.6). The cookie carries only the
# itsdangerous-signed `sessions.id`; everything else (user_id, timestamps,
# IP, UA) lives in the DB row and is the source of truth.
#
# Layered helpers so each layer has one job:
#   - sign_session_id / unsign_session_id : cookie crypto, no DB
#   - issue_session                       : DB insert + return Session
#   - load_active_session                 : DB read + idle/absolute timeout enforcement
#   - revoke_session                      : DB delete
#   - set_session_cookie / clear_session_cookie : Response helpers
#
# Cookie attributes:
#   HttpOnly  — JS can't read it (XSS containment)
#   Secure    — only over HTTPS (Caddy terminates TLS in prod)
#   SameSite=Lax — CSRF containment without breaking top-level navigation
#   Max-Age   — matches absolute timeout so stale cookies don't linger client-side
#
# The DB row's expires_at and last_seen_at are the actual enforcement; the
# cookie's Max-Age is a UX hint to the browser. Always check both.

import logging
import time
from dataclasses import dataclass

from fastapi import Response
from itsdangerous import BadSignature, URLSafeTimedSerializer

from sendvolley_agent import db
from sendvolley_agent.config import settings

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "sv_session"

# Distinct salt isolates this signer from any other itsdangerous use that may
# share WEB_SESSION_SECRET in future. Cheap insurance.
_SESSION_SIGNER_SALT = "sendvolley-web-session-v1"

# Module-level signer. Reads settings at import time, which means the cookie
# secret is bound to whatever the process booted with — rotating the secret
# requires a restart (acceptable per §4.6: secret is set at install time).
_signer = URLSafeTimedSerializer(settings.WEB_SESSION_SECRET, salt=_SESSION_SIGNER_SALT)


@dataclass(frozen=True, slots=True)
class SessionExpired:
    """Returned from load_active_session when the session row exists but is
    past its idle or absolute timeout. Caller deletes the row + redirects."""
    reason: str  # 'idle' | 'absolute'
    session_id: str


def _now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# Cookie crypto
# ---------------------------------------------------------------------------

def sign_session_id(session_id: str) -> str:
    """Produce the cookie value. itsdangerous embeds a timestamp; we still
    validate timeouts against the DB row, so the signed timestamp is belt-
    and-braces."""
    return _signer.dumps(session_id)


def unsign_session_id(cookie_value: str) -> str | None:
    """Verify the signature. Returns the wrapped session_id, or None if the
    signature is invalid or older than the absolute timeout.

    Per §4.6 we don't log signature failures (bot noise). The downstream
    'session not found in DB' branch is where we log + record an auth_failure."""
    max_age_seconds = settings.SESSION_ABSOLUTE_TIMEOUT_DAYS * 86_400
    try:
        return _signer.loads(cookie_value, max_age=max_age_seconds)
    except BadSignature:
        return None


# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------

def issue_session(user_id: int, ip_address: str | None, user_agent: str | None) -> db.Session:
    """Mint a fresh session row. Caller is responsible for setting the
    cookie on the response."""
    return db.create_session(
        user_id=user_id,
        ip_address=ip_address,
        user_agent=user_agent,
        absolute_timeout_days=settings.SESSION_ABSOLUTE_TIMEOUT_DAYS,
    )


def load_active_session(session_id: str) -> db.Session | SessionExpired | None:
    """Resolve a signed cookie to its server-side session row, enforcing both
    timeouts.

    Returns:
      - Session  — valid; caller should touch_session and proceed
      - SessionExpired — row exists but past idle or absolute timeout; caller
        should delete + redirect
      - None     — no such session (stale / forged cookie); caller treats as
        unauthenticated (and per §4.6 records an auth_failure with reason
        'bad_password' — we treat stale cookies as bad creds for surface
        uniformity)
    """
    sess = db.get_session(session_id)
    if sess is None:
        return None

    now = _now_ms()
    if now >= sess.expires_at:
        return SessionExpired(reason="absolute", session_id=session_id)

    idle_window_ms = settings.SESSION_IDLE_TIMEOUT_DAYS * 86_400_000
    if now - sess.last_seen_at > idle_window_ms:
        return SessionExpired(reason="idle", session_id=session_id)

    return sess


def revoke_session(session_id: str) -> None:
    """DB-side invalidation. Use from /logout and from middleware when a
    session has timed out. Separate from the cookie-clearing call below
    because they're sometimes both needed and sometimes only one."""
    db.delete_session(session_id)


def touch_session(session_id: str) -> None:
    """Refresh last_seen_at. Called by the middleware on every authenticated
    request so the idle-timeout window slides forward (§4.6)."""
    db.touch_session(session_id)


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------

def set_session_cookie(response: Response, session_id: str) -> None:
    """Attach the signed session cookie to the response.

    secure=True relies on the terminator (Caddy in prod) actually serving
    HTTPS. In local dev over http://127.0.0.1, browsers will refuse to
    persist a Secure cookie — that's the intended behavior and the dev
    workflow runs through Caddy or via a localhost TLS cert."""
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=sign_session_id(session_id),
        max_age=settings.SESSION_ABSOLUTE_TIMEOUT_DAYS * 86_400,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    """Tell the browser to drop the cookie. Pair with revoke_session() in
    logout flows so the server-side row is gone too."""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
