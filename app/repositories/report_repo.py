"""SQL for reading integrity reports.

Per docs/04 §3 this module is the only place these queries exist.

The header counts come from `v_report_summary` rather than a hand-written
aggregate, which is the point of having built that view: one query powers the
whole report header instead of one per verdict chip (docs/05 §9, docs/08 §6.1).
"""

from __future__ import annotations

from typing import Any


def _rows(cur) -> list[dict]:
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def find_report_by_public_id(conn, public_id: str,
                             *, viewer_user_id: int | None = None) -> dict | None:
    """Fetch one report with its submission context, scoped to the viewer.

    Looked up by the ULID public id, never the auto-increment key — sequential
    public identifiers let anyone enumerate every report by walking
    /report/1, /report/2 (DECISIONS.md S7).

    OWNERSHIP IS IN THE WHERE CLAUSE (docs/12 §3), not checked by the caller
    afterwards. The predicate is deliberately two-armed, because this product
    has two legitimate kinds of report:

        s.user_id IS NULL          an anonymous submission. DECISIONS.md A4
                                   allows these, and the unguessable ULID in
                                   the URL IS the capability — there is no
                                   account to scope it to, so anyone holding
                                   the link may read it.

        s.user_id = viewer         a registered user's own report.

    What that excludes is the case that matters: a report belonging to user A
    is invisible to user B even with the correct ULID. Before this, any signed
    in user could read any other user's report given its id, which was
    harmless while nothing was authenticated and is not any more.

    Returning None rather than raising means the route answers 404, which
    docs/12 §3 requires over 403 — a 403 would confirm the report exists.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.report_id, r.public_id, r.summary_risk_score, r.risk_band,
                   r.is_partial, r.needs_recompute, r.method_version,
                   r.rw_data_asof, r.nodes_visited, r.max_depth_used,
                   r.created_at, r.recomputed_at,
                   s.submission_id, s.public_id AS submission_public_id,
                   s.user_id, s.source_kind, s.reference_count, s.status,
                   s.created_at AS submitted_at
              FROM integrity_report r
              JOIN submission s ON s.submission_id = r.submission_id
             WHERE r.public_id = %s
               AND (s.user_id IS NULL OR s.user_id = %s)
            """,
            (public_id, viewer_user_id),
        )
        found = _rows(cur)
    return found[0] if found else None


def find_reports_for_user(conn, user_id: int) -> list[dict]:
    """Fetch user's reports for the My Reports dashboard.

    Scoped strictly to the user_id (docs/12 §3).
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.report_id, r.public_id AS report_public_id,
                   r.summary_risk_score, r.risk_band, r.created_at,
                   s.submission_id, s.public_id AS submission_public_id,
                   s.source_kind, s.reference_count, s.status,
                   COALESCE(v.n_retracted, 0) AS n_retracted,
                   COALESCE(v.n_unverifiable, 0) AS n_unverifiable,
                   COALESCE(v.n_clean, 0) AS n_clean,
                   COALESCE(v.n_concern, 0) AS n_concern,
                   COALESCE(v.n_venue_flag, 0) AS n_venue_flag,
                   COALESCE(v.n_chain_risk, 0) AS n_chain_risk
              FROM integrity_report r
              JOIN submission s ON s.submission_id = r.submission_id
              LEFT JOIN v_report_summary v ON v.report_id = r.report_id
             WHERE s.user_id = %s
             ORDER BY r.created_at DESC
            """,
            (user_id,),
        )
        return _rows(cur)



def report_summary(conn, report_id: int) -> dict | None:
    """Per-verdict counts from v_report_summary.

    Uses the graded view rather than re-aggregating, so the report header is one
    query instead of N+1 (docs/05 §9).
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT total_items, n_retracted, n_concern, n_venue_flag,
                   n_chain_risk, n_clean, n_unverifiable, n_not_applicable,
                   worst_item_risk, n_with_refs_data
              FROM v_report_summary
             WHERE report_id = %s
            """,
            (report_id,),
        )
        found = _rows(cur)
    return found[0] if found else None


def report_items(conn, report_id: int) -> list[dict]:
    """Every reference on a report, worst first.

    ORDER BY puts problems at the top. docs/08 §6.2: "Nobody opens this tool to
    read 33 green rows." The ordering is the severity order from
    DECISIONS.md A2b, expressed as a CASE so it survives the verdict ENUM being
    reordered later.

    LEFT JOIN on paper and venue: paper_id is NULL when matching failed
    entirely, and those items must still render — they are the UNVERIFIABLE
    cards, which docs/08 §6.4 says to design most carefully.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT i.item_seq, i.paper_id, i.raw_reference, i.reference_type,
                   i.verdict, i.match_confidence, i.match_method, i.risk_score,
                   i.chain_retracted_d1, i.chain_retracted_d2, i.chain_retracted_d3,
                   i.chain_total_d1, i.chain_total_d2, i.chain_total_d3,
                   i.refs_data_available, i.details_json,
                   p.doi, p.title, p.pub_year, p.is_retracted, p.article_type,
                   v.name AS venue_name, v.publisher AS venue_publisher
              FROM report_item i
              LEFT JOIN paper p ON p.paper_id = i.paper_id
              LEFT JOIN venue v ON v.venue_id = p.venue_id
             WHERE i.report_id = %s
             ORDER BY CASE i.verdict
                        WHEN 'RETRACTED'      THEN 1
                        WHEN 'CONCERN'        THEN 2
                        WHEN 'VENUE_FLAG'     THEN 3
                        WHEN 'CHAIN_RISK'     THEN 4
                        WHEN 'UNVERIFIABLE'   THEN 5
                        WHEN 'NOT_APPLICABLE' THEN 6
                        ELSE 7
                      END,
                      i.item_seq
            """,
            (report_id,),
        )
        return _rows(cur)


