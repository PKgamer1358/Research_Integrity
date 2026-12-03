"""Journal Indexing Verification & UGC-CARE / DOAJ Venue Service.

Authoritative UGC-CARE status (verified against UGC Public Notices):
- The University Grants Commission (UGC) formally discontinued the UGC-CARE
  list via Public Notice dated 2025-02-11 (584th Commission meeting, Oct 3, 2024)
  and replaced it with 35 suggestive parameters in its July 16, 2025 notice.
- No active machine-readable UGC-CARE feed or API exists.
- Therefore, live UGC-CARE verification is unavailable unless an administrator
  imports an official snapshot CSV/JSON (e.g. the Feb 10, 2025 archive).
  Missing UGC-CARE data is ALWAYS reported as UNKNOWN, never NOT_LISTED.

Live DOAJ verification uses DoajClient (ISSN-first, normalized title fallback,
Redis/in-memory caching) and persists results into `venue_listing` via
`sp_set_venue_listing` with full provenance timestamps.
"""

from __future__ import annotations

import csv
import io
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Iterable

from app.clients.doaj import (
    ANSWERABLE_KINDS,
    LIST_NAME as DOAJ_LIST_NAME,
    STATUS_LISTED,
    STATUS_NOT_LISTED,
    STATUS_UNKNOWN,
    DoajClient,
    normalise_issn,
)
from app.matching.matcher import canonical_venue_name, normalise_for_compare
from app.repositories import retraction_repo as repo

logger = logging.getLogger(__name__)

VALID_LIST_NAMES = frozenset({"UGC_CARE", "DOAJ", "SCOPUS", "WOS", "PUBMED"})
VALID_STATUSES = frozenset({"LISTED", "NOT_LISTED", "DELISTED", "UNKNOWN"})

UGC_CARE_DISCONTINUATION_NOTICE = (
    "UGC-CARE list was discontinued by UGC Public Notice dated 2025-02-11; "
    "no active machine-readable feed or API exists. Only administrator-imported "
    "official snapshots are supported."
)

STALE_DAYS_DOAJ = 30
OUTDATED_SOURCE_DAYS = 180


@dataclass
class ImportSummary:
    list_name: str
    source_name: str
    source_pub_date: str | None
    total_rows: int = 0
    inserted: int = 0
    duplicates_skipped: int = 0
    invalid_skipped: int = 0
    outdated_warning: str | None = None
    errors: list[str] = field(default_factory=list)


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _is_outdated_source(pub_date: date | None) -> str | None:
    if pub_date is None:
        return "Source publication date is missing; dataset currency cannot be verified."
    age_days = (date.today() - pub_date).days
    if age_days > OUTDATED_SOURCE_DAYS:
        return (
            f"Source dataset dated {pub_date.isoformat()} is {age_days} days old "
            f"(older than {OUTDATED_SOURCE_DAYS} days)."
        )
    return None


def _match_venue_id(
    conn,
    *,
    title: str,
    print_issn: str | None = None,
    electronic_issn: str | None = None,
    issn_l: str | None = None,
    publisher: str | None = None,
    aliases: Iterable[str] = (),
) -> int | None:
    """Resolve an existing venue_id using exact ISSN first, then exact normalized title."""
    issns = [i for i in (issn_l, print_issn, electronic_issn) if i]
    with conn.cursor() as cur:
        # 1. Exact ISSN match on venue.issn_l or journal.print_issn / electronic_issn
        for issn in issns:
            cur.execute(
                """
                SELECT v.venue_id
                  FROM venue v
                  LEFT JOIN journal j ON j.venue_id = v.venue_id
                 WHERE v.issn_l = %s
                    OR j.print_issn = %s
                    OR j.electronic_issn = %s
                 LIMIT 1
                """,
                (issn, issn, issn),
            )
            row = cur.fetchone()
            if row:
                return int(row[0])

        # 2. Exact normalized title (or alias) match — never partial/fuzzy substring
        candidate_names = [title, *aliases]
        norm_targets = {normalise_for_compare(n) for n in candidate_names if n and n.strip()}
        if not norm_targets:
            return None

        clean_title = canonical_venue_name(title)
        cur.execute(
            "SELECT venue_id, name, publisher FROM venue WHERE name = %s LIMIT 5",
            (clean_title[:512],),
        )
        rows = cur.fetchall()
        for vid, vname, vpub in rows:
            if normalise_for_compare(vname) in norm_targets:
                if publisher and vpub:
                    if normalise_for_compare(publisher) == normalise_for_compare(vpub):
                        return int(vid)
                    # Different publisher without ISSN confirmation: do not merge blindly
                    continue
                return int(vid)
    return None


