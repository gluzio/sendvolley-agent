from __future__ import annotations

# SQL-backed login rate limiter (§4.6). Counts auth_failures rows for an IP
# within the trailing window; rejects once over threshold.
#
# Trade-offs (intentional):
#   - SQLite, not Redis. v1 traffic is one operator + bots. The query is O(1)
#     given idx_auth_failures_ip_created. Move to Redis if it ever shows up
#     in a profile, which it won't.
#   - Per-IP, not per-username. A user behind CGNAT could lock out neighbours
#     in principle; in practice this is one user per VPS so it's a non-issue.
#   - Counts all auth_failures (bad_password + no_such_user + rate_limited).
#     Including rate_limited rows means a slammer's continuing attempts
#     extend their own lockout — a feature, not a bug.

import logging

from sendvolley_agent import db
from sendvolley_agent.config import settings

logger = logging.getLogger(__name__)


def is_rate_limited(ip_address: str) -> bool:
    """True iff this IP has reached LOGIN_RATE_LIMIT_ATTEMPTS failures within
    the trailing LOGIN_RATE_LIMIT_WINDOW_MINUTES. Caller routes a True to a
    429 + 'too many attempts' response (§4.6), and SHOULD also call
    record_rate_limited_attempt so the lockout self-extends."""
    window_ms = settings.LOGIN_RATE_LIMIT_WINDOW_MINUTES * 60_000
    count = db.count_recent_auth_failures_for_ip(ip_address, window_ms)
    return count >= settings.LOGIN_RATE_LIMIT_ATTEMPTS


def record_rate_limited_attempt(ip_address: str, attempted_username: str | None) -> None:
    """Log a rejected-because-rate-limited attempt so the lockout self-extends
    (per the design note above)."""
    db.record_auth_failure(
        attempted_username=attempted_username,
        ip_address=ip_address,
        reason="rate_limited",
    )
    logger.warning(
        "rate_limited",
        extra={"ip": ip_address, "attempted_username": attempted_username or ""},
    )
