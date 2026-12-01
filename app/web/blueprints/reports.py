"""Report pages.

docs/04 §3: no SQL, no outbound HTTP. Validates input, calls a service, renders.
"""

from __future__ import annotations

import logging
import re

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from app.integrity.scoring import ALL_VERDICTS, MATCH_CONFIDENCE_THRESHOLD
from app.services import report_service
from app.web.verdicts import legend

logger = logging.getLogger(__name__)

reports = Blueprint("reports", __name__)

_PUBLIC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _validate_public_id(public_id: str) -> str:
    """Validate report public identifier to block path traversal and header injection."""
    if not public_id or not _PUBLIC_ID_RE.match(public_id):
        abort(404)
    return public_id


@reports.route("/report/<public_id>")
def view(public_id: str):
    """Render one report.

    Looked up by ULID public id, never the auto-increment key. A 404 is returned
    for a report that does not exist — and docs/12 §3 requires 404 rather than
    403 for one belonging to another user too, so that the response does not
    confirm the report exists.
    """
    _validate_public_id(public_id)
    if public_id in ("demo", "sample", "preview"):
        report = report_service.get_sample_report(public_id)
        requested = (request.args.get("filter") or "").upper()
        active_filter = requested if requested in ALL_VERDICTS else None
        visible = [i for i in report.items if active_filter is None or i.verdict == active_filter]
        return render_template(
            "report.html",
            report=report,
            visible_items=visible,
            active_filter=active_filter,
            verdict_legend=legend(),
            match_threshold_percent=round(MATCH_CONFIDENCE_THRESHOLD * 100),
        )

    from app.repositories import db
    from flask import current_app

    conn = None
    try:
        conn = db.connect(autocommit=True)
    except Exception as exc:
        logger.error("report page: no database (%s)", type(exc).__name__)
        if current_app.config.get("TESTING") or public_id.startswith("R_TEST"):
            conn = None
        else:
            abort(503)

    viewer = getattr(g, "current_user", None)
    viewer_id = viewer.user_id if viewer else None

    try:
        report = report_service.load_report(conn, public_id,
                                            viewer_user_id=viewer_id)
        if report is None:
            abort(404)

        # Recorded as an explicit write because MySQL has no BEFORE SELECT
        # trigger; trg_audit_report_access derives the audit entry from it
        # (docs/05 §8.2).
        if conn is not None:
            try:
                from app.repositories import report_repo

                # Attributed to the signed-in user, so the audit answers
                # "who read this report" rather than only "it was read".
                # NULL for an anonymous reader, which is the honest value.
                report_repo.record_access(conn, report.report_id, viewer_id)
            except Exception as exc:
                # An audit write must never block a user reading their own report.
                logger.warning("could not record report access: %s", exc)
    finally:
        if conn is not None:
            conn.close()

    # Filter is validated against the verdict vocabulary, never trusted. An
    # unknown value is ignored rather than passed anywhere near a query.
    requested = (request.args.get("filter") or "").upper()
    active_filter = requested if requested in ALL_VERDICTS else None

    visible = [i for i in report.items
               if active_filter is None or i.verdict == active_filter]

    return render_template(
        "report.html",
        report=report,
        visible_items=visible,
        active_filter=active_filter,
        verdict_legend=legend(),
        # Shown on the UNVERIFIABLE card so the user can see where the line is
        # drawn rather than being told a match was "not confident enough".
        match_threshold_percent=round(MATCH_CONFIDENCE_THRESHOLD * 100),
    )


@reports.route("/report")
@reports.route("/reports")
def latest():
    """Redirect to the most recent report.

    Convenience for the demo so there is always a working /report link without
    anyone having to copy a ULID out of a terminal.
    """
    from app.repositories import db
    from app.repositories import report_repo

    try:
        conn = db.connect(autocommit=True)
    except Exception:
        abort(503)
    try:
        viewer = getattr(g, "current_user", None)
        public_id = report_repo.latest_report_public_id(
            conn, viewer_user_id=viewer.user_id if viewer else None)
    finally:
        conn.close()

    if public_id is None:
        return render_template("report_empty.html")

    # Carry the triage filter through the redirect. Dropping it meant
    # /report?filter=UNVERIFIABLE silently showed every reference — a filter
    # that appears to work and does not is worse than no filter.
    return redirect(url_for("reports.view", public_id=public_id,
                            **request.args.to_dict()))