def _ensure_venue_and_journal(
    conn,
    *,
    title: str,
    print_issn: str | None = None,
    electronic_issn: str | None = None,
    issn_l: str | None = None,
    publisher: str | None = None,
    aliases: Iterable[str] = (),
) -> int:
    """Match an existing venue or create a new venue + journal record."""
    existing_id = _match_venue_id(
        conn,
        title=title,
        print_issn=print_issn,
        electronic_issn=electronic_issn,
        issn_l=issn_l,
        publisher=publisher,
        aliases=aliases,
    )
    primary_issn = issn_l or print_issn or electronic_issn
    clean_title = canonical_venue_name(title)[:512]
    clean_pub = publisher.strip()[:255] if publisher and publisher.strip() else None

    with conn.cursor() as cur:
        if existing_id is not None:
            if primary_issn or clean_pub:
                cur.execute(
                    """
                    UPDATE venue
                       SET issn_l    = COALESCE(issn_l, %s),
                           publisher = COALESCE(publisher, %s),
                           venue_kind = 'journal'
                     WHERE venue_id = %s
                    """,
                    (primary_issn, clean_pub, existing_id),
                )
            cur.execute(
                """
                INSERT INTO journal (venue_id, print_issn, electronic_issn)
                VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE
                  print_issn      = COALESCE(print_issn, VALUES(print_issn)),
                  electronic_issn = COALESCE(electronic_issn, VALUES(electronic_issn))
                """,
                (existing_id, print_issn, electronic_issn),
            )
            return existing_id

        cur.execute(
            """
            INSERT INTO venue (name, issn_l, publisher, venue_kind)
            VALUES (%s, %s, %s, 'journal')
            ON DUPLICATE KEY UPDATE
              issn_l     = COALESCE(issn_l, VALUES(issn_l)),
              publisher  = COALESCE(publisher, VALUES(publisher)),
              venue_kind = 'journal'
            """,
            (clean_title, primary_issn, clean_pub),
        )
        cur.execute("SELECT venue_id FROM venue WHERE name = %s LIMIT 1", (clean_title,))
        row = cur.fetchone()
        venue_id = int(row[0])
        cur.execute(
            """
            INSERT INTO journal (venue_id, print_issn, electronic_issn)
            VALUES (%s, %s, %s)
            ON DUPLICATE KEY UPDATE
              print_issn      = COALESCE(print_issn, VALUES(print_issn)),
              electronic_issn = COALESCE(electronic_issn, VALUES(electronic_issn))
            """,
            (venue_id, print_issn, electronic_issn),
        )
        return venue_id


