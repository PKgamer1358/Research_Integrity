"""Promote or demote an account's role.

WHY THIS IS A SCRIPT AND NOT A BUTTON IN THE ADMIN PANEL. A web control that
can grant the admin role is reachable by whoever compromises one admin
session, and from there the privilege escalates itself — the first thing an
attacker does with an admin session is make a second admin account they
control. Running it on the host needs database credentials in addition to
whatever got them into the application, which is a genuinely separate
barrier.

It also solves the bootstrap problem: there is no admin to begin with, so the
first one cannot be created through an admin-only page.

Usage:
    python scripts/grant_admin.py someone@example.com
    python scripts/grant_admin.py someone@example.com --revoke
    python scripts/grant_admin.py --list
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.repositories import db  # noqa: E402
from app.services.auth_service import normalise_email  # noqa: E402


def list_accounts(conn) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT email, role, created_at, last_login_at "
            "  FROM app_user ORDER BY role DESC, created_at"
        )
        rows = cur.fetchall()

    if not rows:
        print("No accounts exist yet. Register one at /register first.")
        return 0

    print(f"{'role':<6}  {'email':<42}  {'joined':<12}  last sign-in")
    print("-" * 86)
    for email, role, created, last_login in rows:
        # Formatted BEFORE the f-string rather than inside it: a conditional
        # expression followed by a width spec parses the spec as part of the
        # expression, which printed a literal "<12" in this column.
        joined = str(created.date()) if created else "-"
        seen = str(last_login) if last_login else "never"
        print(f"{role:<6}  {email:<42}  {joined:<12}  {seen}")
    admins = sum(1 for r in rows if r[1] == "admin")
    print()
    print(f"{len(rows)} account(s), {admins} admin(s).")
    return 0


def set_role(conn, email: str, role: str) -> int:
    """Change one account's role.

    Uses connect_admin (root) rather than the application user, because
    migration 004 deliberately does not grant ric_app the ability to change
    roles — if the application could escalate its own privileges, the role
    column would not be a boundary.
    """
    email = normalise_email(email)

    with conn.cursor() as cur:
        cur.execute("SELECT user_id, role FROM app_user WHERE email = %s",
                    (email,))
        row = cur.fetchone()

    if row is None:
        print(f"ERROR: no account with that address.", file=sys.stderr)
        print("Register it at /register first, then run this again.",
              file=sys.stderr)
        return 1

    user_id, current = int(row[0]), row[1]
    if current == role:
        print(f"Already {role}. Nothing to do.")
        return 0

    with conn.cursor() as cur:
        cur.execute("UPDATE app_user SET role = %s WHERE user_id = %s",
                    (role, user_id))

        # Sessions are NOT invalidated on promotion, deliberately: the role is
        # read from the database on every request rather than from the session
        # cookie, so the change takes effect on the user's very next page load
        # with no sign-out needed. The same property is what makes a REVOKE
        # immediate, which matters more.
        cur.execute("SELECT COUNT(*) FROM user_session WHERE user_id = %s",
                    (user_id,))
        sessions = int(cur.fetchone()[0])

    print(f"Role changed: {current} -> {role}")
    if sessions:
        print(f"{sessions} open session(s); the change applies on their next "
              f"request, because the role is read per request rather than "
              f"from the cookie.")
    if role == "admin":
        print("The admin panel is at /admin.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Promote or demote an account's role")
    parser.add_argument("email", nargs="?", help="account email address")
    parser.add_argument("--revoke", action="store_true",
                        help="demote to the 'user' role instead of promoting")
    parser.add_argument("--list", action="store_true",
                        help="list accounts and their roles")
    args = parser.parse_args()

    if not args.list and not args.email:
        parser.error("give an email address, or --list")

    try:
        conn = db.connect_admin(autocommit=True)
    except Exception as exc:
        print(f"ERROR: cannot connect as root ({type(exc).__name__}). "
              f"Is MYSQL_ROOT_PASSWORD set and the container running?",
              file=sys.stderr)
        return 1

    try:
        if args.list:
            return list_accounts(conn)
        return set_role(conn, args.email,
                        "user" if args.revoke else "admin")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
