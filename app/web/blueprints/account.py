"""The account page, data export and account deletion (docs/08 §1, docs/12 §7.3).

docs/04 §3: no SQL, no outbound HTTP.

The export and delete routes are DPDP data-subject rights made self-service
(docs/12 §7.3). Both are destructive or disclosive, so both re-authenticate or
confirm rather than acting on a session cookie alone.
"""

from __future__ import annotations

import logging

from flask import (
    Blueprint,
    Response,
    abort,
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
from app.services import account_service, auth_service
from app.services.auth_service import InvalidCredentials
from app.web.guards import login_required

logger = logging.getLogger(__name__)

account = Blueprint("account", __name__)


def _connect_or_503():
    from app.repositories import db

    try:
        return db.connect(autocommit=True)
    except Exception as exc:
        logger.error("account: no database (%s)", type(exc).__name__)
        abort(503)


def _config():
    from flask import current_app

    return current_app.config["RIC"]


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

@account.route("/account")
@login_required
def view():
    conn = _connect_or_503()
    try:
        view_model = account_service.load_account(
            conn, g.current_user,
            current_session_id=g.current_user.session_id,
        )
        preview = account_service.deletion_preview(conn, g.current_user)
    finally:
        conn.close()

    if view_model is None:
        # The session resolved but the account is gone — deleted in another
        # tab, most likely. Treat it as signed out rather than 500.
        return redirect(url_for("auth.logout"))

    return render_template("account.html", account=view_model,
                           deletion=preview)


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

@account.route("/account/profile", methods=["POST"])
@login_required
def update_profile():
    display_name = (request.form.get("display_name") or "").strip()[:255] or None

    conn = _connect_or_503()
    try:
        from app.repositories import user_repo

        user_repo.update_display_name(conn, g.current_user.user_id,
                                      display_name)
    finally:
        conn.close()

    flash("Your display name is updated.", "success")
    return redirect(url_for("account.view"))


@account.route("/account/password", methods=["POST"])
@login_required
def change_password():
    current = request.form.get("current_password", "")
    new = request.form.get("new_password", "")
    confirm = request.form.get("confirm_password", "")

    if new != confirm:
        flash("The two new passwords did not match.", "error")
        return redirect(url_for("account.view"))

    conn = _connect_or_503()
    try:
        auth_service.change_password(
            conn, user_id=g.current_user.user_id,
            current_password=current, new_password=new,
            keep_token=getattr(g, "session_token", None),
        )
    except InvalidCredentials:
        flash("Your current password was not correct.", "error")
        return redirect(url_for("account.view"))
    except PasswordPolicyError as exc:
        flash(str(exc), "error")
        return redirect(url_for("account.view"))
    finally:
        conn.close()

    flash("Password changed. Any other signed-in devices have been signed out.",
          "success")
    return redirect(url_for("account.view"))


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

@account.route("/account/sessions/revoke", methods=["POST"])
@login_required
def revoke_session():
    """Revoke one session, or every other one."""
    conn = _connect_or_503()
    try:
        from app.repositories import user_repo

        if request.form.get("all_others"):
            revoked = user_repo.delete_sessions_for_user(
                conn, g.current_user.user_id,
                except_fingerprint=_current_fingerprint(),
            )
            flash(f"Signed out {revoked} other session(s).", "success")
        else:
            raw = request.form.get("session_id", "")
            try:
                session_id = int(raw)
            except (TypeError, ValueError):
                abort(400)
            # user_id is in the WHERE clause, so a tampered session_id cannot
            # revoke somebody else's session (docs/12 §3).
            removed = user_repo.delete_session_by_id(
                conn, session_id, g.current_user.user_id
            )
            flash("Session signed out." if removed
                  else "That session is no longer active.",
                  "success" if removed else "info")
    finally:
        conn.close()

    return redirect(url_for("account.view"))


def _current_fingerprint() -> str | None:
    from app.security.passwords import token_fingerprint

    token = getattr(g, "session_token", None)
    return token_fingerprint(token) if token else None


# ---------------------------------------------------------------------------
# Export — DPDP right of access
# ---------------------------------------------------------------------------

@account.route("/account/export.json")
@login_required
def export_json():
    """Everything held about this account, as JSON.

    A GET, and therefore not CSRF-protected — which is correct: it changes
    nothing. It IS disclosive, so it is scoped entirely by the authenticated
    user's id in SQL, and the no-store header keeps it out of shared caches.
    """
    conn = _connect_or_503()
    try:
        body = account_service.export_to_json(conn, g.current_user)
    except ValueError:
        abort(404)
    finally:
        conn.close()

    filename = f"ric-data-export-{g.current_user.public_id}.json"
    return Response(
        body.encode("utf-8"),
        content_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            # A data export is the most sensitive response this app produces.
            # no-store covers intermediary caches; the two Clear-Site-Data
            # style concerns do not apply, but keeping it out of the browser's
            # back/forward cache does.
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )


# ---------------------------------------------------------------------------
# Delete — DPDP right of erasure
# ---------------------------------------------------------------------------

@account.route("/account/delete", methods=["GET", "POST"])
@login_required
def delete():
    """Erase the account, after re-authenticating.

    GET shows what will be destroyed, counted rather than described: "this
    cannot be undone" is easy to click past, "this deletes 3 submissions and
    3 reports" is not, and it is also how someone notices they are signed in
    as the wrong account.
    """
    conn = _connect_or_503()
    try:
        preview = account_service.deletion_preview(conn, g.current_user)

        if request.method == "GET":
            return render_template("account_delete.html", deletion=preview)

        # Typed confirmation as well as the password. Two independent
        # deliberate acts, because the password alone can be supplied by a
        # browser's autofill without the user reading anything.
        if (request.form.get("confirm") or "").strip().upper() != "DELETE":
            return render_template(
                "account_delete.html", deletion=preview,
                error='Type DELETE in the confirmation box to proceed.',
            ), 400

        try:
            account_service.delete_account(
                conn, user_id=g.current_user.user_id,
                password=request.form.get("password", ""),
            )
        except InvalidCredentials:
            return render_template(
                "account_delete.html", deletion=preview,
                error="That password was not correct.",
            ), 401
        except ValueError:
            abort(404)
    finally:
        conn.close()

    # The session rows went with the account (ON DELETE CASCADE), so the
    # server side is already invalidated. Clear the cookie so the browser is
    # not left presenting a token that no longer resolves.
    session.clear()
    response = make_response(redirect(url_for("public.landing")))
    response.delete_cookie(
        auth_service.SESSION_COOKIE_NAME, path="/",
        httponly=True, secure=_config().session_cookie_secure,
        samesite="Lax",
    )
    flash("Your account and all of its reports have been deleted.", "info")
    return response
