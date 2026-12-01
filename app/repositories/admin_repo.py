"""SQL for the admin panel (docs/07 §6).

Per docs/04 §3 this module is the ONLY place these queries exist, and every
value is a bound parameter.

NOTHING HERE IS OWNER-SCOPED, which is the opposite of user_repo and is the
whole point: an administrator reviews matches and reads audit entries across
every user's submissions. The control is therefore entirely in the route —
docs/12 §3 requires an explicit role check on EVERY admin route, "an obscure
path is not access control" — and these functions must never be reachable
from a non-admin handler. The admin blueprint enforces it with a
before_request on the blueprint itself, so a new route cannot be added
unprotected.
"""

from __future__ import annotations

from typing import Any


def _rows(cur) -> list[dict]:
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def _one(cur) -> dict | None:
    rows = _rows(cur)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Health (docs/07 §6: credit consumption, queue depth, data freshness, errors)
# ---------------------------------------------------------------------------

# Submission states that are neither finished nor failed. A row sitting in one
# of these is work in flight — or, if it has sat there for a while, work that
# died without updating its own status, which is what makes "oldest" below
# more useful than a bare count.
IN_FLIGHT_STATES = ("QUEUED", "EXTRACTING", "MATCHING", "CHECKING",
                    "TRAVERSING", "SCORING")

TERMINAL_FAILURE_STATES = ("FAILED_EXTRACTION", "FAILED_SCORING")


def submission_counts(conn, *, hours: int = 24) -> dict:
    """Submission outcomes over a window, for the error rate.

    A rate over a WINDOW rather than all time. An all-time error rate is
    dominated by whatever happened during early development and barely moves
    afterwards, so it cannot tell an operator whether something is wrong
    right now — which is the only question a health page is asked.
    """
    placeholders = ", ".join(["%s"] * len(IN_FLIGHT_STATES))
    failures = ", ".join(["%s"] * len(TERMINAL_FAILURE_STATES))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT COUNT(*)                                        AS total,
                   SUM(status = 'COMPLETE')                        AS complete,
                   SUM(status = 'PARTIAL')                         AS partial,
                   SUM(status = 'DEFERRED')                        AS deferred,
                   SUM(status IN ({failures}))                     AS failed,
                   SUM(status IN ({placeholders}))                 AS in_flight
              FROM submission
             WHERE created_at >= (NOW() - INTERVAL %s HOUR)
            """,
            (*TERMINAL_FAILURE_STATES, *IN_FLIGHT_STATES, hours),
        )
        return _one(cur) or {}


def in_flight_submissions(conn, *, stale_minutes: int = 10) -> list[dict]:
    """Submissions still mid-pipeline, oldest first.

    `age_minutes` is computed in SQL rather than in Python so the comparison
    uses the DATABASE's clock. The application and MySQL can disagree by
    minutes — different containers, different time sync — and an operator
    chasing a stuck job should not be reading an age derived from the wrong
    one.
    """
    placeholders = ", ".join(["%s"] * len(IN_FLIGHT_STATES))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT public_id, status, progress_pct, created_at,
                   TIMESTAMPDIFF(MINUTE, created_at, NOW()) AS age_minutes,
                   TIMESTAMPDIFF(MINUTE, created_at, NOW()) >= %s AS is_stalled
              FROM submission
             WHERE status IN ({placeholders})
             ORDER BY created_at ASC
             LIMIT 50
            """,
            (stale_minutes, *IN_FLIGHT_STATES),
        )
        return _rows(cur)


