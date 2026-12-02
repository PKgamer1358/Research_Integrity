"""Per-request authentication and CSRF enforcement (docs/12 §2, §3, T9).

Named guards.py rather than security.py: the primitives live in the
`app/security/` package that docs/04 lays out, and two modules called
security would make every import ambiguous at a glance. What is here is
the Flask-layer enforcement — before_request hooks and the login_required
decorator — which belongs in web/ per docs/04 §3.

Two app-wide hooks, both written so that the SAFE outcome is the default:

  * load_current_user puts the authenticated user on `g`, or None. Anything
    that goes wrong — no cookie, unknown token, expired session, database
    unreachable — produces None, which means "not signed in". There is no
    path through this file where a failure results in being treated as
    authenticated.

  * enforce_csrf rejects any state-changing request without a valid token.
    It works from a DENY-BY-DEFAULT list: every POST is checked unless its
    endpoint is explicitly exempt, so a new form added later is protected
    without anyone remembering to protect it.

CSRF was threat T9 in docs/12 §1 with nothing implemented against it. The
existing /check form had no protection at all, which mattered less when
nothing was authenticated and matters a great deal now that a session cookie
exists and /account can delete everything a user has.
"""

from __future__ import annotations

import logging

from flask import abort, g, jsonify, redirect, request, session, url_for

from app.services import auth_service

logger = logging.getLogger(__name__)

# Methods that can change state. GET and HEAD must never do so, which is why
# they are absent rather than merely untested.
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Endpoints exempt from CSRF, with the reason each one is safe.
#
# Kept as an explicit allowlist because the alternative — checking only the
# endpoints someone remembered to mark — fails silently and invisibly the
# first time a form is added.
CSRF_EXEMPT_ENDPOINTS = frozenset({
    # Nothing yet. The NL query console posts but runs on a read-only
    # connection and writes nothing; it is still checked, because "it cannot
    # write" is an argument about blast radius, not about whether a third
    # party should be able to drive it with the user's cookie.
})


def load_current_user() -> None:
    """Resolve the session cookie into g.current_user, or None.

    Runs before every request, including static files, so it is written to be
    cheap when there is no cookie: a request with no session token does no
    database work at all.
    """
    g.current_user = None
    g.session_token = None

    token = request.cookies.get(auth_service.SESSION_COOKIE_NAME)
    if not token:
        return

    from app.repositories import db

    try:
        conn = db.connect(autocommit=True)
    except Exception as exc:
        # A database outage must read as "not signed in", never as a bypass.
        # Pages that need a user will redirect to login; pages that do not
        # carry on. The alternative — treating an unverifiable cookie as
        # valid — would turn a database blip into an authentication bypass.
        logger.error("cannot resolve session: no database (%s)",
                     type(exc).__name__)
        return

    try:
        g.current_user = auth_service.resolve_session(conn, token)
        if g.current_user is not None:
            g.session_token = token
    except Exception as exc:
        logger.error("session resolution failed: %s", type(exc).__name__)
        g.current_user = None
    finally:
        conn.close()


def enforce_csrf() -> None:
    """Reject a state-changing request without a valid CSRF token (T9).

    Deny by default: every unsafe method is checked unless its endpoint is in
    CSRF_EXEMPT_ENDPOINTS.

    403 rather than a redirect, because a failed CSRF check means the request
    did not come from our own form, and the right answer to that is to refuse
    it rather than to help the sender try again.
    """
    if request.method not in UNSAFE_METHODS:
        return
    if request.endpoint in CSRF_EXEMPT_ENDPOINTS:
        return
    # Unmatched routes have no endpoint; let routing produce the 404.
    if request.endpoint is None:
        return

    submitted = (request.form.get("csrf_token")
                 or request.headers.get("X-CSRF-Token"))
    if not auth_service.csrf_token_valid(session, submitted):
        logger.warning("CSRF rejection on %s", request.endpoint)
        abort(403)


def login_required(view):
    """Redirect to the login page, remembering where the user was going.

    `next` is passed as a path and validated on the way back out
    (safe_redirect_target), because an unvalidated next parameter is an open
    redirect: an attacker sends ?next=https://evil.example, the user logs in
    on the real site, and is then handed to a convincing fake.
    """
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        if getattr(g, "current_user", None) is None:
            return redirect(url_for("auth.login", next=request.full_path))
        return view(*args, **kwargs)

    return wrapped


def safe_redirect_target(candidate: str | None, fallback_endpoint: str) -> str:
    """Return `candidate` only if it is a path on this site.

    Rejects anything with a scheme or network location, and anything not
    starting with a single '/'. The '//' case matters specifically:
    "//evil.example/x" is a protocol-relative URL that a browser treats as
    another origin, while a naive check for a leading '/' accepts it.
    """
    from urllib.parse import urlparse

    if not candidate:
        return url_for(fallback_endpoint)
    if not candidate.startswith("/") or candidate.startswith("//"):
        return url_for(fallback_endpoint)

    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        return url_for(fallback_endpoint)
    return candidate


AUTH_EXEMPT_ENDPOINTS = frozenset({
    "auth.login",
    "auth.register",
    "auth.logout",
    "static",
    "healthz",
})


def require_auth_by_default():
    """Enforce login-first access across all protected routes."""
    if request.endpoint is None or request.endpoint in AUTH_EXEMPT_ENDPOINTS:
        return None
    if getattr(g, "current_user", None) is not None:
        return None
    if (
        request.path.endswith("/status")
        or request.path.endswith("/graph-data")
        or request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    ):
        return jsonify({"error": "Authentication required"}), 401
    next_path = request.full_path if request.query_string else request.path
    return redirect(url_for("auth.login", next=next_path))


def register_security(app) -> None:
    """Install the hooks and the template helpers."""
    app.before_request(load_current_user)
    app.before_request(enforce_csrf)
    app.before_request(require_auth_by_default)

    @app.after_request
    def prevent_protected_page_caching(response):
        """Prevent browser Back button from showing cached protected pages after logout."""
        if request.endpoint != "static" and response.mimetype in ("text/html", "application/json"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    @app.context_processor
    def inject_auth():
        """current_user and csrf_token for every template.

        csrf_token is a callable rather than a value so a token is minted only
        for pages that actually render a form — a GET of a read-only page
        should not be setting a session cookie it has no use for.
        """
        return {
            "current_user": getattr(g, "current_user", None),
            "csrf_token": lambda: auth_service.issue_csrf_token(session),
        }