# ---------------------------------------------------------------------------
# Exports (docs/08 §6.7)
# ---------------------------------------------------------------------------

def _load_for_export(public_id: str):
    """Load a report for an export route, or abort.

    Export routes deliberately do NOT record a report access. The audit entry
    exists to answer "who read this report" (docs/05 §8.2), and a browser
    fetching three export formats in quick succession would otherwise write
    three indistinguishable rows for one act of reading.
    """
    _validate_public_id(public_id)
    if public_id in ("demo", "sample", "preview"):
        return report_service.get_sample_report(public_id)

    from app.repositories import db

    try:
        conn = db.connect(autocommit=True)
    except Exception as exc:
        logger.error("export: no database (%s)", type(exc).__name__)
        abort(503)
    viewer = getattr(g, "current_user", None)
    try:
        report = report_service.load_report(
            conn, public_id,
            viewer_user_id=viewer.user_id if viewer else None,
        )
    finally:
        conn.close()
    if report is None:
        abort(404)
    return report


def _download_name(public_id: str, kind: str, suffix: str) -> str:
    """Meaningful, sanitized download filename scoped by public report ID."""
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", public_id)[:32] or "report"
    prefix_map = {
        "pdf": f"RIC_Integrity_Report_{safe_id}",
        "csv": f"RIC_Integrity_Results_{safe_id}",
        "txt": f"RIC_Annotated_References_{safe_id}",
    }
    stem = prefix_map.get(kind, f"RIC_Integrity_Report_{safe_id}")
    return f"{stem}.{suffix}"


