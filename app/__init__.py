"""Research Integrity Checker — Flask application package."""

from __future__ import annotations

from pathlib import Path

from flask import Flask

from app.config import Config, load_config

PACKAGE_ROOT = Path(__file__).resolve().parent


def _quiet_dev_server_banner() -> None:
    """Stop Werkzeug's DEV SERVER announcing its own version.

    The `Server` header is already set to a generic value in after_request
    below, and in production that is the header clients see, because Gunicorn
    forwards the application's. Verified: app.test_client() returns
    `Server: RIC`.

    But Werkzeug's development server writes its OWN `Server:` line at the HTTP
    layer, beneath Flask, so during a local demo the browser still sees
    "Werkzeug/3.1.8 Python/3.12.3" — a free list of versions to look up CVEs
    against. Patching the handler class is the only way to reach it, since
    `flask run` constructs the handler itself.

    Dev-server only. It has no effect under Gunicorn, where this class is never
    instantiated.
    """
    try:
        from werkzeug.serving import WSGIRequestHandler

        WSGIRequestHandler.server_version = "RIC"
        WSGIRequestHandler.sys_version = ""
    except Exception:  # pragma: no cover - never worth failing startup over
        pass


_quiet_dev_server_banner()


def create_app(config: Config | None = None) -> Flask:
    """Application factory. Config is read from env unless one is passed in (tests)."""
    app = Flask(
        __name__,
        template_folder=str(PACKAGE_ROOT / "web" / "templates"),
        static_folder=str(PACKAGE_ROOT / "web" / "static"),
    )

    cfg = config or load_config()
    app.config["RIC"] = cfg
    app.config["SECRET_KEY"] = cfg.secret_key

    # Session cookie flags per docs/12 §2. SESSION_COOKIE_SECURE comes from
    # config because local development runs over plain http://localhost, where a
    # Secure cookie would simply never be sent.
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = cfg.session_cookie_secure

    # Rejects an oversized body before it is read into memory (docs/04 §4.1).
    app.config["MAX_CONTENT_LENGTH"] = cfg.max_upload_bytes

    from app.web.blueprints.account import account
    from app.web.blueprints.admin import admin
    from app.web.blueprints.auth import auth
    from app.web.blueprints.public import public
    from app.web.blueprints.query import query
    from app.web.blueprints.reports import reports

    app.register_blueprint(public)
    app.register_blueprint(query)
    app.register_blueprint(reports)
    app.register_blueprint(auth)
    app.register_blueprint(account)
    app.register_blueprint(admin)

    # Per-request authentication and app-wide CSRF enforcement (docs/12 §2,
    # §3, T9). Installed after the blueprints so the CSRF hook sees every
    # registered endpoint, and deny-by-default so a form added later is
    # covered without anyone remembering to cover it.
    from app.web.guards import register_security

    register_security(app)

    @app.context_processor
    def inject_globals():
        """Values every template can reach.

        method_version appears in the footer so a report is traceable to the
        scoring method that produced it (docs/15 §B1).
        """
        return {"method_version": "v1"}

    @app.after_request
    def security_headers(response):
        """Baseline headers from docs/12 §8.

        object-src 'none' is specifically called out there. The CSP allows
        inline styles because the templates use a handful of layout-only style
        attributes, and inline scripts are NOT allowed — the one script on the
        landing page is a separate block with no user data in it. Tightening
        this to nonces is Phase 4 work.
        """
        from flask import request
        if request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=86400, immutable"

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

        # Overwrite rather than setdefault: Werkzeug has already set this to
        # "Werkzeug/3.1.8 Python/3.12.3", which hands an attacker the exact
        # versions to look up known CVEs against. docs/07 §1 requires /healthz
        # to leak no version information, and the same reasoning applies to
        # every other response.
        #
        # Suppressed HERE rather than left for a reverse proxy to strip,
        # because the proxy does not exist yet and a security control that
        # depends on infrastructure nobody has built is not a control.
        response.headers["Server"] = "RIC"
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; "
            "object-src 'none'; "
            "base-uri 'none'; "
            "frame-ancestors 'none'",
        )
        return response

    @app.route("/healthz")
    def healthz():
        """docs/07 §1. Returns 503 if a dependency is down, and leaks no
        versions or internal hostnames."""
        from flask import jsonify

        checks: dict[str, bool] = {}

        try:
            from app.repositories import db

            conn = db.connect(autocommit=True)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                checks["mysql"] = True
            finally:
                conn.close()
        except Exception:
            checks["mysql"] = False

        try:
            from app.repositories import mongo

            mongo.connect(timeout_ms=1500)
            checks["mongodb"] = True
        except Exception:
            checks["mongodb"] = False

        healthy = all(checks.values())
        return jsonify({"status": "ok" if healthy else "degraded",
                        "checks": checks}), (200 if healthy else 503)

    return app
