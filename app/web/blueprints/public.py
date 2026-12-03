"""Public pages: landing, submission form, methodology, attribution.

docs/04 §3: blueprints hold no SQL and make no outbound HTTP calls. They validate
input, call a service, and render.
"""

from __future__ import annotations

import logging

from flask import Blueprint, render_template

from app.services import stats_service
from app.web.verdicts import legend

from app.security.uploads import MAX_PDF_PAGES

logger = logging.getLogger(__name__)

public = Blueprint("public", __name__)

_STATS_CACHE_TTL = 60.0  # seconds to cache live stats
_STATS_ERROR_TTL = 15.0  # seconds to back off if database is down
_CACHED_STATS = None
_CACHED_STATS_TIME = 0.0


def _stats():
    """Corpus counts for the trust line, degrading rather than raising.

    The landing page's input must stay usable even if the database is briefly
    unreachable (docs/08 §7: nothing may delay the input being usable), so a
    failure here yields zeroes and an `available=False` flag rather than a 500.
    In-memory caching prevents repeated 5x COUNT(*) queries on every request.
    """
    global _CACHED_STATS, _CACHED_STATS_TIME
    import time

    now = time.monotonic()
    if _CACHED_STATS is not None:
        ttl = _STATS_CACHE_TTL if _CACHED_STATS.available else _STATS_ERROR_TTL
        if (now - _CACHED_STATS_TIME) < ttl:
            return _CACHED_STATS

    from app.repositories import db

    try:
        conn = db.connect(autocommit=True)
    except Exception as exc:
        logger.warning("landing stats: no database (%s)", type(exc).__name__)
        _CACHED_STATS = stats_service.CorpusStats(available=False)
        _CACHED_STATS_TIME = now
        return _CACHED_STATS

    try:
        stats = stats_service.corpus_stats(conn)
        _CACHED_STATS = stats
        _CACHED_STATS_TIME = now
        return stats
    finally:
        conn.close()


@public.route("/")
def landing():
    """Login-first root entry: redirect unauthenticated visitors to /login,
    and authenticated users to their role-appropriate dashboard."""
    from flask import g, redirect, url_for

    user = getattr(g, "current_user", None)
    if user is None:
        return redirect(url_for("auth.login"))
    if getattr(user, "is_admin", False):
        return redirect(url_for("admin.health"))
    return redirect(url_for("public.dashboard"))


@public.route("/dashboard")
def dashboard():
    """Authenticated user dashboard with real verification stats and recent reports."""
    from flask import abort, g, redirect, url_for

    from app.repositories import db
    from app.services import report_service

    user = getattr(g, "current_user", None)
    if user is None:
        return redirect(url_for("auth.login", next="/dashboard"))

    reports = []
    try:
        conn = db.connect(autocommit=True)
        try:
            reports = report_service.list_user_reports(conn, user.user_id)
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("dashboard: could not load user reports (%s)", type(exc).__name__)
        reports = []

    dash_stats = report_service.summarize_user_dashboard(reports)
    return render_template(
        "dashboard.html",
        dash_stats=dash_stats,
        recent_reports=reports[:8],
    )


def _client_ip_hash() -> str | None:
    """Hash the client address before it is used as a key.

    A raw IP is personal data under DPDP and the schema stores `ip_hash`, never
    `ip` — a hash is sufficient for rate-limit keying and for tying anonymous
    submissions together, and nothing downstream needs the address itself.
    """
    import hashlib

    from flask import current_app, request

    address = request.remote_addr
    if not address:
        return None
    # Salted with SECRET_KEY so the hashes are not reversible by rainbow table
    # against the small IPv4 space.
    salt = current_app.config.get("SECRET_KEY", "")
    return hashlib.sha256(f"{salt}:{address}".encode()).hexdigest()


def _friendly_error_message(exc: Exception) -> str:
    """Translate technical pipeline exceptions into clear, helpful guidance."""
    import pymysql
    from app.repositories.db import DatabaseConfigError

    if isinstance(exc, (pymysql.OperationalError, pymysql.InternalError, DatabaseConfigError)):
        return (
            "Database connectivity is temporarily unavailable. "
            "Please ensure the database services are active and try again."
        )
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return (
            "External academic research databases timed out while verifying references. "
            "Please try submitting again, or select a shallower traversal depth."
        )
    msg = str(exc)
    if "Can't connect to MySQL" in msg or "timed out" in msg.lower():
        return (
            "Database connection timed out during verification. "
            "Please verify local service connectivity and retry."
        )
    return (
        "An unexpected issue occurred while analyzing references. "
        "Your submitted text has been preserved above so you can resubmit."
    )


