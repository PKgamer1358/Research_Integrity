"""SQL for the retraction / paper / reason cluster.

Per docs/04 §3 this module is the ONLY place these queries exist. Every value is
a bound parameter; nothing is interpolated into a statement.

Bulk strategy, and why it is shaped this way:

The Retraction Watch corpus is 72,831 rows. Doing 3-4 round trips per row would
be ~250,000 queries and several minutes. Instead each phase is batched:

  1. upsert_reason_vocabulary  — 112 distinct values, one executemany
  2. upsert_papers_by_doi      — one executemany, then one SELECT to map doi->id
  3. insert_paper_without_doi  — individual, but only for the 8.17% with no DOI
  4. insert_retractions        — one executemany per chunk
  5. link_retraction_reasons   — one executemany per chunk
  6. recompute_is_retracted    — one set-based UPDATE over the whole table

MySQL cannot return generated ids from executemany, which is why phase 2 inserts
first and maps afterwards rather than trying to collect ids inline.
"""

from __future__ import annotations

from typing import Iterable, Sequence


# ---------------------------------------------------------------------------
# Reason vocabulary — the 1NF fix
# ---------------------------------------------------------------------------

def upsert_reason_vocabulary(conn, reasons: Iterable[str]) -> dict[str, int]:
    """Ensure every reason exists, and return {reason_text: reason_id}.

    The upstream Reason field packs up to 17 semicolon-joined values drawn from a
    112-term controlled vocabulary (docs/design/data-inspection.md §4). This table
    plus retraction_reason is what makes that atomic.
    """
    unique = sorted({r.strip() for r in reasons if r and r.strip()})
    if not unique:
        return {}

    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO reason_vocabulary (reason_text) VALUES (%s) "
            "ON DUPLICATE KEY UPDATE reason_text = reason_text",
            [(r,) for r in unique],
        )
        placeholders = ", ".join(["%s"] * len(unique))
        cur.execute(
            f"SELECT reason_text, reason_id FROM reason_vocabulary "
            f"WHERE reason_text IN ({placeholders})",
            unique,
        )
        return {row[0]: row[1] for row in cur.fetchall()}


# ---------------------------------------------------------------------------
# Idempotency support
# ---------------------------------------------------------------------------

def existing_rw_record_ids(conn) -> set[str]:
    """Every Retraction Watch record id already ingested.

    This set is what makes the daily re-import idempotent (docs/16 Phase 0 item 4):
    a record already present is skipped entirely, so no duplicate paper row is
    created and the Phase 2 retraction trigger cannot double-fire.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT rw_record_id FROM retraction WHERE rw_record_id IS NOT NULL"
        )
        return {row[0] for row in cur.fetchall()}


# ---------------------------------------------------------------------------
# Paper upsert
# ---------------------------------------------------------------------------

def upsert_papers_by_doi(conn, rows: Sequence[tuple]) -> int:
    """Batch-upsert papers that have a DOI.

    rows: (doi, title, pub_year, pubmed_id, article_type)

    COALESCE on update means an existing row keeps the value it already has when
    the incoming row has NULL — a later record with a missing field must not
    erase data an earlier one supplied.
    """
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO paper (doi, title, pub_year, pubmed_id, article_type)
            VALUES (%s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                title        = COALESCE(NULLIF(VALUES(title), ''), title),
                pub_year     = COALESCE(VALUES(pub_year), pub_year),
                pubmed_id    = COALESCE(VALUES(pubmed_id), pubmed_id),
                article_type = COALESCE(VALUES(article_type), article_type)
            """,
            rows,
        )
        return cur.rowcount


