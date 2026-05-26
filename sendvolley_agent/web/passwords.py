from __future__ import annotations

# bcrypt wrappers used by the auth surface (login, change-password) and the
# reset-password CLI. Cost factor 12 per §4.6 — gives ~200ms per check on a
# CX23, which is the brute-force-resistance budget v1 buys at this threat-
# model bound. Don't lower without re-reading the threat model.
#
# All callers pass plaintext as `str`. We encode to UTF-8 here; bcrypt rejects
# any plaintext longer than 72 bytes, so we explicitly check up front to give
# a clean error rather than silent truncation.

import bcrypt

_BCRYPT_COST = 12
_BCRYPT_MAX_PLAINTEXT_BYTES = 72


class PasswordTooLong(ValueError):
    """Raised when a plaintext password exceeds bcrypt's 72-byte input limit.
    Surface to the user as 'choose a shorter password' (never silently truncate)."""


def _to_bytes(plaintext: str) -> bytes:
    encoded = plaintext.encode("utf-8")
    if len(encoded) > _BCRYPT_MAX_PLAINTEXT_BYTES:
        raise PasswordTooLong(
            f"Password too long ({len(encoded)} UTF-8 bytes); bcrypt accepts "
            f"at most {_BCRYPT_MAX_PLAINTEXT_BYTES}."
        )
    return encoded


def hash_password(plaintext: str) -> str:
    """Return a bcrypt hash string ready to persist to users.password_hash."""
    hashed = bcrypt.hashpw(_to_bytes(plaintext), bcrypt.gensalt(rounds=_BCRYPT_COST))
    return hashed.decode("utf-8")


def verify_password(plaintext: str, stored_hash: str) -> bool:
    """Constant-time compare. Returns False on any malformed-hash error so
    callers can treat 'wrong password' and 'corrupt stored hash' uniformly
    (both surface to the user as 'invalid credentials' per §4.6)."""
    try:
        return bcrypt.checkpw(_to_bytes(plaintext), stored_hash.encode("utf-8"))
    except (ValueError, PasswordTooLong):
        return False