def latest_ingest_runs(conn, *, limit: int = 10) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT run_id, job_name, started_at, finished_at, outcome,
                   rows_read, rows_inserted, rows_updated, rows_skipped,
                   source_asof, detail,
                   TIMESTAMPDIFF(SECOND, started_at,
                                 COALESCE(finished_at, NOW())) AS duration_seconds
              FROM ingest_run
             ORDER BY started_at DESC
             LIMIT %s
            """,
            (limit,),
        )
        return _rows(cur)


def data_freshness(conn) -> dict:
    """Age of the Retraction Watch mirror, from its own ingest history.

    Reads the same ingest_run row sp_generate_report stamps onto every report
    as rw_data_asof, so the health page and the reports cannot disagree about
    how old the data is.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT MAX(finished_at)  AS last_success_at,
                   MAX(source_asof)  AS source_asof
              FROM ingest_run
             WHERE job_name = 'retraction_watch_ingest'
               AND outcome  = 'SUCCESS'
            """
        )
        row = _one(cur) or {}
        cur.execute(
            """
            SELECT TIMESTAMPDIFF(HOUR, MAX(finished_at), NOW()) AS hours_since
              FROM ingest_run
             WHERE job_name = 'retraction_watch_ingest'
               AND outcome  = 'SUCCESS'
            """
        )
        age = _one(cur) or {}
        row["hours_since_success"] = age.get("hours_since")
        return row


def corpus_counts(conn) -> dict:
    """Row counts for the operator's "is the corpus still there" glance.

    COUNT(*) on each table rather than reading information_schema's row
    estimates: those are sampled from the InnoDB statistics and can be out by
    a wide margin, which is fine for a query planner and useless for a number
    shown to a human as fact.
    """
    with conn.cursor() as cur:
        counts: dict[str, int] = {}
        for label, table in (
            ("papers", "paper"),
            ("retraction_notices", "retraction"),
            ("citations", "citation"),
            ("authors", "author"),
            ("authorships", "authorship"),
            ("venues", "venue"),
            ("reports", "integrity_report"),
            ("submissions", "submission"),
            ("accounts", "app_user"),
        ):
            cur.execute(f"SELECT COUNT(*) FROM `{table}`")
            counts[label] = int(cur.fetchone()[0])
        return counts


def verdict_distribution(conn, *, days: int = 30) -> list[dict]:
    """Verdict mix over recent reports.

    Operationally this is the early warning for a broken matcher: a sudden
    rise in UNVERIFIABLE means references stopped resolving, and a sudden
    rise in CLEAN would be far more alarming, since this corpus is a
    retraction database and clean-everywhere means the checks are not running.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT i.verdict, COUNT(*) AS n
              FROM report_item i
              JOIN integrity_report r ON r.report_id = i.report_id
             WHERE r.created_at >= (NOW() - INTERVAL %s DAY)
             GROUP BY i.verdict
             ORDER BY n DESC
            """,
            (days,),
        )
        return _rows(cur)


def stale_report_count(conn) -> int:
    """Reports flagged needs_recompute.

    Raised by sp_apply_match_review and by the ingest when a notice changes.
    A number that only grows means nothing is acting on the flag.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM integrity_report WHERE needs_recompute = TRUE"
        )
        return int(cur.fetchone()[0])


# ---------------------------------------------------------------------------
# Review queue (docs/07 §6, docs/10 §2.10)
# ---------------------------------------------------------------------------