def map_dois_to_paper_ids(conn, dois: Sequence[str]) -> dict[str, int]:
    """Return {doi: paper_id} for the given DOIs, in chunks to bound query size."""
    result: dict[str, int] = {}
    chunk_size = 1000
    with conn.cursor() as cur:
        for start in range(0, len(dois), chunk_size):
            chunk = dois[start:start + chunk_size]
            if not chunk:
                continue
            placeholders = ", ".join(["%s"] * len(chunk))
            cur.execute(
                f"SELECT doi, paper_id FROM paper WHERE doi IN ({placeholders})",
                chunk,
            )
            result.update({row[0]: row[1] for row in cur.fetchall()})
    return result


def insert_paper_without_doi(
    conn, title: str, pub_year: int | None,
    pubmed_id: str | None, article_type: str | None,
) -> int:
    """Insert a paper that has no DOI, returning its new id.

    8.17% of RW records legitimately have no OriginalPaperDOI
    (data-inspection.md §3). These cannot be deduplicated by DOI, so the caller
    guards against re-insertion using rw_record_id instead.
    """
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO paper (doi, title, pub_year, pubmed_id, article_type) "
            "VALUES (NULL, %s, %s, %s, %s)",
            (title, pub_year, pubmed_id, article_type),
        )
        return cur.lastrowid


# ---------------------------------------------------------------------------
# Retraction insert
# ---------------------------------------------------------------------------

def insert_retractions(conn, rows: Sequence[tuple]) -> int:
    """Batch-insert retraction notices.

    rows: (paper_id, rw_record_id, nature, retraction_date, notice_doi,
           notice_pubmed_id, paywalled, notes, source)

    INSERT IGNORE rather than plain INSERT: uq_retraction and
    uq_retraction_rw_record both guard against duplicates, and a concurrent or
    re-run ingest hitting either one should be a no-op, not a crash.
    """
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT IGNORE INTO retraction
                (paper_id, rw_record_id, nature, retraction_date, notice_doi,
                 notice_pubmed_id, paywalled, notes, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            rows,
        )
        return cur.rowcount


def map_rw_record_ids_to_retraction_ids(
    conn, rw_record_ids: Sequence[str],
) -> dict[str, int]:
    """Return {rw_record_id: retraction_id}, needed to attach reasons."""
    result: dict[str, int] = {}
    chunk_size = 1000
    with conn.cursor() as cur:
        for start in range(0, len(rw_record_ids), chunk_size):
            chunk = rw_record_ids[start:start + chunk_size]
            if not chunk:
                continue
            placeholders = ", ".join(["%s"] * len(chunk))
            cur.execute(
                f"SELECT rw_record_id, retraction_id FROM retraction "
                f"WHERE rw_record_id IN ({placeholders})",
                chunk,
            )
            result.update({row[0]: row[1] for row in cur.fetchall()})
    return result


def map_rw_record_ids_to_paper_ids(
    conn, rw_record_ids: Sequence[str],
) -> dict[str, int]:
    """Return {rw_record_id: paper_id} for records already ingested.

    Used by the authorship backfill, which has to resolve a CSV row to the
    paper the original ingest created for it. The retraction table is the only
    thing recording that association, since paper itself carries no Retraction
    Watch identifier.
    """
    result: dict[str, int] = {}
    chunk_size = 1000
    with conn.cursor() as cur:
        for start in range(0, len(rw_record_ids), chunk_size):
            chunk = rw_record_ids[start:start + chunk_size]
            if not chunk:
                continue
            placeholders = ", ".join(["%s"] * len(chunk))
            cur.execute(
                f"SELECT rw_record_id, paper_id FROM retraction "
                f"WHERE rw_record_id IN ({placeholders})",
                chunk,
            )
            result.update({row[0]: row[1] for row in cur.fetchall()})
    return result


def link_retraction_reasons(conn, pairs: Sequence[tuple]) -> int:
    """Batch-link retractions to reasons. pairs: (retraction_id, reason_id)."""
    if not pairs:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT IGNORE INTO retraction_reason (retraction_id, reason_id) "
            "VALUES (%s, %s)",
            pairs,
        )
        return cur.rowcount


