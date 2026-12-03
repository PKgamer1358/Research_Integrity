"""The admin panel (docs/07 §6, docs/08 §1).

docs/04 §3: no SQL, no outbound HTTP. Validates input, calls a service,
renders.

THE ROLE CHECK IS ON THE BLUEPRINT, NOT ON EACH ROUTE. docs/12 §3 requires
"an explicit role check on every route" and warns that "an obscure path is
not access control". A decorator per view satisfies that only as long as
nobody ever forgets one, and the failure is silent — the route works, for
everybody. A blueprint-level before_request inverts the default: a new admin
route is protected the moment it is added, and someone would have to actively
exempt it.

Everything under /admin is therefore unreachable without role='admin', which
is read from the database on each request rather than from the session
cookie. Revoking an admin takes effect immediately, not when their session
expires.
"""

from __future__ import annotations

import logging

from flask import (
    Blueprint,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from app.services import admin_service
from app.services.admin_service import ReviewError

logger = logging.getLogger(__name__)

admin = Blueprint("admin", __name__, url_prefix="/admin")


@admin.before_request
def require_admin():
    """Gate every route in this blueprint.

    404, NOT 403, for a signed-in non-admin. docs/12 §3 requires not-yours
    responses to be 404 so they do not confirm a resource exists, and the
    same reasoning applies to the admin area itself: a 403 tells a curious
    user that /admin is real and that their account is simply the wrong kind,
    which is an invitation. A 404 says only that there is nothing here.

    An anonymous visitor is redirected to sign in instead, because for them
    the likely explanation is that they are not logged in rather than that
    they lack the role — and sending someone to a 404 when a sign-in would
    fix it is just unhelpful.
    """
    user = getattr(g, "current_user", None)

    if user is None:
        return redirect(url_for("auth.login", next=request.full_path))

    if not user.is_admin:
        logger.warning("non-admin reached %s", request.endpoint)
        abort(404)

    return None


def _connect_or_503():
    from app.repositories import db

    try:
        return db.connect(autocommit=True)
    except Exception as exc:
        logger.error("admin: no database (%s)", type(exc).__name__)
        abort(503)


def _config():
    from flask import current_app

    return current_app.config["RIC"]


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@admin.route("/")
@admin.route("/health")
def health():
    """Credit consumption, queue depth, data freshness, error rate."""
    from app.repositories import db

    cfg = _config()
    conn = _connect_or_503()
    try:
        view = admin_service.load_health(
            conn,
            redis_client=db.redis_client(),
            daily_cap=cfg.openalex_daily_credit_cap,
        )
    finally:
        conn.close()

    return render_template("admin/health.html", health=view)


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------

@admin.route("/review-queue")
def review_queue():
    show_decided = request.args.get("show") == "all"

    conn = _connect_or_503()
    try:
        items = admin_service.load_queue(conn, undecided_only=not show_decided)
        from app.repositories import admin_repo

        counts = admin_repo.review_queue_counts(conn)
        history = admin_repo.review_history(conn, limit=20)
        evidence = admin_service.load_threshold_evidence(conn)
    finally:
        conn.close()

    from app.integrity.scoring import MATCH_CONFIDENCE_THRESHOLD

    return render_template(
        "admin/review_queue.html",
        items=items, counts=counts, history=history, evidence=evidence,
        show_decided=show_decided,
        threshold_percent=round(MATCH_CONFIDENCE_THRESHOLD * 100),
    )


@admin.route("/review-queue/decide", methods=["POST"])
def decide():
    """Record a confirm or reject decision.

    POST and CSRF-checked by the app-wide hook. The identifiers come from the
    form and are parsed to int before use — a non-numeric value is a
    malformed request, not something to pass through to the database.
    """
    try:
        submission_id = int(request.form.get("submission_id", ""))
        ref_seq = int(request.form.get("ref_seq", ""))
    except (TypeError, ValueError):
        abort(400)

    decision = request.form.get("decision", "")
    note = request.form.get("note", "")

    conn = _connect_or_503()
    try:
        review_id = admin_service.apply_review(
            conn, submission_id=submission_id, ref_seq=ref_seq,
            decision=decision, reviewer_id=g.current_user.user_id, note=note,
        )
    except ReviewError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.review_queue"))
    except Exception as exc:
        logger.exception("review decision failed")
        flash(f"Could not record that decision ({type(exc).__name__}).",
              "error")
        return redirect(url_for("admin.review_queue"))
    finally:
        conn.close()

    logger.info("review %s recorded by admin on submission %s ref %s",
                review_id, submission_id, ref_seq)
    flash(
        "Recorded. The affected report is flagged for recomputation — its "
        "verdicts were generated before this decision.",
        "success",
    )
    return redirect(url_for("admin.review_queue",
                            **({"show": "all"} if request.form.get("show") == "all"
                               else {})))


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

@admin.route("/audit")
def audit():
    """Read the audit log, with filters (docs/07 §6).

    Filters are read from the query string and passed as bound parameters.
    An unrecognised filter is ignored rather than interpolated — see
    admin_repo.audit_log.
    """
    from app.repositories import admin_repo

    raw_user = request.args.get("user") or ""
    try:
        user_id = int(raw_user) if raw_user.strip() else None
    except (TypeError, ValueError):
        user_id = None

    action = (request.args.get("action") or "").strip() or None
    entity = (request.args.get("entity") or "").strip() or None
    date_from = (request.args.get("from") or "").strip() or None
    date_to = (request.args.get("to") or "").strip() or None

    try:
        page = max(1, int(request.args.get("page", "1")))
    except (TypeError, ValueError):
        page = 1
    per_page = 100

    conn = _connect_or_503()
    try:
        entries = admin_repo.audit_log(
            conn, user_id=user_id, action=action, entity=entity,
            date_from=date_from, date_to=date_to,
            limit=per_page, offset=(page - 1) * per_page,
        )
        choices = admin_repo.audit_distinct_values(conn)
        total = admin_repo.audit_count(conn)
    finally:
        conn.close()

    return render_template(
        "admin/audit.html", entries=entries, choices=choices, total=total,
        page=page, per_page=per_page,
        filters={"user": raw_user, "action": action or "",
                 "entity": entity or "", "from": date_from or "",
                 "to": date_to or ""},
    )


# ---------------------------------------------------------------------------
# Ingest controls
# ---------------------------------------------------------------------------

@admin.route("/ingest")
def ingest():
    """Ingest history, and the commands to run a pull.

    THE CONTROLS ARE INSTRUCTIONS, NOT BUTTONS, and that is a deliberate
    choice rather than unfinished work. docs/07 §6 specifies
    POST /admin/ingest/retraction-watch to trigger a pull, which would mean a
    web request starting a job that reads a 72,000-row CSV and writes for
    tens of seconds. Doing that inside a request thread blocks a worker,
    cannot report progress, and leaves a half-finished ingest with no owner
    if the request is abandoned — and docs/04 §1 already puts long work on RQ
    workers, which are not running in this build.
    """
    from app.repositories import admin_repo

    conn = _connect_or_503()
    try:
        runs = admin_repo.latest_ingest_runs(conn, limit=25)
        freshness = admin_repo.data_freshness(conn)
    finally:
        conn.close()

    return render_template("admin/ingest.html", runs=runs,
                           freshness=freshness)


@admin.route("/ingest/venue-list", methods=["POST"])
def ingest_venue_list():
    """Administrator-controlled CSV/JSON import for UGC-CARE or institutional lists."""
    from flask import flash, redirect, request, url_for
    from app.services.venue_service import import_venue_list_text

    list_name = (request.form.get("list_name") or "UGC_CARE").strip().upper()
    source_name = (request.form.get("source_name") or "Administrator Snapshot").strip()
    source_pub_date = (request.form.get("source_pub_date") or "").strip() or None
    uploaded = request.files.get("venue_file")

    if uploaded is None or not uploaded.filename:
        flash("Please select a CSV or JSON file to import.", "error")
        return redirect(url_for("admin.ingest"))

    ext = uploaded.filename.rsplit(".", 1)[-1].lower() if "." in uploaded.filename else ""
    if ext not in ("csv", "json"):
        flash("Only .csv or .json files are supported for journal list import.", "error")
        return redirect(url_for("admin.ingest"))

    try:
        content = uploaded.read().decode("utf-8-sig")
    except Exception:
        flash("Could not decode uploaded file as UTF-8.", "error")
        return redirect(url_for("admin.ingest"))

    conn = _connect_or_503()
    try:
        summary = import_venue_list_text(
            conn,
            content,
            fmt=ext,
            list_name=list_name,
            source_name=source_name,
            source_pub_date=source_pub_date,
            allow_outdated=True,
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        flash(f"Import failed: {exc}", "error")
        return redirect(url_for("admin.ingest"))
    finally:
        conn.close()

    msg = (
        f"Imported {summary.inserted} {summary.list_name} record(s) from {summary.source_name} "
        f"(duplicates skipped: {summary.duplicates_skipped}, invalid skipped: {summary.invalid_skipped})."
    )
    if summary.outdated_warning:
        msg += f" Note: {summary.outdated_warning}"
    flash(msg, "info")
    return redirect(url_for("admin.ingest"))


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

@admin.route("/accounts")
def accounts():
    from app.repositories import admin_repo

    conn = _connect_or_503()
    try:
        rows = admin_repo.recent_accounts(conn, limit=50)
    finally:
        conn.close()

    return render_template("admin/accounts.html", accounts=rows)