def set_venue_listing_provenance(
    conn,
    *,
    venue_id: int,
    list_name: str,
    status: str,
    source_url: str | None = None,
    source_name: str | None = None,
    source_pub_date: date | None = None,
    ingested: bool = False,
    coverage_start_date: date | None = None,
    coverage_end_date: date | None = None,
    coverage_raw: str | None = None,
    ugc_sr_no: int | None = None,
    journal_url: str | None = None,
) -> None:
    """Persist a venue_listing row via sp_set_venue_listing and record provenance."""
    repo.set_venue_listing(
        conn,
        venue_id=venue_id,
        list_name=list_name,
        status=status,
        source_url=source_url,
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE venue_listing
               SET source_name         = COALESCE(%s, source_name),
                   source_pub_date     = COALESCE(%s, source_pub_date),
                   ingested_at         = CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE ingested_at END,
                   verified_at         = CURRENT_TIMESTAMP,
                   coverage_start_date = COALESCE(%s, coverage_start_date),
                   coverage_end_date   = COALESCE(%s, coverage_end_date),
                   coverage_raw        = COALESCE(%s, coverage_raw),
                   ugc_sr_no           = COALESCE(%s, ugc_sr_no),
                   journal_url         = COALESCE(%s, journal_url)
             WHERE venue_id = %s AND list_name = %s
            """,
            (
                source_name[:255] if source_name else None,
                source_pub_date,
                1 if ingested else 0,
                coverage_start_date,
                coverage_end_date,
                coverage_raw[:255] if coverage_raw else None,
                ugc_sr_no,
                journal_url[:1024] if journal_url else None,
                venue_id,
                list_name,
            ),
        )


def import_venue_list_records(
    conn,
    records: Iterable[dict[str, Any]],
    *,
    list_name: str = "UGC_CARE",
    source_name: str = "Administrator Snapshot",
    source_pub_date: str | None = None,
    allow_outdated: bool = True,
) -> ImportSummary:
    """Validate and import structured journal indexing records into MySQL.

    Validates title, ISSNs, status, duplicate entries, and source_pub_date.
    """
    if list_name not in VALID_LIST_NAMES:
        raise ValueError(f"Unsupported list_name: {list_name}")

    parsed_date = _parse_iso_date(source_pub_date)
    outdated_msg = _is_outdated_source(parsed_date)
    summary = ImportSummary(
        list_name=list_name,
        source_name=source_name,
        source_pub_date=parsed_date.isoformat() if parsed_date else None,
        outdated_warning=outdated_msg,
    )

    if outdated_msg and not allow_outdated:
        summary.errors.append(outdated_msg)
        return summary

    run_id = repo.start_ingest_run(conn, f"{list_name.lower()}_import", None)
    seen_issns: set[str] = set()
    seen_titles: set[str] = set()

    for idx, rec in enumerate(records, start=1):
        summary.total_rows += 1
        title = (rec.get("title") or rec.get("journal_title") or rec.get("name") or "").strip()
        if not title or len(title) < 2:
            summary.invalid_skipped += 1
            summary.errors.append(f"Row {idx}: missing journal title")
            continue

        raw_status = (rec.get("status") or "LISTED").strip().upper()
        if raw_status not in VALID_STATUSES:
            summary.invalid_skipped += 1
            summary.errors.append(f"Row {idx}: invalid status {raw_status!r}")
            continue

        p_issn = normalise_issn(rec.get("print_issn") or rec.get("issn"))
        e_issn = normalise_issn(rec.get("electronic_issn") or rec.get("eissn"))
        issn_l = normalise_issn(rec.get("issn_l")) or p_issn or e_issn

        # Reject malformed non-empty ISSN strings
        for field_name in ("print_issn", "electronic_issn", "issn", "eissn", "issn_l"):
            raw_val = (rec.get(field_name) or "").strip()
            if raw_val and normalise_issn(raw_val) is None:
                summary.invalid_skipped += 1
                summary.errors.append(f"Row {idx}: invalid {field_name} {raw_val!r}")
                title = ""
                break
        if not title:
            continue

        norm_title = normalise_for_compare(title)
        publisher = (rec.get("publisher") or "").strip() or None
        pub_key = f"{norm_title}::{normalise_for_compare(publisher or '')}"

        dup_issn = next((i for i in (issn_l, p_issn, e_issn) if i and i in seen_issns), None)
        if dup_issn or pub_key in seen_titles:
            summary.duplicates_skipped += 1
            continue

        for i in (issn_l, p_issn, e_issn):
            if i:
                seen_issns.add(i)
        seen_titles.add(pub_key)

        aliases_raw = rec.get("aliases") or []
        if isinstance(aliases_raw, str):
            aliases = [a.strip() for a in aliases_raw.split(";") if a.strip()]
        else:
            aliases = [str(a).strip() for a in aliases_raw if str(a).strip()]

        source_url = (rec.get("source_url") or "").strip() or None
        journal_url = (rec.get("journal_url") or rec.get("url") or "").strip() or None
        cov_start = _parse_iso_date(rec.get("coverage_start_date"))
        cov_end = _parse_iso_date(rec.get("coverage_end_date"))
        cov_raw = (rec.get("coverage_raw") or "").strip() or None
        sr_no_raw = rec.get("sr_no")
        sr_no = int(sr_no_raw) if sr_no_raw is not None and str(sr_no_raw).isdigit() else None

        venue_id = _ensure_venue_and_journal(
            conn,
            title=title,
            print_issn=p_issn,
            electronic_issn=e_issn,
            issn_l=issn_l,
            publisher=publisher,
            aliases=aliases,
        )
        set_venue_listing_provenance(
            conn,
            venue_id=venue_id,
            list_name=list_name,
            status=raw_status,
            source_url=source_url or "https://www.ugc.gov.in/e-book/Final_list_of_UGC-CARE_journals.pdf",
            source_name=source_name,
            source_pub_date=parsed_date,
            ingested=True,
            coverage_start_date=cov_start,
            coverage_end_date=cov_end,
            coverage_raw=cov_raw,
            ugc_sr_no=sr_no,
            journal_url=journal_url,
        )
        summary.inserted += 1

    detail = (
        f"source={source_name}, pub_date={summary.source_pub_date or 'unknown'}, "
        f"inserted={summary.inserted}, duplicates={summary.duplicates_skipped}, "
        f"invalid={summary.invalid_skipped}"
    )
    repo.finish_ingest_run(
        conn,
        run_id,
        "SUCCESS" if summary.inserted > 0 or summary.total_rows == 0 else "FAILED",
        rows_read=summary.total_rows,
        rows_inserted=summary.inserted,
        rows_skipped=summary.duplicates_skipped + summary.invalid_skipped,
        detail=detail[:500],
    )
    return summary


def import_venue_list_text(
    conn,
    content: str,
    *,
    fmt: str,
    list_name: str = "UGC_CARE",
    source_name: str = "Administrator Snapshot",
    source_pub_date: str | None = None,
    allow_outdated: bool = True,
) -> ImportSummary:
    """Parse CSV or JSON text and import into venue_listing."""
    fmt_lower = fmt.strip().lower()
    if fmt_lower == "json":
        payload = json.loads(content)
        records = payload if isinstance(payload, list) else payload.get("records", [])
    elif fmt_lower == "csv":
        reader = csv.DictReader(io.StringIO(content))
        records = list(reader)
    else:
        raise ValueError("Format must be 'csv' or 'json'")

    return import_venue_list_records(
        conn,
        records,
        list_name=list_name,
        source_name=source_name,
        source_pub_date=source_pub_date,
        allow_outdated=allow_outdated,
    )


def verify_venues_for_papers(
    conn,
    paper_ids: list[int],
    *,
    doaj_client: DoajClient | None = None,
    redis_client=None,
    stale_days: int = STALE_DAYS_DOAJ,
) -> dict[int, dict[str, Any]]:
    """Verify DOAJ indexing for matched papers' venues during live submission.

    Never converts missing UGC-CARE data or DOAJ API failures into NOT_LISTED.
    """
    if not paper_ids or conn is None:
        return {}

    placeholders = ", ".join(["%s"] * len(paper_ids))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT p.paper_id, v.venue_id, v.name AS venue_name,
                   v.issn_l, v.venue_kind,
                   j.print_issn, j.electronic_issn
              FROM paper p
              JOIN venue v ON v.venue_id = p.venue_id
              LEFT JOIN journal j ON j.venue_id = v.venue_id
             WHERE p.paper_id IN ({placeholders})
            """,
            paper_ids,
        )
        cols = [c[0] for c in cur.description]
        paper_venues = [dict(zip(cols, row)) for row in cur.fetchall()]

    if not paper_venues:
        return {}

    client = doaj_client or DoajClient(redis_client=redis_client)
    checked_venues: dict[int, dict[str, Any]] = {}

    for pv in paper_venues:
        vid = int(pv["venue_id"])
        if vid in checked_venues:
            continue

        vname = (pv.get("venue_name") or "").strip()
        vkind = (pv.get("venue_kind") or "unknown").lower()
        if "arxiv" in vname.lower() or "biorxiv" in vname.lower() or "medrxiv" in vname.lower():
            vkind = "repository"

        # Check existing DOAJ record freshness
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT status, checked_date, source_url
                  FROM venue_listing
                 WHERE venue_id = %s AND list_name = 'DOAJ'
                 LIMIT 1
                """,
                (vid,),
            )
            existing = cur.fetchone()

        is_fresh = False
        if existing and existing[1] is not None and existing[0] in (STATUS_LISTED, STATUS_NOT_LISTED):
            age = (date.today() - existing[1]).days
            if age <= stale_days:
                is_fresh = True
                checked_venues[vid] = {"doaj_status": existing[0], "source_url": existing[2]}

        if is_fresh:
            continue

        if vkind not in ANSWERABLE_KINDS:
            set_venue_listing_provenance(
                conn,
                venue_id=vid,
                list_name=DOAJ_LIST_NAME,
                status=STATUS_UNKNOWN,
                source_url=None,
                source_name="DOAJ (non-journal venue)",
                ingested=False,
            )
            checked_venues[vid] = {"doaj_status": STATUS_UNKNOWN, "source_url": None}
            continue

        answer = client.lookup_journal(
            vname,
            issn=pv.get("issn_l"),
            print_issn=pv.get("print_issn"),
            electronic_issn=pv.get("electronic_issn"),
            venue_kind=vkind,
        )
        # Preserve an existing valid DOAJ answer if the live API failed transiently
        if answer.status == STATUS_UNKNOWN and answer.error and existing and existing[0] in (STATUS_LISTED, STATUS_NOT_LISTED):
            checked_venues[vid] = {"doaj_status": existing[0], "source_url": existing[2]}
            continue

        set_venue_listing_provenance(
            conn,
            venue_id=vid,
            list_name=DOAJ_LIST_NAME,
            status=answer.status,
            source_url=answer.source_url,
            source_name="DOAJ API v2",
            ingested=False,
        )
        checked_venues[vid] = {"doaj_status": answer.status, "source_url": answer.source_url}

    return checked_venues


def has_ugc_care_snapshot(conn) -> bool:
    """Return True if at least one historical UGC-CARE record is stored in MySQL."""
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM venue_listing WHERE list_name = 'UGC_CARE' LIMIT 1")
            return cur.fetchone() is not None
    except Exception:
        return False


def evaluate_historical_ugc_care(
    ugc_row: dict | None,
    *,
    pub_year: int | None,
    identity_confirmed: bool,
    snapshot_loaded: bool,
) -> dict[str, str | None]:
    """Evaluate historical UGC-CARE status for a matched journal & publication year.

    Returns dict with keys:
      status: HISTORICALLY_LISTED | NOT_FOUND_IN_FINAL_LIST | LISTING_PERIOD_EXPIRED
              | IDENTITY_UNCONFIRMED | DATA_UNAVAILABLE
      coverage_period: human-readable coverage dates or None
      pub_date_comparison: comparison of paper pub_year vs coverage period
      note: explicit historical disclaimer (never claims current UGC approval)
    """
    if not identity_confirmed:
        return {
            "status": "IDENTITY_UNCONFIRMED",
            "coverage_period": None,
            "pub_date_comparison": "Paper or journal identity could not be confirmed.",
            "note": "Historical UGC-CARE verification requires confirmed paper/journal identity.",
        }

    if not snapshot_loaded:
        return {
            "status": "DATA_UNAVAILABLE",
            "coverage_period": None,
            "pub_date_comparison": "No historical UGC-CARE snapshot is loaded in the database.",
            "note": "UGC-CARE was discontinued in Feb 2025; import the official final PDF/JSON snapshot to enable historical lookup.",
        }

    if ugc_row is None:
        return {
            "status": "NOT_FOUND_IN_FINAL_LIST",
            "coverage_period": None,
            "pub_date_comparison": (
                f"Paper year {pub_year} — journal not present in the final 1,474-journal UGC-CARE snapshot (as of 10 Feb 2025)."
                if pub_year else "Journal not present in the final 1,474-journal UGC-CARE snapshot (as of 10 Feb 2025)."
            ),
            "note": "Absence from the historical UGC-CARE snapshot is not a judgement of journal quality (international journals like IEEE/Nature/PLoS are not in this India-specific list).",
        }

    cov_start = ugc_row.get("coverage_start_date")
    cov_end = ugc_row.get("coverage_end_date")
    cov_raw = ugc_row.get("coverage_raw")
    cov_display = cov_raw or (
        f"{cov_start} to {cov_end}" if (cov_start and cov_end) else "Dates not recorded"
    )

    start_yr = cov_start.year if hasattr(cov_start, "year") else (int(str(cov_start)[:4]) if cov_start else None)
    end_yr = cov_end.year if hasattr(cov_end, "year") else (int(str(cov_end)[:4]) if cov_end else None)

    if ugc_row.get("status") == "DELISTED":
        return {
            "status": "LISTING_PERIOD_EXPIRED",
            "coverage_period": cov_display,
            "pub_date_comparison": (
                f"Paper published {pub_year}; journal marked DELISTED in historical record ({cov_display})."
                if pub_year else f"Journal marked DELISTED in historical record ({cov_display})."
            ),
            "note": "Historical reference only (UGC-CARE discontinued Feb 2025); does not imply current UGC approval.",
        }

    if pub_year is not None and end_yr is not None and pub_year > end_yr:
        return {
            "status": "LISTING_PERIOD_EXPIRED",
            "coverage_period": cov_display,
            "pub_date_comparison": f"Paper published {pub_year}, after historical coverage ended ({cov_display}).",
            "note": "Historical coverage period expired prior to publication year. UGC-CARE was discontinued in Feb 2025.",
        }

    if pub_year is not None and start_yr is not None and pub_year < start_yr:
        return {
            "status": "LISTING_PERIOD_EXPIRED",
            "coverage_period": cov_display,
            "pub_date_comparison": f"Paper published {pub_year}, before historical coverage began ({cov_display}).",
            "note": "Paper predates the journal's historical UGC-CARE coverage start date.",
        }

    comp = (
        f"Paper published {pub_year}, within historical coverage ({cov_display})."
        if pub_year else f"Listed in historical snapshot ({cov_display}); paper year unknown."
    )
    return {
        "status": "HISTORICALLY_LISTED",
        "coverage_period": cov_display,
        "pub_date_comparison": comp,
        "note": "Historical reference only (as of 10 Feb 2025; UGC-CARE discontinued). Does not imply current UGC approval.",
    }


def assess_ugc_suggestive_parameters(
    *,
    journal_name: str | None,
    print_issn: str | None,
    electronic_issn: str | None,
    issn_l: str | None,
    publisher: str | None,
    journal_url: str | None,
    paper_doi: str | None,
    doaj_status: str,
    historical_ugc_status: str,
    source_labels: list[str],
) -> list[dict[str, str]]:
    """Assess available evidence against UGC's 16 July 2025 Suggestive Parameters.

    Does NOT claim UGC certification or approval.
    """
    issns = [i for i in (print_issn, electronic_issn, issn_l) if i]
    issn_str = ", ".join(dict.fromkeys(issns))

    rows: list[dict[str, str]] = [
        {
            "parameter": "1. Journal Identification & ISSN (1.1–1.2)",
            "status": "VERIFIED" if issn_str else ("PARTIAL" if journal_name else "MISSING"),
            "evidence": f"{journal_name or 'Unknown'} (ISSN: {issn_str or 'none'})",
            "source": "Crossref / OpenAlex / UGC Snapshot" if issn_str else "Paper metadata",
            "missing": "" if issn_str else "Verified Print or Electronic ISSN",
        },
        {
            "parameter": "2. Website, Publisher & Contact Transparency (1.4, 1.6)",
            "status": "VERIFIED" if (journal_url and publisher) else ("PARTIAL" if (journal_url or publisher) else "MISSING"),
            "evidence": f"Publisher: {publisher or '—'}; URL: {journal_url or '—'}",
            "source": "UGC Snapshot / Crossref" if (journal_url or publisher) else "None",
            "missing": "" if (journal_url and publisher) else "Publisher address and/or HTTPS journal website",
        },
        {
            "parameter": "3. Peer-Review & Open-Access Policy (1.5, 1.7, 4.2)",
            "status": "VERIFIED" if doaj_status == "LISTED" else "MANUAL_CHECK_NEEDED",
            "evidence": "DOAJ-indexed (editorial & peer-review criteria audited)" if doaj_status == "LISTED" else f"DOAJ status: {doaj_status}",
            "source": "DOAJ API v2",
            "missing": "" if doaj_status == "LISTED" else "Peer-review & access policy require publisher page check",
        },
        {
            "parameter": "4. Editorial Board Transparency (2.1–2.3)",
            "status": "MANUAL_CHECK_NEEDED",
            "evidence": "Not available via bibliographic APIs",
            "source": "Not queried",
            "missing": "Editorial board names, affiliations, and governance disclosure",
        },
        {
            "parameter": "5. Editorial Policies & Fee Disclosure (3.1–3.5)",
            "status": "PARTIAL" if doaj_status == "LISTED" else "MANUAL_CHECK_NEEDED",
            "evidence": "DOAJ enforces APC & aims/scope disclosure" if doaj_status == "LISTED" else "Not available via bibliographic APIs",
            "source": "DOAJ API v2" if doaj_status == "LISTED" else "Not queried",
            "missing": "Turnaround time, plagiarism policy & COI disclosures",
        },
        {
            "parameter": "6. Digital Standards & Persistent DOI (5.1–5.3)",
            "status": "VERIFIED" if paper_doi else "MISSING",
            "evidence": f"Article DOI assigned ({paper_doi})" if paper_doi else "No DOI recorded on matched paper",
            "source": "Crossref / OpenAlex" if paper_doi else "None",
            "missing": "" if paper_doi else "Persistent DOI & standardized article metadata",
        },
        {
            "parameter": "7. Research Ethics & Retraction Handling (6.1–6.4)",
            "status": "VERIFIED" if any(s in source_labels for s in ("Crossref", "Retraction Watch", "OpenAlex")) else "PARTIAL",
            "evidence": f"Checked against {', '.join(source_labels)}" if source_labels else "No retraction registries checked",
            "source": "Retraction Watch / Crossref / OpenAlex",
            "missing": "COPE membership & ethics statement require publisher page check",
        },
        {
            "parameter": "8. Indexing & Discoverability (7.1–7.2, 8.1–8.3)",
            "status": "VERIFIED" if (doaj_status == "LISTED" or historical_ugc_status == "HISTORICALLY_LISTED" or source_labels) else "PARTIAL",
            "evidence": f"DOAJ: {doaj_status}; Historical UGC-CARE: {historical_ugc_status}; Indexed in: {', '.join(source_labels) or '—'}",
            "source": "DOAJ / UGC Archive / Crossref / OpenAlex / PubMed",
            "missing": "Scopus / Web of Science coverage (subscription-gated)",
        },
    ]
    return rows