# ---------------------------------------------------------------------------
# Venues — what VENUE_FLAG and v_venue_risk need to exist
# ---------------------------------------------------------------------------

def upsert_venues(conn, venues: Sequence[tuple]) -> dict[str, int]:
    """Ensure every venue exists, and return {name: venue_id}.

    `venues` is a sequence of (name, publisher, venue_kind).

    Identity is the name, per migration 010 — weaker than it is for authors,
    because the Retraction Watch CSV carries no ISSN and a journal cited two
    ways becomes two rows. That costs coverage, not correctness: each row is
    looked up in DOAJ on its own name, and a name DOAJ cannot resolve yields
    UNKNOWN rather than NOT_LISTED.

    ON DUPLICATE KEY UPDATE refreshes publisher and kind rather than leaving
    the first value seen. A venue's publisher genuinely changes — journals get
    sold — and the later row in a sorted ingest is the more recent notice.
    COALESCE on publisher so a later blank does not erase a known value.
    """
    unique: dict[str, tuple] = {}
    for name, publisher, kind in venues:
        if name and name.strip():
            unique[name] = (name, publisher, kind or "unknown")
    if not unique:
        return {}

    ordered = sorted(unique.values())
    mapping: dict[str, int] = {}
    with conn.cursor() as cur:
        for start in range(0, len(ordered), NAME_LOOKUP_CHUNK):
            chunk = ordered[start:start + NAME_LOOKUP_CHUNK]
            cur.executemany(
                "INSERT INTO venue (name, publisher, venue_kind) "
                "VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE "
                "  publisher  = COALESCE(VALUES(publisher), publisher), "
                "  venue_kind = VALUES(venue_kind)",
                chunk,
            )
            names = [row[0] for row in chunk]
            placeholders = ", ".join(["%s"] * len(names))
            cur.execute(
                f"SELECT name, venue_id FROM venue WHERE name IN ({placeholders})",
                names,
            )
            for row in cur.fetchall():
                mapping[row[0]] = row[1]
    return mapping


def link_papers_to_venues(conn, pairs: Sequence[tuple]) -> int:
    """Set paper.venue_id. pairs: (venue_id, paper_id).

    executemany over single-row UPDATEs rather than one CASE expression: the
    statement stays trivially readable, and at 72,831 rows in chunks the round
    trips are not the bottleneck the batching elsewhere in this module exists
    to avoid.

    Only sets the column where it is currently NULL, so a venue corrected by
    a later, better source is not overwritten by the CSV on every re-run.
    """
    if not pairs:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            "UPDATE paper SET venue_id = %s "
            " WHERE paper_id = %s AND venue_id IS NULL",
            pairs,
        )
        return cur.rowcount