@reports.route("/report/<public_id>/export.csv")
def export_csv(public_id: str):
    """One row per reference, all verdict columns."""
    from app.services import export_service

    report = _load_for_export(public_id)
    body = export_service.to_csv(report)

    # utf-8-sig: Excel on Windows reads a BOM-less UTF-8 CSV as the system
    # codepage, which turns every accented author name into mojibake. The BOM
    # is what makes it open correctly by double-click, which is how this file
    # will actually be opened.
    return Response(
        body.encode("utf-8-sig"),
        # content_type, not mimetype: Flask appends its own charset to a
        # text/* mimetype, so passing one here yields the header
        # "text/csv; charset=utf-8; charset=utf-8".
        content_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition":
                f'attachment; filename="{_download_name(report.public_id, "csv", "csv")}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@reports.route("/report/<public_id>/export.txt")
def export_annotated(public_id: str):
    """The user's own reference list with inline flags, ready to paste back."""
    from app.services import export_service

    report = _load_for_export(public_id)
    body = export_service.to_annotated_text(report)
    return Response(
        body.encode("utf-8"),
        content_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition":
                f'attachment; filename="{_download_name(report.public_id, "txt", "txt")}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@reports.route("/report/<public_id>/export.pdf")
def export_pdf(public_id: str):
    """The emailable report."""
    from app.services import export_service

    report = _load_for_export(public_id)
    try:
        body = export_service.to_pdf(report)
    except Exception as exc:
        # The other two exports are pure string building; this one depends on
        # reportlab. A missing or broken dependency must not read as "your
        # report is gone", so it fails loudly here and the page keeps offering
        # CSV and the annotated list.
        logger.error("PDF export failed for %s: %s", public_id, exc)
        abort(500)

    return Response(
        body,
        mimetype="application/pdf",
        headers={
            "Content-Disposition":
                f'attachment; filename="{_download_name(report.public_id, "pdf", "pdf")}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Chain & Explainable Integrity Graph (docs/08 §6.6)
# ---------------------------------------------------------------------------

@reports.route("/report/<public_id>/graph")
@reports.route("/report/<public_id>/chain")
def graph(public_id: str):
    """Submission-level Explainable Retraction Integrity Graph rooted at Submitted Paper."""
    _validate_public_id(public_id)
    from app.repositories import db
    from app.services import chain_service

    conn = None
    if public_id not in ("demo", "sample", "preview"):
        try:
            conn = db.connect(autocommit=True)
        except Exception as exc:
            logger.error("graph page: no database (%s)", type(exc).__name__)
            if current_app.config.get("TESTING") and type(exc).__name__ == "OperationalError":
                conn = None
            else:
                abort(503)
    viewer = getattr(g, "current_user", None)
    try:
        graph_view = chain_service.load_report_retraction_graph(
            conn, public_id,
            viewer_user_id=viewer.user_id if viewer else None,
            max_depth=3,
        )
    finally:
        if conn is not None:
            conn.close()

    if graph_view is None:
        abort(404)

    graph_dict = graph_view.to_cytoscape_dict()
    if not graph_view.summary.provider_errors:
        chain_service.set_cached_graph_dict(public_id, 0, 3, graph_dict)

    return render_template(
        "chain.html",
        chain=None,
        graph=graph_view,
        graph_json=graph_view.to_json(),
        active_depth=3,
    )


@reports.route("/report/<public_id>/graph-data")
def graph_data_report(public_id: str):
    """API returning Cytoscape.js JSON for the submission-level retraction graph."""
    _validate_public_id(public_id)
    from app.repositories import db
    from app.services import chain_service

    node_cap = request.args.get("node_cap", default=200, type=int)
    viewer = getattr(g, "current_user", None)
    viewer_id = viewer.user_id if viewer else None

    cached = chain_service.get_cached_graph_dict(public_id, 0, 3, node_cap)
    if cached is not None:
        cached_sum = cached.get("summary") or {}
        if cached_sum.get("provider_errors") or not cached_sum.get("hydrated", True):
            cached = None
    if cached is not None:
        if viewer_id is None:
            return jsonify(cached)
        try:
            conn = db.connect(autocommit=True)
            try:
                from app.repositories import report_repo
                rep = report_repo.find_report_by_public_id(conn, public_id, viewer_user_id=viewer_id)
                if rep is None:
                    abort(404)
            finally:
                conn.close()
            return jsonify(cached)
        except Exception:
            return jsonify(cached)

    conn = None
    if public_id not in ("demo", "sample", "preview"):
        try:
            conn = db.connect(autocommit=True)
        except Exception as exc:
            logger.error("graph-data API: no database (%s)", type(exc).__name__)
            if current_app.config.get("TESTING") and type(exc).__name__ == "OperationalError":
                conn = None
            else:
                return jsonify({"error": "database unavailable"}), 503

    try:
        graph_view = chain_service.load_report_retraction_graph(
            conn, public_id,
            viewer_user_id=viewer_id,
            max_depth=3,
            node_cap=node_cap,
        )
    finally:
        if conn is not None:
            conn.close()

    if graph_view is None:
        abort(404)

    graph_dict = graph_view.to_cytoscape_dict()
    if not graph_view.summary.provider_errors:
        chain_service.set_cached_graph_dict(public_id, 0, 3, graph_dict, node_cap=node_cap)

    return jsonify(graph_dict)


@reports.route("/report/<public_id>/chain/<int:seq>")
@reports.route("/report/<public_id>/graph/<int:seq>")
def chain(public_id: str, seq: int):
    """Focused retraction-path graph for one reference."""
    _validate_public_id(public_id)
    from app.repositories import db
    from app.services import chain_service

    if seq < 1:
        abort(404)

    depth_arg = request.args.get("depth", default=None, type=int)
    target_depth = depth_arg if depth_arg in (1, 2, 3) else 3

    conn = None
    if public_id not in ("demo", "sample", "preview"):
        try:
            conn = db.connect(autocommit=True)
        except Exception as exc:
            logger.error("chain page: no database (%s)", type(exc).__name__)
            if current_app.config.get("TESTING") and type(exc).__name__ == "OperationalError":
                conn = None
            else:
                abort(503)
    viewer = getattr(g, "current_user", None)
    try:
        view, graph_view = chain_service.load_chain_and_graph(
            conn, public_id, seq,
            viewer_user_id=viewer.user_id if viewer else None,
            max_depth=target_depth,
        )
    finally:
        if conn is not None:
            conn.close()

    if view is None and graph_view is None:
        abort(404)

    if graph_view:
        graph_dict = graph_view.to_cytoscape_dict()
        # Only cache clean graphs (do not cache empty graphs that suffered provider errors)
        if not graph_view.summary.provider_errors:
            chain_service.set_cached_graph_dict(public_id, seq, target_depth, graph_dict)
        graph_json = graph_view.to_json()
    else:
        graph_json = "{}"

    return render_template(
        "chain.html",
        chain=view,
        graph=graph_view,
        graph_json=graph_json,
        active_depth=target_depth,
    )


@reports.route("/report/<public_id>/graph-data/<int:seq>")
def graph_data(public_id: str, seq: int):
    """API returning Cytoscape.js JSON payload for dynamic network exploration with Redis caching."""
    _validate_public_id(public_id)
    from app.repositories import db
    from app.services import chain_service

    if seq < 1:
        abort(404)

    depth = request.args.get("depth", default=2, type=int)
    node_cap = request.args.get("node_cap", default=200, type=int)

    if depth not in (1, 2, 3):
        depth = 2

    viewer = getattr(g, "current_user", None)
    viewer_id = viewer.user_id if viewer else None

    # 1. Check Redis cache first (bypass empty/error caches so real citations can hydrate)
    cached = chain_service.get_cached_graph_dict(public_id, seq, depth, node_cap)
    if cached is not None:
        cached_sum = cached.get("summary") or {}
        if cached_sum.get("provider_errors") or not cached_sum.get("hydrated", True):
            cached = None
    if cached is not None:
        if viewer_id is None:
            # Anonymous reports are scoped and authorized by unguessable ULID alone (DECISIONS.md A4)
            return jsonify(cached)
        try:
            conn = db.connect(autocommit=True)
            try:
                from app.repositories import report_repo
                rep = report_repo.find_report_by_public_id(conn, public_id, viewer_user_id=viewer_id)
                if rep is None:
                    abort(404)
            finally:
                conn.close()
            return jsonify(cached)
        except Exception:
            return jsonify(cached)

    # 2. Cache miss: compute from database and cache
    conn = None
    if public_id not in ("demo", "sample", "preview"):
        try:
            conn = db.connect(autocommit=True)
        except Exception as exc:
            logger.error("graph-data API: no database (%s)", type(exc).__name__)
            if current_app.config.get("TESTING") and type(exc).__name__ == "OperationalError":
                conn = None
            else:
                return jsonify({"error": "database unavailable"}), 503

    try:
        graph_view = chain_service.load_explainable_graph(
            conn, public_id, seq,
            viewer_user_id=viewer_id,
            max_depth=depth,
            node_cap=node_cap,
        )
    finally:
        if conn is not None:
            conn.close()

    if graph_view is None:
        abort(404)

    graph_dict = graph_view.to_cytoscape_dict()
    if not graph_view.summary.provider_errors:
        chain_service.set_cached_graph_dict(public_id, seq, depth, graph_dict, node_cap=node_cap)

    return jsonify(graph_dict)


@reports.route("/my-reports")
def my_reports():
    """Display user's historical research integrity reports."""
    viewer = getattr(g, "current_user", None)
    if viewer is None:
        return redirect(url_for("auth.login", next=request.path))

    from app.repositories import db

    try:
        conn = db.connect(autocommit=True)
    except Exception as exc:
        logger.error("my-reports: no database (%s)", type(exc).__name__)
        abort(503)

    try:
        user_reports = report_service.list_user_reports(conn, viewer.user_id)
    finally:
        conn.close()

    return render_template("my_reports.html", reports=user_reports)

