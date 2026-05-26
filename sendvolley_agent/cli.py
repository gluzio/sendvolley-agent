from __future__ import annotations

# Operator CLI. Single subcommand in v1: reset-password.
#
# Per §4.6, password reset in v1 is via VPS CLI:
#
#   sudo -u sendvolley python -m sendvolley_agent.cli reset-password <new>
#
# Called by the operator (you) via SSH when a client forgets their password.
# Connects to the same SQLite DB the FastAPI process uses, updates the hash,
# clears must_change_password. No email infrastructure required for v1.

import argparse
import sys

from sendvolley_agent import db
from sendvolley_agent.web import passwords


_MIN_PASSWORD_LEN = 12  # matches INITIAL_ADMIN_PASSWORD validator (§11.10)


def _cmd_reset_password(new_password: str) -> int:
    """Rotate the single user's password. Returns the exit code."""
    if len(new_password) < _MIN_PASSWORD_LEN:
        print(
            f"error: new password must be at least {_MIN_PASSWORD_LEN} characters",
            file=sys.stderr,
        )
        return 2

    # v1 always has exactly one user row (§4.6). Look it up rather than hard-
    # coding INITIAL_ADMIN_USERNAME because the operator may have rotated the
    # username separately.
    row = db._connect().execute(
        "SELECT id, username FROM users ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        print(
            "error: no user row found. Has the install script run yet?",
            file=sys.stderr,
        )
        return 3

    try:
        new_hash = passwords.hash_password(new_password)
    except passwords.PasswordTooLong as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    db.update_user_password(row["id"], new_hash)
    print(f"ok: password reset for user {row['username']!r} (id={row['id']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sendvolley-agent",
        description="SendVolley agent operator CLI.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    reset = sub.add_parser(
        "reset-password",
        help="Rotate the single user's login password.",
    )
    reset.add_argument(
        "new_password",
        help=f"New password (at least {_MIN_PASSWORD_LEN} characters).",
    )

    args = parser.parse_args(argv)

    if args.cmd == "reset-password":
        return _cmd_reset_password(args.new_password)

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
