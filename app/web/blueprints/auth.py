"""Registration, login and logout (docs/12 §2).

docs/04 §3: no SQL, no outbound HTTP. Validates input, calls a service,
renders.

EVERY FAILURE PATH HERE SAYS THE SAME THING. docs/12 §2 requires register and
login to be indistinguishable whether or not an account exists, so this module
never renders "no such user", never renders "that email is already taken", and
never redirects differently based on whether a lookup found something.
"""

from __future__ import annotations

import logging

from flask import (
    Blueprint,
    flash,
    g,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.security.passwords import PasswordPolicyError
from app.services import auth_service
from app.services.auth_service import (
    AuthError,
    InvalidCredentials,
    RegistrationError,
)
from app.web.guards import safe_redirect_target

logger = logging.getLogger(__name__)

auth = Blueprint("auth", __name__)

# Login throttling (docs/12 §2, docs/11 §3.1). Per-IP AND per-account: per-IP
# alone lets a botnet spread attempts across addresses, and per-account alone
# lets one host work through a list of accounts.
MAX_ATTEMPTS_PER_ACCOUNT = 10
MAX_ATTEMPTS_PER_IP = 30
THROTTLE_WINDOW_SECONDS = 900          # 15 minutes


def _client_ip() -> str:
    """The client address.

    X-Forwarded-For is deliberately NOT trusted: no reverse proxy is deployed
    yet (docs/14), so the header is entirely client-controlled and reading it
    would let an attacker defeat per-IP throttling by sending a different
    value each request. When a proxy exists this becomes ProxyFix with an
    explicit hop count.
    """
    return request.remote_addr or "0.0.0.0"


def _throttled(email: str) -> bool:
    """Whether this login attempt should be refused before touching bcrypt.

    Redis-backed so the counters are shared across workers, and checked
    BEFORE the password is verified so a throttled attempt costs no CPU —
    bcrypt at cost 12 is ~370 ms, which is itself a denial-of-service lever
    if attempts are unlimited.

    DEGRADES OPEN, and that is a real trade-off rather than an oversight:
    with Redis down, logins keep working and brute-force protection is gone.
    The alternative — refusing all logins when the cache is unreachable —
    converts a cache outage into a total outage, and for this project an
    available service with a 12-character minimum password is the better
    bargain. docs/12 §12 records it as a known gap.
    """
    from app.repositories import db

    client = db.redis_client()
    if client is None:
        logger.warning("login throttling unavailable: no Redis")
        return False

    keys = [
        (f"ric:login:ip:{_client_ip()}", MAX_ATTEMPTS_PER_IP),
        (f"ric:login:acct:{email}", MAX_ATTEMPTS_PER_ACCOUNT),
    ]
    try:
        for key, limit in keys:
            count = client.incr(key)
            if count == 1:
                client.expire(key, THROTTLE_WINDOW_SECONDS)
            if count > limit:
                return True
    except Exception as exc:
        logger.warning("login throttling failed: %s", type(exc).__name__)
        return False
    return False


def _clear_throttle(email: str) -> None:
    """Reset counters after a successful login.

    So a user who mistypes several times and then succeeds is not left near
    the limit — the counter exists to slow down guessing, and a correct
    password is evidence this was not guessing.
    """
    from app.repositories import db

    client = db.redis_client()
    if client is None:
        return
    try:
        client.delete(f"ric:login:ip:{_client_ip()}",
                      f"ric:login:acct:{email}")
    except Exception:
        pass


def _set_session_cookie(response, token: str):
    """Attach the session cookie with the flags docs/12 §2 requires."""
    cfg = _config()
    response.set_cookie(
        auth_service.SESSION_COOKIE_NAME,
        token,
        max_age=auth_service.SESSION_ABSOLUTE_DAYS * 24 * 3600,
        httponly=True,
        secure=cfg.session_cookie_secure,
        samesite="Lax",
        path="/",
    )
    return response


def _config():
    from flask import current_app

    return current_app.config["RIC"]


def _connect_or_503():
    from flask import abort

    from app.repositories import db

    try:
        return db.connect(autocommit=True)
    except Exception as exc:
        logger.error("auth: no database (%s)", type(exc).__name__)
        abort(503)


# ---------------------------------------------------------------------------
# Register
# ---------------------------------------------------------------------------

@auth.route("/register", methods=["GET", "POST"])
def register():
    if g.current_user is not None:
        return redirect(url_for("account.view"))

    if request.method == "GET":
        return render_template("register.html")

    email = request.form.get("email", "")
    password = request.form.get("password", "")
    display_name = request.form.get("display_name", "")
    consent = request.form.get("privacy_consent")

    # docs/12 §7.3: consent by clear affirmative action, never pre-ticked.
    if not consent:
        return render_template(
            "register.html", email=email, display_name=display_name,
            error="Please confirm you have read how your data is handled.",
        ), 400

    conn = _connect_or_503()
    try:
        user_id = auth_service.register(
            conn, email=email, password=password, display_name=display_name,
        )
    except (PasswordPolicyError, RegistrationError) as exc:
        # Safe to show: both are about what the user just typed, and neither
        # reveals whether the address is registered.
        return render_template(
            "register.html", email=email, display_name=display_name,
            error=str(exc),
        ), 400
    finally:
        conn.close()

    # IDENTICAL RESPONSE whether or not the address was already in use
    # (docs/12 §2). register() returns None for a duplicate, and this branch
    # deliberately does not distinguish it: an attacker submitting a list of
    # addresses learns nothing about which are registered.
    #
    # Nothing is auto-signed-in, because that WOULD distinguish them.
    if user_id is None:
        logger.info("registration: duplicate address, generic response sent")
    return render_template("register_done.html", email=email)


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

def _default_home_endpoint(user) -> str:
    """Return the role-appropriate landing endpoint for an authenticated user."""
    if user is not None and getattr(user, "is_admin", False):
        return "admin.health"
    return "public.dashboard"


def _post_login_redirect(next_target: str | None, user) -> str:
    """Resolve safe post-login redirect, defaulting to the user's role dashboard."""
    fallback = _default_home_endpoint(user)
    if next_target in (None, "", "/"):
        return url_for(fallback)
    return safe_redirect_target(next_target, fallback)


@auth.route("/login", methods=["GET", "POST"])
def login():
    next_target = request.args.get("next") or request.form.get("next")

    if g.current_user is not None:
        return redirect(_post_login_redirect(next_target, g.current_user))

    if request.method == "GET":
        return render_template("login.html", next=next_target)

    email = auth_service.normalise_email(request.form.get("email", ""))
    password = request.form.get("password", "")

    if _throttled(email):
        # Never a permanent lockout (docs/12 §2) — the counter expires on its
        # own, so an attacker cannot use this to deny a real user access.
        logger.warning("login throttled")
        return render_template(
            "login.html", next=next_target,
            error="Too many attempts. Wait a few minutes and try again.",
        ), 429

    conn = _connect_or_503()
    logged_in_user = None
    try:
        token, _user_id = auth_service.login(
            conn, email=email, password=password,
            ip=_client_ip(), user_agent=request.headers.get("User-Agent"),
            secret=_config().secret_key,
        )
        logged_in_user = auth_service.resolve_session(conn, token)
    except InvalidCredentials as exc:
        return render_template(
            "login.html", next=next_target, email=request.form.get("email", ""),
            error=str(exc),
        ), 401
    except AuthError:
        return render_template(
            "login.html", next=next_target,
            error="Could not sign you in. Try again.",
        ), 400
    finally:
        conn.close()

    _clear_throttle(email)

    # Session ROTATION on privilege change (docs/12 §2): the Flask session is
    # cleared so the CSRF token minted while anonymous is not carried into
    # the authenticated session. The server-side session is new by
    # construction — auth_service.login always inserts a fresh row — so there
    # is no pre-login identifier to fixate on.
    session.clear()

    response = make_response(
        redirect(_post_login_redirect(next_target, logged_in_user))
    )
    return _set_session_cookie(response, token)


# ---------------------------------------------------------------------------
# Logout
# ---------------------------------------------------------------------------

@auth.route("/logout", methods=["POST"])
def logout():
    """POST only, and CSRF-checked.

    A GET /logout can be triggered by any third-party page embedding an image
    at that URL, which is a small but real nuisance — and a logout link that
    a prefetcher can follow signs people out while they are reading.
    """
    token = getattr(g, "session_token", None)

    if token:
        conn = _connect_or_503()
        try:
            auth_service.logout(conn, token)
        finally:
            conn.close()

    session.clear()
    response = make_response(redirect(url_for("auth.login")))
    # delete_cookie must repeat path and the security flags, or the browser
    # may treat it as a different cookie and leave the original in place.
    response.delete_cookie(
        auth_service.SESSION_COOKIE_NAME, path="/",
        httponly=True, secure=_config().session_cookie_secure,
        samesite="Lax",
    )
    flash("You are signed out.", "info")
    return response
