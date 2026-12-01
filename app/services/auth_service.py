"""Registration, login, logout and session resolution (docs/12 §2, §3).

Holds no SQL and makes no HTTP calls; it orchestrates user_repo and the
password primitives.

ENUMERATION RESISTANCE IS THE DESIGN CONSTRAINT HERE, not a feature bolted
on. docs/12 §2 requires register and login to behave identically whether or
not an account exists, so throughout this module the "no such account" path
is built to cost the same and say the same as the "wrong password" path. The
three ways that leaks, all of which are handled below:

  * the RESPONSE — "no such user" versus "wrong password" tells an attacker
    which emails are registered
  * the TIMING — a missing account returns in under a millisecond while a
    real one spends 370 ms in bcrypt, which is a reliable oracle even when
    the responses match
  * the SIDE EFFECTS — registering an existing email must not fail visibly
    differently from registering a new one
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime

from app.security.passwords import (
    PasswordPolicyError,
    dummy_verify,
    hash_password,
    new_session_token,
    token_fingerprint,
    validate_password,
    verify_password,
)

logger = logging.getLogger(__name__)

# docs/12 §2 session lifetimes.
SESSION_IDLE_DAYS = 7
SESSION_ABSOLUTE_DAYS = 30

# The cookie carrying the session token. The leading "__Host-" prefix is
# deliberately NOT used: it requires Secure, which local development over
# http://127.0.0.1 cannot satisfy, and a cookie name that silently fails to
# set in development is worse than a plain one.
SESSION_COOKIE_NAME = "ric_session"

MAX_EMAIL_LENGTH = 320          # matches app_user.email


class AuthError(Exception):
    """Base for authentication failures that are safe to show a user."""


class RegistrationError(AuthError):
    pass


class InvalidCredentials(AuthError):
    """Login failed. The message is deliberately the same for every cause."""

    def __init__(self) -> None:
        super().__init__(
            "That email and password combination did not match an account."
        )


@dataclass(frozen=True)
class CurrentUser:
    """The authenticated user for one request."""

    user_id: int
    public_id: str
    email: str
    display_name: str | None
    role: str
    is_email_verified: bool
    session_id: int
    session_created_at: datetime | None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def name_or_email(self) -> str:
        return self.display_name or self.email


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def normalise_email(email: str) -> str:
    """Trim and lower-case an email for storage and lookup.

    Lower-cased because app_user.email is UNIQUE and users do not remember
    the case they signed up with. The domain is genuinely case-insensitive;
    the local part technically is not, but no mail provider in practice
    distinguishes them, and treating them as different would let the same
    person register twice and then fail to log in.

    The local part is NOT otherwise canonicalised — no stripping of dots or
    +tags. That is Gmail-specific behaviour, and applying it generally would
    merge genuinely different addresses on other providers.
    """
    return (email or "").strip().casefold()[:MAX_EMAIL_LENGTH]


def looks_like_email(email: str) -> bool:
    """A deliberately loose check.

    Validating an email address with a regex is a famously bad idea; the only
    real test is sending to it. This rejects what cannot possibly be an
    address so the obvious typo is caught at the form, and leaves the rest to
    the eventual verification step.
    """
    if not email or len(email) > MAX_EMAIL_LENGTH:
        return False
    if email.count("@") != 1:
        return False
    local, _, domain = email.partition("@")
    if not local or not domain or "." not in domain:
        return False
    return not any(c.isspace() for c in email)


def hash_ip(ip: str | None, secret: str) -> str | None:
    """Hash an IP before it is stored (docs/12 §7.1, §7.2).

    Keyed with the application secret, not a bare digest. The IPv4 space is
    small enough to enumerate in seconds, so an unkeyed SHA-256 of an address
    is reversible by brute force and therefore still personal data.
    """
    if not ip:
        return None
    return hashlib.sha256(f"{secret}:{ip}".encode("utf-8")).hexdigest()


def _public_id() -> str:
    """A 26-character ULID-shaped public identifier.

    docs/12 §3 requires object ids to be unguessable rather than sequential,
    so nothing user-facing ever exposes app_user.user_id.
    """
    return ("U" + uuid.uuid4().hex.upper()).ljust(26, "0")[:26]


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register(conn, *, email: str, password: str,
             display_name: str | None = None) -> int | None:
    """Create an account. Returns the new user_id, or None if the email is taken.

    RETURNING None RATHER THAN RAISING is the enumeration-resistant shape.
    docs/12 §2 requires registration to look the same whether or not the
    address is already in use, so the caller shows the same "check your
    email" page either way and the response body carries no signal. Raising
    would tempt a caller into rendering a distinguishable error.

    Password policy is validated BEFORE the existence check, because a policy
    failure is about the password the user just typed and tells an attacker
    nothing about who is registered.
    """
    from app.repositories import user_repo

    email = normalise_email(email)
    if not looks_like_email(email):
        raise RegistrationError("Enter a valid email address.")

    # Raises PasswordPolicyError, which the caller surfaces verbatim.
    validate_password(password, email=email)

    display_name = (display_name or "").strip()[:255] or None

    if user_repo.email_exists(conn, email):
        # Spend the time a real registration would spend, so the duplicate
        # case is not faster than the new-account case.
        hash_password(password)
        logger.info("registration attempted for an existing address")
        return None

    return user_repo.create_user(
        conn,
        public_id=_public_id(),
        email=email,
        password_hash=hash_password(password),
        display_name=display_name,
    )


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

def login(conn, *, email: str, password: str, ip: str | None,
          user_agent: str | None, secret: str) -> tuple[str, int]:
    """Authenticate and open a session. Returns (raw token, user_id).

    Raises InvalidCredentials for every failure, with one message.

    The raw token is returned for the caller to put in a cookie and is NOT
    stored anywhere; only its fingerprint goes to the database.
    """
    from app.repositories import user_repo

    email = normalise_email(email)
    record = user_repo.find_by_email(conn, email)

    if record is None:
        # Burn one bcrypt verification so a missing account takes as long as a
        # real one. Without this the response time alone answers "is this
        # address registered", which is the thing the identical error message
        # exists to hide.
        dummy_verify()
        raise InvalidCredentials()

    if not verify_password(password, record.get("password_hash")):
        raise InvalidCredentials()

    token = new_session_token()
    user_id = int(record["user_id"])

    # Session FIXATION defence (docs/12 §2): the session is created fresh at
    # login with a token the client has never seen, rather than adopting any
    # identifier the request arrived with. Nothing pre-login is promoted.
    user_repo.create_session(
        conn,
        token_fingerprint=token_fingerprint(token),
        user_id=user_id,
        absolute_days=SESSION_ABSOLUTE_DAYS,
        ip_hash=hash_ip(ip, secret),
        user_agent=user_agent,
    )
    user_repo.touch_last_login(conn, user_id)
    return token, user_id


def logout(conn, token: str | None) -> bool:
    """Invalidate a session server-side. True if a session was removed.

    docs/12 §2: clearing the cookie is not logout. The row is deleted, so a
    copy of the cookie taken beforehand stops working immediately.
    """
    from app.repositories import user_repo

    if not token:
        return False
    return user_repo.delete_session(conn, token_fingerprint(token)) > 0


def resolve_session(conn, token: str | None) -> CurrentUser | None:
    """Turn a session cookie into a CurrentUser, or None.

    Returns None for an absent, unknown, expired or malformed token, all
    indistinguishably — the query applies both expiry rules, so there is no
    state where this function holds an expired session and has to decide what
    to do with it.

    Also sets @ric_user_id, which is what makes v_user_reports scope to this
    user at the database level. Doing it here rather than in each route means
    a new route cannot forget; and because the view yields zero rows when the
    variable is unset, forgetting shows an empty page rather than leaking.
    """
    from app.repositories import user_repo

    if not token:
        return None

    try:
        fingerprint = token_fingerprint(token)
    except (UnicodeEncodeError, AttributeError):
        # A cookie value that is not even ASCII cannot be one of our tokens.
        return None

    row = user_repo.find_live_session(conn, fingerprint,
                                      idle_days=SESSION_IDLE_DAYS)
    if row is None:
        user_repo.set_acting_user(conn, None)
        return None

    user_repo.touch_session(conn, int(row["session_id"]))
    user_repo.set_acting_user(conn, int(row["user_id"]))

    return CurrentUser(
        user_id=int(row["user_id"]),
        public_id=row["public_id"],
        email=row["email"],
        display_name=row.get("display_name"),
        role=row.get("role") or "user",
        is_email_verified=bool(row.get("is_email_verified")),
        session_id=int(row["session_id"]),
        session_created_at=row.get("created_at"),
    )


# ---------------------------------------------------------------------------
# Password change
# ---------------------------------------------------------------------------

def change_password(conn, *, user_id: int, current_password: str,
                    new_password: str, keep_token: str | None) -> None:
    """Change a password and invalidate every other session.

    Requires the current password even though the user is already
    authenticated: the session may be the attacker's, and without this check
    a stolen cookie converts into permanent account takeover.

    docs/12 §2 requires all sessions to be invalidated on success. The current
    one is kept, because signing the user out of the browser they are using to
    secure their account is hostile; every other session goes, which is the
    point if one of them belongs to somebody else.
    """
    from app.repositories import user_repo

    record = user_repo.find_credentials_by_id(conn, user_id)
    if record is None:
        raise InvalidCredentials()

    if not verify_password(current_password, record.get("password_hash")):
        raise InvalidCredentials()

    validate_password(new_password, email=record.get("email"))
    user_repo.update_password_hash(conn, user_id, hash_password(new_password))

    fingerprint = token_fingerprint(keep_token) if keep_token else None
    revoked = user_repo.delete_sessions_for_user(
        conn, user_id, except_fingerprint=fingerprint
    )
    logger.info("password changed; %d other session(s) revoked", revoked)


# ---------------------------------------------------------------------------
# CSRF (threat T9)
# ---------------------------------------------------------------------------

CSRF_SESSION_KEY = "csrf_token"


def issue_csrf_token(flask_session) -> str:
    """Return this browser session's CSRF token, minting one if needed.

    Stored in Flask's signed cookie session, which is the right place for it:
    it has to be readable by the page being rendered and must not be
    guessable by another origin. The signature stops a third party forging
    the cookie, and SameSite=Lax stops the cookie being sent on a
    cross-site form POST in the first place — this token is the defence for
    the cases SameSite does not cover.
    """
    token = flask_session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        flask_session[CSRF_SESSION_KEY] = token
    return token


def csrf_token_valid(flask_session, submitted: str | None) -> bool:
    """Constant-time comparison against the session's token."""
    from app.security.passwords import tokens_equal

    expected = flask_session.get(CSRF_SESSION_KEY)
    if not expected or not submitted:
        return False
    return tokens_equal(expected, submitted)