def review_queue(conn, *, undecided_only: bool = True,
                 limit: int = 100, offset: int = 0) -> list[dict]:
    """The low-confidence match queue, lowest confidence first.

    Reads v_review_queue, so "needs review" is defined once in migration 009
    rather than restated here.

    ORDERED BY CONFIDENCE ASCENDING, which is a deliberate choice and not the
    obvious one. Oldest-first would be fairer to the submitter; lowest-first
    puts the most likely mistakes at the top, and those are the ones where a
    reviewer's time changes an outcome. A 0.81 match is nearly always right
    and reviewing it teaches little; a 0.38 match is usually wrong and is
    sitting in somebody's report right now.
    """
    clause = "WHERE latest_decision IS NULL" if undecided_only else ""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT * FROM v_review_queue
            {clause}
             ORDER BY match_confidence ASC, submission_id ASC, ref_seq ASC
             LIMIT %s OFFSET %s
            """,
            (limit, offset),
        )
        return _rows(cur)


def review_queue_counts(conn) -> dict:
    """Queue totals, with the decided counts read from match_review.

    THE DECIDED COUNTS CANNOT COME FROM THE VIEW. Rejecting a match sets
    submission_reference.paper_id to NULL — that is the point, it is what
    leaves the reference honestly unmatched — and v_review_queue requires
    paper_id IS NOT NULL, because a reference with no candidate has nothing
    to review. So a rejected item drops out of the view the instant it is
    decided, and counting `latest_decision = 'REJECTED'` there returns zero
    forever however many rejections exist. It read 0 against 4 real ones.

    So the queue's own size comes from the view, and the decision tallies
    come from the table that actually stores decisions.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*)                     AS total,
                   SUM(latest_decision IS NULL) AS undecided
              FROM v_review_queue
            """
        )
        counts = _one(cur) or {}

        cur.execute(
            """
            SELECT SUM(decision = 'CONFIRMED') AS confirmed,
                   SUM(decision = 'REJECTED')  AS rejected,
                   COUNT(*)                    AS decisions
              FROM match_review
            """
        )
        counts.update(_one(cur) or {})
        return counts


def find_queue_item(conn, submission_id: int, ref_seq: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM v_review_queue "
            " WHERE submission_id = %s AND ref_seq = %s",
            (submission_id, ref_seq),
        )
        return _one(cur)


def apply_review(conn, *, submission_id: int, ref_seq: int, decision: str,
                 reviewer_id: int | None, note: str | None) -> int:
    """Record a decision through sp_apply_match_review.

    The procedure does it in one transaction: insert the label, apply the
    consequence to submission_reference, flag the report stale. Going through
    a procedure rather than three statements here means a crash between them
    cannot leave a decision recorded with its effect unapplied.
    """
    with conn.cursor() as cur:
        cur.execute(
            "CALL sp_apply_match_review(%s, %s, %s, %s, %s, @review_id)",
            (submission_id, ref_seq, decision, reviewer_id, note),
        )
        cur.execute("SELECT @review_id")
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else 0


def review_history(conn, *, limit: int = 50) -> list[dict]:
    """Recent decisions, with who made them."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT mr.review_id, mr.submission_id, mr.ref_seq, mr.decision,
                   mr.reviewed_at, mr.observed_confidence,
                   mr.paper_id_at_review, mr.note,
                   u.email AS reviewer_email,
                   sr.raw_reference
              FROM match_review mr
              LEFT JOIN app_user u ON u.user_id = mr.reviewed_by
              LEFT JOIN submission_reference sr
                     ON sr.submission_id = mr.submission_id
                    AND sr.ref_seq       = mr.ref_seq
             ORDER BY mr.reviewed_at DESC, mr.review_id DESC
             LIMIT %s
            """,
            (limit,),
        )
        return _rows(cur)


def threshold_evidence(conn) -> list[dict]:
    """Confirm/reject counts bucketed by confidence.

    THIS IS THE QUERY MIGRATION 009 EXISTS FOR. docs/06 §3.2 asks for the
    0.820 threshold to be justified with a measured false-positive and
    false-negative rate, and DECISIONS.md M1 still records that as open.
    Each bucket is "of the matches that scored in this band, how many did a
    human say were real" — which is exactly the number needed to argue the
    threshold sits in the right place, or to move it.

    Returns empty until reviews exist. That is honest: the measurement is a
    product of the review work, not of the schema.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT FLOOR(observed_confidence * 10) / 10        AS band_floor,
                   COUNT(*)                                     AS reviewed,
                   SUM(decision = 'CONFIRMED')                  AS confirmed,
                   SUM(decision = 'REJECTED')                   AS rejected
              FROM match_review
             WHERE observed_confidence IS NOT NULL
             GROUP BY band_floor
             ORDER BY band_floor DESC
            """
        )
        return _rows(cur)


# ---------------------------------------------------------------------------
# Audit log (docs/07 §6)
# ---------------------------------------------------------------------------

# Filterable columns, as an allowlist. The values are still bound parameters,
# so this is not what prevents injection — it prevents a caller passing a
# column name that is not meant to be filterable, and it means an unknown
# filter is ignored rather than becoming part of the SQL text.
AUDIT_FILTERS = frozenset({"user_id", "action", "entity"})


def audit_log(conn, *, user_id: int | None = None, action: str | None = None,
              entity: str | None = None, date_from: str | None = None,
              date_to: str | None = None,
              limit: int = 200, offset: int = 0) -> list[dict]:
    """Read the audit log with optional filters.

    Every filter is a bound parameter and the WHERE clause is assembled from a
    fixed set of fragments — no caller-supplied text reaches the statement.
    This is the same discipline the NL->SQL console follows, and it matters
    here for the same reason: an admin page is a tempting place to accept a
    raw predicate "just for debugging".
    """
    clauses: list[str] = []
    params: list[Any] = []

    if user_id is not None:
        clauses.append("a.user_id = %s")
        params.append(user_id)
    if action:
        clauses.append("a.action = %s")
        params.append(action)
    if entity:
        clauses.append("a.entity = %s")
        params.append(entity)
    if date_from:
        clauses.append("a.created_at >= %s")
        params.append(date_from)
    if date_to:
        # Inclusive of the whole end day: a date-only bound of 2026-10-03
        # would otherwise exclude everything after midnight on that day,
        # which reads as "no activity" on the day being investigated.
        clauses.append("a.created_at < (%s + INTERVAL 1 DAY)")
        params.append(date_to)

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.extend([limit, offset])

    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT a.audit_id, a.user_id, a.action, a.entity, a.entity_id,
                   a.detail, a.created_at,
                   u.email AS user_email
              FROM audit_log a
              LEFT JOIN app_user u ON u.user_id = a.user_id
            {where}
             ORDER BY a.created_at DESC, a.audit_id DESC
             LIMIT %s OFFSET %s
            """,
            params,
        )
        return _rows(cur)


def audit_distinct_values(conn) -> dict:
    """The action and entity values actually present, for the filter dropdowns.

    Read from the data rather than hard-coded, so a new audit action appears
    in the filter without anyone editing a list — and so the dropdown never
    offers a value that would return nothing.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")
        actions = [row[0] for row in cur.fetchall()]
        cur.execute("SELECT DISTINCT entity FROM audit_log "
                    " WHERE entity IS NOT NULL ORDER BY entity")
        entities = [row[0] for row in cur.fetchall()]
    return {"actions": actions, "entities": entities}


def audit_count(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM audit_log")
        return int(cur.fetchone()[0])


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

def recent_accounts(conn, *, limit: int = 20) -> list[dict]:
    """Accounts, newest first.

    Returns email addresses, which are personal data (docs/12 §7.1). This is
    an administrative view behind a role check, and it deliberately does not
    return password hashes or session fingerprints — an admin has no
    legitimate use for either, and the only thing showing them would enable
    is impersonation.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT u.public_id, u.email, u.display_name, u.role,
                   u.is_email_verified, u.created_at, u.last_login_at,
                   (SELECT COUNT(*) FROM submission s
                     WHERE s.user_id = u.user_id) AS submission_count
              FROM app_user u
             ORDER BY u.created_at DESC
             LIMIT %s
            """,
            (limit,),
        )
        return _rows(cur)