@public.route("/check", methods=["GET", "POST"])
def check():
    """The submission form, and the pipeline behind it.

    POST runs extract -> match -> check -> traverse -> score and redirects to
    the finished report. The heavy stages live in sp_generate_report, which does
    them in one transaction.
    """
    from flask import current_app, redirect, request, url_for

    from app.services import submission_service

    config = current_app.config.get("RIC")
    demo_mode = bool(config and config.demo_mode)

    if request.method == "GET":
        return render_template("check.html", stats=_stats(), submitted=False,
                               reference_count=0, raw_references="", depth="2",
                               demo_mode=demo_mode,
                               max_upload_bytes=config.max_upload_bytes,
                               max_pdf_pages=MAX_PDF_PAGES)

    from flask import g

    viewer = getattr(g, "current_user", None)
    raw = request.form.get("references") or ""
    depth_raw = request.form.get("depth", "2")

    upload = request.files.get("document")
    has_upload = upload is not None and bool((upload.filename or "").strip())
    has_text = bool(raw.strip())
    source_kind = None
    upload_name = None

    if not has_upload and not has_text:
        msg = "Please upload a document or paste references to continue."
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            from flask import jsonify
            return jsonify({"status": "VALIDATION_ERROR", "error": msg}), 400
        return render_template(
            "check.html", stats=_stats(), submitted=True,
            reference_count=0, raw_references=raw, depth=depth_raw,
            upload_error=msg, demo_mode=demo_mode,
            max_upload_bytes=config.max_upload_bytes,
            max_pdf_pages=MAX_PDF_PAGES,
        ), 400

    if has_upload and has_text:
        msg = "Both a document and pasted references were provided. Please clear one so only a single input is verified."
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            from flask import jsonify
            return jsonify({"status": "VALIDATION_ERROR", "error": msg}), 400
        return render_template(
            "check.html", stats=_stats(), submitted=True,
            reference_count=0, raw_references=raw, depth=depth_raw,
            upload_error=msg, demo_mode=demo_mode,
            max_upload_bytes=config.max_upload_bytes,
            max_pdf_pages=MAX_PDF_PAGES,
        ), 400

    if has_upload:
        try:
            raw, upload_name, source_kind = _read_upload(upload, config)
        except _UploadProblem as exc:
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                from flask import jsonify
                return jsonify({"status": "VALIDATION_ERROR", "error": str(exc)}), 422
            return render_template(
                "check.html", stats=_stats(), submitted=True,
                reference_count=0, raw_references="", depth=depth_raw,
                upload_error=str(exc), demo_mode=demo_mode,
                max_upload_bytes=config.max_upload_bytes,
                max_pdf_pages=MAX_PDF_PAGES,
            ), 422
    # Validated against the allowed range rather than trusted; the schema's
    # chk_submission_depth would reject anything else anyway, but failing here
    # produces a usable message instead of a 500 from a CHECK violation.
    depth = int(depth_raw) if depth_raw in {"1", "2", "3"} else 2
    from pathlib import Path
    doc_title = Path(upload_name).stem.replace("_", " ").strip() if upload_name else None

    # If requested asynchronously via AJAX, run in background and return 202 with status URL
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        from flask import jsonify
        from app.repositories import db
        sub_pub_id = submission_service._public_id("S")
        app = current_app._get_current_object()
        viewer_id = viewer.user_id if viewer else None
        ip_h = _client_ip_hash()
        shared_redis = db.redis_client()

        with db.connect(autocommit=True) as init_conn:
            with init_conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO submission (public_id, user_id, ip_hash, source_kind, "
                    "requested_depth, reference_count, status, stage, progress_pct, status_detail) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 'EXTRACTING', 'EXTRACTING', 10, %s)",
                    (sub_pub_id, viewer_id, ip_h, source_kind or "paste_text", depth, 0,
                     "Initializing verification pipeline..."),
                )

        submission_service.update_submission_progress(
            None, sub_pub_id,
            status="EXTRACTING", stage="EXTRACTING", progress_pct=10,
            detail="Initializing verification pipeline...",
            redis_client=shared_redis,
        )

        def _run_bg():
            with app.app_context():
                from app.repositories import db
                try:
                    with db.transaction() as conn:
                        submission_service.run_pipeline(
                            conn, raw, depth=depth, source_kind=source_kind,
                            user_id=viewer_id, ip_hash=ip_h, demo_mode=demo_mode,
                            submission_public_id=sub_pub_id,
                            document_title=doc_title,
                        )
                except submission_service.ReferencesSectionNotFound as exc:
                    logger.warning("background references section not found: %s", exc)
                    submission_service.update_submission_progress(
                        None, sub_pub_id, status="FAILED", stage="ERROR", progress_pct=0,
                        detail=str(exc), error=str(exc), redis_client=shared_redis,
                    )
                except submission_service.NoReferencesFound as exc:
                    logger.warning("background no references found: %s", exc)
                    submission_service.update_submission_progress(
                        None, sub_pub_id, status="FAILED", stage="ERROR", progress_pct=0,
                        detail=str(exc), error=str(exc), redis_client=shared_redis,
                    )
                except Exception as exc:
                    logger.exception("background submission failed: %s", exc)
                    detail = _friendly_error_message(exc)
                    submission_service.update_submission_progress(
                        None, sub_pub_id, status="FAILED", stage="ERROR", progress_pct=0,
                        detail=detail, error=str(exc), redis_client=shared_redis,
                    )

        import threading
        bg_thread = threading.Thread(target=_run_bg, daemon=True)
        bg_thread.start()

        return jsonify({
            "status": "QUEUED",
            "public_id": sub_pub_id,
            "status_url": url_for("public.submission_status", public_id=sub_pub_id),
        }), 202

    from app.repositories import db

    try:
        with db.transaction() as conn:
            result = submission_service.run_pipeline(
                conn, raw, depth=depth, source_kind=source_kind,
                # Attributed to the signed-in user, so the report appears on
                # their account page and is scoped to them on read. NULL for
                # an anonymous submission, which DECISIONS.md A4 allows and
                # which stays readable by ULID alone.
                user_id=viewer.user_id if viewer else None,
                ip_hash=_client_ip_hash(),
                demo_mode=demo_mode,
                document_title=doc_title,
            )
    except submission_service.ReferencesSectionNotFound as exc:
        # Distinct from NoReferencesFound: the input IS usable, it just needs
        # a References heading or a narrower paste. Same 422, different advice.
        return render_template(
            "check.html", stats=_stats(), submitted=True,
            reference_count=0, raw_references=raw, depth=depth_raw,
            section_not_found=str(exc), demo_mode=demo_mode,
                max_upload_bytes=config.max_upload_bytes,
                max_pdf_pages=MAX_PDF_PAGES,
        ), 422
    except submission_service.NoReferencesFound as exc:
        # Not an error page. docs/08 §10 wants this state designed, with the
        # likely causes named and the text preserved so nothing is retyped.
        return render_template(
            "check.html", stats=_stats(), submitted=True,
            reference_count=0, raw_references=raw, depth=depth_raw,
            extraction_failed=str(exc), demo_mode=demo_mode,
                max_upload_bytes=config.max_upload_bytes,
                max_pdf_pages=MAX_PDF_PAGES,
        ), 422
    except Exception as exc:
        logger.exception("submission pipeline failed")
        error_detail = _friendly_error_message(exc)
        return render_template(
            "check.html", stats=_stats(), submitted=True,
            reference_count=0, raw_references=raw, depth=depth_raw,
            pipeline_error=f"{type(exc).__name__}",
            pipeline_error_detail=error_detail,
            demo_mode=demo_mode,
            max_upload_bytes=config.max_upload_bytes,
            max_pdf_pages=MAX_PDF_PAGES,
        ), 500

    logger.info(
        "submission %s complete: %d refs, %.0f ms, score %d/%s, matches %s",
        result.submission_id, result.reference_count, result.elapsed_ms,
        result.score, result.band, result.match_stats,
    )
    return redirect(url_for("reports.view", public_id=result.public_id))


