from __future__ import annotations

# /login, /logout, /change-password endpoints (§4.6).
#
# Middleware (web/middleware.py) handles the auth/session validation for
# anything that ISN'T in PUBLIC_PATHS — these handlers only run their own
# business logic and trust the middleware for everything else.
#
# Generic error messages are deliberate: never differentiate 'no such user'
# from 'wrong password' in the response (timing or content) per §4.6.

import logging
from pathlib import Path

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from sendvolley_agent import db
from sendvolley_agent.config import settings
from sendvolley_agent.web import passwords, rate_limit, sessions
from sendvolley_agent.web.middleware import get_client_ip

logger = logging.getLogger(__name__)

router = APIRouter()

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

_GENERIC_LOGIN_ERROR = "Invalid username or password."
_RATE_LIMITED_MESSAGE = "Too many attempts. Try again in a few minutes."
_USER_AGENT_MAX_LEN = 256  # truncate before storing; bots send pathological lengths


def _truncate_ua(ua: str | None) -> str | None:
    if ua is None:
        return None
    return ua[:_USER_AGENT_MAX_LEN]


# ---------------------------------------------------------------------------
# Root
# ---------------------------------------------------------------------------

@router.get("/", include_in_schema=False)
async def root() -> Response:
    """Always-redirect to /chat. The middleware then decides whether to send
    them to /login or /change-password."""
    return RedirectResponse(url="/chat", status_code=status.HTTP_303_SEE_OTHER)


# ---------------------------------------------------------------------------
# /login
# ---------------------------------------------------------------------------

@router.get("/login", include_in_schema=False)
async def login_get(request: Request) -> Response:
    return templates.TemplateResponse(
        request,
        "login.html",
        {"client_name": settings.CLIENT_NAME},
    )


@router.post("/login", include_in_schema=False)
async def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
) -> Response:
    ip = get_client_ip(request)
    ua = _truncate_ua(request.headers.get("user-agent"))

    # Rate-limit check first — cheaper than bcrypt and stops brute-force
    # before we burn CPU.
    if rate_limit.is_rate_limited(ip):
        rate_limit.record_rate_limited_attempt(ip, username)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "client_name": settings.CLIENT_NAME,
                "error": _RATE_LIMITED_MESSAGE,
                "username_prefill": username,
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    user = db.get_user_by_username(username)
    if user is None:
        db.record_auth_failure(
            attempted_username=username, ip_address=ip, reason="no_such_user",
        )
        logger.warning(
            "login_failed",
            extra={"reason": "no_such_user", "ip": ip, "attempted_username": username},
        )
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "client_name": settings.CLIENT_NAME,
                "error": _GENERIC_LOGIN_ERROR,
                "username_prefill": username,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    if not passwords.verify_password(password, user.password_hash):
        db.record_auth_failure(
            attempted_username=username, ip_address=ip, reason="bad_password",
        )
        logger.warning(
            "login_failed",
            extra={"reason": "bad_password", "ip": ip, "attempted_username": username},
        )
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "client_name": settings.CLIENT_NAME,
                "error": _GENERIC_LOGIN_ERROR,
                "username_prefill": username,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    # Success — mint session, set cookie, redirect.
    sess = sessions.issue_session(user.id, ip_address=ip, user_agent=ua)
    target = "/change-password" if user.must_change_password else "/chat"
    response = RedirectResponse(url=target, status_code=status.HTTP_303_SEE_OTHER)
    sessions.set_session_cookie(response, sess.id)
    logger.info(
        "login_success",
        extra={
            "user_id": user.id, "ip": ip,
            "must_change_password": user.must_change_password,
        },
    )
    return response


# ---------------------------------------------------------------------------
# /logout
# ---------------------------------------------------------------------------

@router.get("/logout", include_in_schema=False)
async def logout(request: Request) -> Response:
    """Always succeeds — clears whatever cookie/session is around and redirects.
    GET (per the brief's 'logout link') is acceptable here because the worst
    case for cross-site click-through is 'user gets logged out', not data
    loss; SameSite=Lax also blocks the most common CSRF vectors."""
    cookie_value = request.cookies.get(sessions.SESSION_COOKIE_NAME)
    user_id: int | None = None
    if cookie_value:
        session_id = sessions.unsign_session_id(cookie_value)
        if session_id:
            sess = db.get_session(session_id)
            if sess:
                user_id = sess.user_id
            sessions.revoke_session(session_id)
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    sessions.clear_session_cookie(response)
    if user_id is not None:
        logger.info("logout", extra={"user_id": user_id})
    return response


# ---------------------------------------------------------------------------
# /change-password
# ---------------------------------------------------------------------------

@router.get("/change-password", include_in_schema=False)
async def change_password_get(request: Request) -> Response:
    user = request.state.user
    return templates.TemplateResponse(
        request,
        "change_password.html",
        {"must_change": user.must_change_password},
    )


@router.post("/change-password", include_in_schema=False)
async def change_password_post(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
) -> Response:
    user = request.state.user
    ctx = {"must_change": user.must_change_password}

    def _err(message: str) -> Response:
        return templates.TemplateResponse(
            request, "change_password.html",
            {**ctx, "error": message},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if not passwords.verify_password(current_password, user.password_hash):
        # No auth_failures row here: this is not a login attempt, and we
        # don't want the in-progress user to lock themselves out of /login
        # by mistyping their current password during a rotation.
        logger.warning("change_password_bad_current", extra={"user_id": user.id})
        return _err("Current password is incorrect.")

    if new_password != confirm_password:
        return _err("New password and confirmation don't match.")

    if len(new_password) < 12:
        return _err("New password must be at least 12 characters.")

    if new_password == current_password:
        return _err("New password must be different from the current one.")

    try:
        new_hash = passwords.hash_password(new_password)
    except passwords.PasswordTooLong as e:
        return _err(str(e))

    db.update_user_password(user.id, new_hash)
    logger.info("password_changed", extra={"user_id": user.id})
    return RedirectResponse(url="/chat", status_code=status.HTTP_303_SEE_OTHER)


# ---------------------------------------------------------------------------
# /chat — read-only history view (Phase B' commit 2/10).
# The input form + streaming JS land in later commits.
# ---------------------------------------------------------------------------

@router.get("/chat", include_in_schema=False)
async def chat_get(request: Request) -> Response:
    user = request.state.user
    messages = db.load_conversation_history(settings.CLIENT_ID)
    return templates.TemplateResponse(
        request,
        "chat.html",
        {
            "user": user,
            "client_name": settings.CLIENT_NAME,
            "messages": messages,
        },
    )
