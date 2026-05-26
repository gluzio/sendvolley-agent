from __future__ import annotations

# Session-validating ASGI middleware. Anything not in PUBLIC_PATHS requires a
# valid session, with one extra hop: a user with must_change_password=1 is
# redirected to /change-password no matter what they asked for (except logout,
# which we always honour).
#
# Routes are simpler for it: they read `request.state.user` and trust the
# middleware did its job.

import logging
from typing import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from sendvolley_agent import db
from sendvolley_agent.web import sessions

logger = logging.getLogger(__name__)

# Paths the middleware does NOT touch. /login serves both the form and POSTs.
# /logout has to work even with a stale/expired cookie. /healthz stays open so
# Caddy + uptime monitors can probe without credentials. Static assets, if and
# when we add any, would go here too.
PUBLIC_PATHS: frozenset[str] = frozenset({"/login", "/logout", "/healthz"})

# Transitional: the v0.1 Twilio webhook authenticates via HMAC, not cookies
# (§4.4 legacy path). Removed when the Twilio code is cut over per §12.
_LEGACY_TWILIO_PATHS: frozenset[str] = frozenset({"/whatsapp"})

_EXEMPT_PATHS: frozenset[str] = PUBLIC_PATHS | _LEGACY_TWILIO_PATHS

# Loopback hosts whose X-Forwarded-For headers we trust. The trusted proxy on
# the VPS is always Caddy on localhost (§4.2). Any other source is untrusted —
# accepting its XFF would let a hostile client evade per-IP rate limiting.
_TRUSTED_PROXY_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})


def get_client_ip(request: Request) -> str:
    """Resolve the originating client IP.

    Returns the first X-Forwarded-For entry IFF the immediate peer is a
    trusted loopback proxy (Caddy in our deployment); otherwise returns the
    direct peer. Returns 'unknown' only if both sources are absent."""
    direct = request.client.host if request.client else None
    if direct in _TRUSTED_PROXY_HOSTS:
        xff = request.headers.get("X-Forwarded-For")
        if xff:
            # XFF is a comma-separated list; first entry is the original client.
            first = xff.split(",", 1)[0].strip()
            if first:
                return first
    return direct or "unknown"


def _login_redirect(request: Request, expired_cookie: bool = False) -> Response:
    """RedirectResponse to /login. If `expired_cookie`, also clear the cookie
    so the browser stops sending stale state on subsequent requests."""
    response = RedirectResponse(url="/login", status_code=303)
    if expired_cookie:
        sessions.clear_session_cookie(response)
    return response


class SessionAuthMiddleware(BaseHTTPMiddleware):
    """Enforces §4.6 auth on every non-public request."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        path = request.url.path
        if path in _EXEMPT_PATHS:
            return await call_next(request)

        cookie_value = request.cookies.get(sessions.SESSION_COOKIE_NAME)
        if not cookie_value:
            return _login_redirect(request)

        session_id = sessions.unsign_session_id(cookie_value)
        if session_id is None:
            # Bad signature — bot noise per §4.6, do not log.
            return _login_redirect(request, expired_cookie=True)

        resolved = sessions.load_active_session(session_id)
        ip = get_client_ip(request)

        if resolved is None:
            # Stale cookie (session row gone). Per §4.6 we record this as an
            # auth_failure (reason='bad_password') so the surface is uniform —
            # forged session cookies count toward the rate limit too.
            db.record_auth_failure(
                attempted_username=None,
                ip_address=ip,
                reason="bad_password",
            )
            logger.warning(
                "session_unknown",
                extra={"ip": ip, "path": path},
            )
            return _login_redirect(request, expired_cookie=True)

        if isinstance(resolved, sessions.SessionExpired):
            sessions.revoke_session(resolved.session_id)
            logger.info(
                "session_expired",
                extra={"ip": ip, "reason": resolved.reason, "path": path},
            )
            return _login_redirect(request, expired_cookie=True)

        user = db.get_user_by_id(resolved.user_id)
        if user is None:
            # User row deleted out from under a live session. Treat as logout.
            sessions.revoke_session(resolved.id)
            logger.warning(
                "session_user_missing",
                extra={"ip": ip, "user_id": resolved.user_id},
            )
            return _login_redirect(request, expired_cookie=True)

        # Force first-login password change (§4.6). /change-password and /logout
        # are exempt so the user can actually complete the flow or bail out.
        if user.must_change_password and path not in ("/change-password",):
            return RedirectResponse(url="/change-password", status_code=303)

        sessions.touch_session(resolved.id)
        request.state.user = user
        request.state.session = resolved
        return await call_next(request)