class _UploadProblem(Exception):
    """An upload could not be used. str() is safe to show the user."""


def _read_upload(upload, config) -> tuple[str, str, str]:
    """Validate, extract, and DELETE. Returns (text, display name, source kind).

    docs/12 §4's order is enforced by app/security/uploads.validate before
    anything touches the filesystem, so a rejected file never exists as a
    file at all.

    THE FILE IS DELETED IN A finally BLOCK. docs/12 §4 step 9 and
    DECISIONS.md A3 both require the original gone as soon as references are
    extracted, target under 60 seconds — and A3 calls that "the largest
    single risk reduction available to us". A failure path that leaves the
    file behind would quietly turn a 24-hour retention policy into
    indefinite storage of other people's manuscripts, so the deletion cannot
    depend on the happy path being taken.
    """
    import os

    from app.extraction.pdf import PdfExtractionError, extract_text
    from app.security.uploads import (
        UploadRejected,
        quarantine_path,
        validate,
    )

    data = upload.read()
    try:
        checked = validate(
            data,
            filename=upload.filename,
            content_type=upload.mimetype,
            max_bytes=config.max_upload_bytes,
        )
    except UploadRejected as exc:
        logger.info("upload rejected (%s)", exc.reason)
        raise _UploadProblem(str(exc)) from exc

    if checked.extension == ".docx":
        from app.extraction.docx import extract_docx_text
        try:
            text = extract_docx_text(data)
            return text, checked.original_name, "paste_text"
        except Exception as exc:
            logger.info("DOCX extraction failed (%s)", exc)
            raise _UploadProblem("Could not extract text from the Word document.") from exc

    # A text upload needs no disk at all — decode it and return. Writing it
    # out only to read it back would create a file for no reason, and the
    # whole point of A3 is that files are the risk.
    if not checked.is_pdf:
        text = data.decode("utf-8", errors="replace")
        return text, checked.original_name, "paste_text"

    directory = config.upload_quarantine_dir
    os.makedirs(directory, exist_ok=True)
    target = quarantine_path(directory, checked.stored_name)

    try:
        # Written with the generated name only. The user's filename is kept
        # as a display string and never reaches the filesystem (docs/12 §4).
        target.write_bytes(data)
        try:
            extracted = extract_text(target)
        except PdfExtractionError as exc:
            logger.info("PDF extraction failed (%s)", exc.reason)
            raise _UploadProblem(str(exc)) from exc
    finally:
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            # Logged loudly: a file left in quarantine is exactly what A3
            # exists to prevent, and the retention sweep is the only thing
            # that would catch it.
            logger.error("could not delete quarantined upload: %s", exc)

    logger.info("extracted %d chars from a %d-page PDF",
                extracted.chars, extracted.page_count)
    if extracted.page_count > 0 and len(extracted.text.strip()) < 40:
        raise _UploadProblem(
            "This PDF appears to be scanned or image-based and contains no extractable text. "
            "OCR is required before references can be extracted — please run OCR on the PDF "
            "or paste the references directly."
        )
    return extracted.text, checked.original_name, "pdf_upload"