def retraction_notices_for_papers(conn, paper_ids: list[int]) -> dict[int, list[dict]]:
    """Notices for several papers at once, keyed by paper_id.

    Batched rather than queried per card: a 300-reference report would otherwise
    fire 300 queries to render. Reasons come from the reason_vocabulary junction,
    which the pre-normalisation packed-string design could not have supplied
    searchably.
    """
    if not paper_ids:
        return {}

    placeholders = ", ".join(["%s"] * len(paper_ids))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT r.paper_id, r.nature, r.retraction_date, r.notice_doi,
                   r.source,
                   GROUP_CONCAT(rv.reason_text ORDER BY rv.reason_text
                                SEPARATOR ' | ') AS reasons
              FROM retraction r
              LEFT JOIN retraction_reason rr ON rr.retraction_id = r.retraction_id
              LEFT JOIN reason_vocabulary rv ON rv.reason_id = rr.reason_id
             WHERE r.paper_id IN ({placeholders})
             GROUP BY r.retraction_id
             ORDER BY r.retraction_date DESC, r.retraction_id DESC
            """,
            paper_ids,
        )
        grouped: dict[int, list[dict]] = {}
        for row in _rows(cur):
            grouped.setdefault(row["paper_id"], []).append(row)
    return grouped


def venue_listings_for_papers(conn, paper_ids: list[int]) -> dict[int, list[dict]]:
    """External list membership per paper, for the venue verdict & Journal Indexing view."""
    if not paper_ids:
        return {}

    placeholders = ", ".join(["%s"] * len(paper_ids))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT p.paper_id, vl.list_name, vl.status, vl.checked_date,
                   vl.source_url, vl.source_name, vl.source_pub_date,
                   vl.ingested_at, vl.verified_at,
                   vl.coverage_start_date, vl.coverage_end_date,
                   vl.coverage_raw, vl.ugc_sr_no, vl.journal_url
              FROM paper p
              JOIN venue_listing vl ON vl.venue_id = p.venue_id
             WHERE p.paper_id IN ({placeholders})
            """,
            paper_ids,
        )
        grouped: dict[int, list[dict]] = {}
        for row in _rows(cur):
            grouped.setdefault(row["paper_id"], []).append(row)
    return grouped


def venue_metadata_for_papers(conn, paper_ids: list[int]) -> dict[int, dict]:
    """Return journal name and ISSNs per paper_id."""
    if not paper_ids:
        return {}

    placeholders = ", ".join(["%s"] * len(paper_ids))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT p.paper_id, v.venue_id, v.name AS venue_name,
                   v.issn_l, v.venue_kind, v.publisher,
                   j.print_issn, j.electronic_issn
              FROM paper p
              JOIN venue v ON v.venue_id = p.venue_id
              LEFT JOIN journal j ON j.venue_id = v.venue_id
             WHERE p.paper_id IN ({placeholders})
            """,
            paper_ids,
        )
        return {row["paper_id"]: row for row in _rows(cur)}


def record_access(conn, report_id: int, user_id: int | None,
                  ip_hash: str | None = None) -> None:
    """Record a report view.

    MySQL has no BEFORE SELECT trigger, so read access is recorded by an
    explicit write; trg_audit_report_access then derives the audit_log entry
    from it (docs/05 §8.2).
    """
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO report_access (report_id, user_id, ip_hash) "
            "VALUES (%s, %s, %s)",
            (report_id, user_id, ip_hash),
        )


def latest_report_public_id(conn,
                            *, viewer_user_id: int | None = None) -> str | None:
    """Most recent report THE VIEWER CAN READ, so /report has a landing target.

    Scoped with the same two-armed predicate as find_report_by_public_id, and
    for the same reason it has to be the same: without it this returned the
    newest report globally, /report redirected to it, and the ownership check
    on the way in then answered 404. A convenience route that reliably sends
    an anonymous visitor to a page they are not allowed to see is worse than
    no convenience route.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.public_id
              FROM integrity_report r
              JOIN submission s ON s.submission_id = r.submission_id
             WHERE s.user_id IS NULL OR s.user_id = %s
             ORDER BY r.report_id DESC
             LIMIT 1
            """,
            (viewer_user_id,),
        )
        row = cur.fetchone()
    return row[0] if row else None


def count_distinct_papers_examined(conn, report_id: int) -> int:
    """Distinct papers evaluated across direct references and citation traversal."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH RECURSIVE chain AS (
                    SELECT i.paper_id, 0 AS depth
                    FROM report_item i
                    WHERE i.report_id = %s AND i.paper_id IS NOT NULL
                    UNION ALL
                    SELECT c.cited_paper_id, ch.depth + 1
                    FROM chain ch
                    JOIN citation c ON c.citing_paper_id = ch.paper_id
                    WHERE ch.depth < (SELECT COALESCE(max_depth_used, 2) FROM integrity_report WHERE report_id = %s)
                )
                SELECT COUNT(DISTINCT paper_id) FROM chain;
                """,
                (report_id, report_id),
            )
            row = cur.fetchone()
            matched = int(row[0] or 0) if row else 0
            cur.execute(
                "SELECT COUNT(*) FROM report_item WHERE report_id = %s AND paper_id IS NULL",
                (report_id,),
            )
            row = cur.fetchone()
            unmatched = int(row[0] or 0) if row else 0
            return matched + unmatched
    except Exception as exc:
        logger.warning("failed to count distinct papers examined for report %s: %s", report_id, exc)
        return 0