def venues_needing_listing(conn, list_name: str, *, kinds: Sequence[str],
                           stale_days: int = 90,
                           limit: int = 500) -> list[dict]:
    """Venues whose status on `list_name` is missing or stale.

    Restricted to `kinds` because a list only covers some kinds of venue —
    asking DOAJ about a conference is meaningless, and recording the answer
    would be worse than meaningless.

    A row is returned when it has never been checked, or when the check is
    older than stale_days. DOAJ delists journals, so a LISTED status is a
    fact with a shelf life, not a permanent property.
    """
    kind_placeholders = ", ".join(["%s"] * len(kinds))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT v.venue_id, v.name, v.publisher, v.venue_kind,
                   l.status, l.checked_date
              FROM venue v
              LEFT JOIN venue_listing l
                     ON l.venue_id  = v.venue_id
                    AND l.list_name = %s
             WHERE v.venue_kind IN ({kind_placeholders})
               AND (l.listing_id IS NULL
                    OR l.checked_date IS NULL
                    OR l.checked_date < (CURRENT_DATE - INTERVAL %s DAY))
             ORDER BY v.venue_id
             LIMIT %s
            """,
            (list_name, *kinds, stale_days, limit),
        )
        return _rows_from(cur)


def set_venue_listing(conn, *, venue_id: int, list_name: str, status: str,
                      source_url: str | None = None) -> None:
    """Record one venue's status on one list, through sp_set_venue_listing.

    The procedure validates both the list name and the status, so a typo
    becomes an error rather than a silently wrong row in a table the report
    draws accusations from.
    """
    with conn.cursor() as cur:
        cur.execute(
            "CALL sp_set_venue_listing(%s, %s, %s, %s)",
            (venue_id, list_name, status, source_url),
        )


def _rows_from(cur) -> list[dict]:
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Authorship — the second many-to-many, and the author_overlap term's data
# ---------------------------------------------------------------------------

# How many names to send per round trip. The distinct-name set is ~191,000,
# far too many for one IN (...) list: MySQL's default max_allowed_packet is
# 64 MB and the placeholder list alone would approach it.
NAME_LOOKUP_CHUNK = 5_000


def upsert_authors(conn, names: Iterable[str]) -> dict[str, int]:
    """Ensure every name exists in `author`, and return {display_name: id}.

    Identity is the name, per migration 007 — which is name-level rather than
    person-level, and sufficient because the one consumer (author_overlap in
    docs/06 §3.2) compares surname sets.

    Chunked in both directions. The insert is chunked because 191,577 rows in
    one executemany builds a single oversized packet; the read-back is chunked
    because the IN (...) list would otherwise carry that many placeholders.
    """
    unique = sorted({n.strip() for n in names if n and n.strip()})
    if not unique:
        return {}

    mapping: dict[str, int] = {}
    with conn.cursor() as cur:
        for start in range(0, len(unique), NAME_LOOKUP_CHUNK):
            chunk = unique[start:start + NAME_LOOKUP_CHUNK]
            cur.executemany(
                "INSERT INTO author (display_name) VALUES (%s) "
                "ON DUPLICATE KEY UPDATE display_name = display_name",
                [(n,) for n in chunk],
            )
            placeholders = ", ".join(["%s"] * len(chunk))
            cur.execute(
                f"SELECT display_name, author_id FROM author "
                f"WHERE display_name IN ({placeholders})",
                chunk,
            )
            for row in cur.fetchall():
                mapping[row[0]] = row[1]
    return mapping


def link_authorships(conn, triples: Sequence[tuple]) -> int:
    """Batch-link papers to authors. triples: (paper_id, author_id, order).

    INSERT IGNORE rather than a plain INSERT because authorship's primary key
    is (paper_id, author_id): a paper that lists the same name twice — which
    happens in the corpus, and happens far more once same-named people are
    conflated by name-level identity — would otherwise abort the whole chunk
    on a duplicate-key error. Ignoring keeps the first position, which is the
    earlier author_order.
    """
    if not triples:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT IGNORE INTO authorship (paper_id, author_id, author_order) "
            "VALUES (%s, %s, %s)",
            triples,
        )
        return cur.rowcount


# ---------------------------------------------------------------------------
# is_retracted maintenance
# ---------------------------------------------------------------------------

def recompute_is_retracted(conn) -> int:
    """Set paper.is_retracted from each paper's MOST RECENT notice.

    This is where the 162 Reinstatement rows matter (data-inspection.md §2). A
    paper's current status is decided by its latest notice, not by whether any
    retraction row exists:

        Retraction            -> retracted
        Expression of concern -> retracted (flagged)
        Correction            -> NOT retracted
        Reinstatement         -> NOT retracted (the retraction was withdrawn)

    Taking "any retraction row exists" as the answer would report a reinstated
    paper as retracted forever — a false positive on a paper whose retraction was
    itself withdrawn.

    ROW_NUMBER() picks the latest notice per paper. retraction_id breaks ties
    when two notices share a date, which happens in the corpus because 7,028 rows
    carry the reason 'Date of Article and/or Notice Unknown' and may have a NULL
    date.

    Phase 2's trg_after_insert_retraction maintains this incrementally. This
    function is the bulk backfill, and remains useful afterwards as a repair tool.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE paper p
            JOIN (
                SELECT paper_id, nature,
                       ROW_NUMBER() OVER (
                           PARTITION BY paper_id
                           ORDER BY retraction_date DESC, retraction_id DESC
                       ) AS rn
                FROM retraction
            ) latest
              ON latest.paper_id = p.paper_id AND latest.rn = 1
            SET p.is_retracted = (latest.nature IN ('Retraction','Expression of concern')),
                p.retraction_checked_at = NOW()
            """
        )
        return cur.rowcount


# ---------------------------------------------------------------------------
# Ingest run bookkeeping
# ---------------------------------------------------------------------------

def start_ingest_run(conn, job_name: str, source_asof=None) -> int:
    """Open an ingest_run row. docs/04 §8 needs this for the freshness stamp."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ingest_run (job_name, source_asof) VALUES (%s, %s)",
            (job_name, source_asof),
        )
        return cur.lastrowid