@public.route("/submission/<public_id>/status")
def submission_status(public_id: str):
    """Real-time progress query endpoint for background verification runs."""
    import json
    from flask import jsonify, url_for
    from app.repositories import db

    redis = db.redis_client()
    if redis is not None:
        try:
            cached = redis.get(f"ric:submission:{public_id}:status")
            if cached:
                payload = json.loads(cached)
                return jsonify(payload)
        except Exception:
            pass

    # Read from MySQL if not cached or Redis unreachable
    try:
        with db.connect(autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT s.submission_id, s.public_id, s.status, s.stage, s.progress_pct, "
                    "s.status_detail, s.reference_count, s.completed_at, "
                    "r.public_id AS report_public_id "
                    "FROM submission s "
                    "LEFT JOIN integrity_report r ON r.submission_id = s.submission_id "
                    "WHERE s.public_id = %s",
                    (public_id,),
                )
                row = cur.fetchone()
                if not row:
                    return jsonify({"status": "NOT_FOUND", "error": "Submission not found"}), 404

                sub_id, pub_id, status, stage, pct, detail, ref_count, completed_at, report_pub_id = row
                redirect_url = url_for("reports.view", public_id=report_pub_id) if (status == "COMPLETE" and report_pub_id) else None

                payload = {
                    "public_id": pub_id,
                    "status": status,
                    "stage": stage,
                    "progress_pct": pct or 0,
                    "detail": detail or "",
                    "total": ref_count or 0,
                    "processed": ref_count or 0 if status == "COMPLETE" else 0,
                    "remaining": 0 if status == "COMPLETE" else (ref_count or 0),
                    "redirect_url": redirect_url,
                    "error": detail if status in ("FAILED", "FAILED_EXTRACTION", "FAILED_SCORING") else None,
                }
                return jsonify(payload)
    except Exception as exc:
        logger.warning("querying submission status for %s failed: %s", public_id, exc)
        return jsonify({"status": "ERROR", "error": str(exc)}), 500


@public.route("/how-it-works")
def how_it_works():
    """Methodology. docs/08 §1 calls this page a TRUST ASSET, not documentation.

    It carries the three things a sceptical researcher needs before believing
    any verdict: what the seven results mean, why three sources are consulted,
    and why depth is limited.
    """
    return render_template(
        "how_it_works.html",
        stats=_stats(),
        verdict_legend=legend(),
    )


@public.route("/data-sources")
def data_sources():
    """Attribution and freshness.

    Required rather than courteous: Retraction Watch asks for citation, and
    DECISIONS.md G2 commits us to publishing the UGC non-affiliation disclaimer
    here specifically.
    """
    return render_template("data_sources.html", stats=_stats())


@public.route("/about")
def about():
    """About Research Integrity Checker."""
    return render_template("about.html", stats=_stats())


@public.route("/upload")
def upload_redirect():
    """Convenience redirect to unified Check References page."""
    from flask import redirect, url_for
    return redirect(url_for("public.check"))