def finish_ingest_run(
    conn, run_id: int, outcome: str, *,
    rows_read: int = 0, rows_inserted: int = 0,
    rows_updated: int = 0, rows_skipped: int = 0,
    detail: str | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE ingest_run
               SET finished_at = NOW(), outcome = %s, rows_read = %s,
                   rows_inserted = %s, rows_updated = %s, rows_skipped = %s,
                   detail = %s
             WHERE run_id = %s
            """,
            (outcome, rows_read, rows_inserted, rows_updated, rows_skipped,
             detail, run_id),
        )


def latest_successful_run(conn, job_name: str):
    """Most recent successful run of a job — the report footer's freshness source."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT run_id, started_at, finished_at, source_asof, rows_inserted "
            "FROM ingest_run WHERE job_name = %s AND outcome = 'SUCCESS' "
            "ORDER BY started_at DESC LIMIT 1",
            (job_name,),
        )
        return cur.fetchone()


# ---------------------------------------------------------------------------
# Read helpers used by the verdict waterfall
# ---------------------------------------------------------------------------

def find_retractions_by_doi(conn, doi: str) -> list[dict]:
    """All notices for a DOI, newest first, with their reasons.

    This is the waterfall's first stage: our own mirror is the system of record
    (DECISIONS.md A7), consulted before any external API.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.retraction_id, r.nature, r.retraction_date, r.notice_doi,
                   r.source, r.ingested_at,
                   GROUP_CONCAT(rv.reason_text ORDER BY rv.reason_text
                                SEPARATOR ' | ') AS reasons
              FROM retraction r
              JOIN paper p ON p.paper_id = r.paper_id
              LEFT JOIN retraction_reason rr ON rr.retraction_id = r.retraction_id
              LEFT JOIN reason_vocabulary rv ON rv.reason_id = rr.reason_id
             WHERE p.doi = %s
             GROUP BY r.retraction_id
             ORDER BY r.retraction_date DESC, r.retraction_id DESC
            """,
            (doi,),
        )
        columns = [c[0] for c in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


def count_rows(conn, table: str) -> int:
    """Row count for a table.

    `table` is validated against a hard-coded allowlist, never interpolated from
    user input. Table names cannot be bound parameters in MySQL, so an allowlist
    is the only safe way to make this generic (same principle as the NL->SQL
    module in docs/05 §10).
    """
    allowed = {
        "paper", "retraction", "retraction_reason", "reason_vocabulary",
        "citation", "venue", "venue_listing", "author", "authorship",
        "institution", "affiliation", "app_user", "submission",
        "integrity_report", "report_item", "audit_log", "ingest_run",
    }
    if table not in allowed:
        raise ValueError(f"table {table!r} is not in the allowlist")
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM `{table}`")
        return cur.fetchone()[0]
