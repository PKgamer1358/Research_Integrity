"""Ingest the Retraction Watch CSV mirror into MySQL.

Reads from a LOCAL path — this script never fetches from the network. Clone the
mirror first:

    git clone https://gitlab.com/crossref/retraction-watch-data \\
        data/retraction-watch-data

Idempotent: a record already present (matched on its Retraction Watch record id)
is skipped, so running this twice adds no rows and cannot double-fire the Phase 2
retraction trigger (docs/16 Phase 0 item 4).

Usage:
    python scripts/ingest_retraction_watch.py
    python scripts/ingest_retraction_watch.py --limit 500      # smoke test
    python scripts/ingest_retraction_watch.py --dry-run        # parse only
    python scripts/ingest_retraction_watch.py --csv path/to.csv
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.matching.doi import normalise_doi  # noqa: E402
from app.matching.matcher import (  # noqa: E402
    canonical_author_name,
    canonical_venue_name,
)
from app.repositories import db, retraction_repo as repo  # noqa: E402

DEFAULT_CSV = PROJECT_ROOT / "data" / "retraction-watch-data" / "retraction_watch.csv"
JOB_NAME = "retraction_watch_ingest"
CHUNK_SIZE = 2000

# The upstream date format is US month-first with no zero padding and an always-
# midnight time component: "2/9/2024 0:00" (data-inspection.md §7). MySQL will not
# parse this implicitly.
RW_DATE_FORMAT = "%m/%d/%Y %H:%M"

# Exactly the four values the corpus uses (data-inspection.md §2). Anything else
# is a sign the upstream vocabulary changed and we should notice rather than
# silently coerce.
VALID_NATURES = frozenset({
    "Retraction", "Correction", "Expression of concern", "Reinstatement",
})
VALID_PAYWALLED = frozenset({"Yes", "No", "Unknown"})

MAX_TITLE_LEN = 1000
MAX_ARTICLE_TYPE_LEN = 64
MAX_PUBMED_LEN = 16
MAX_NOTES_LEN = 60_000
# author.display_name is VARCHAR(255). The longest name in the current
# corpus is 108 characters, so anything longer is a malformed cell rather
# than a name, and silently truncating it would mint a bogus author.
MAX_AUTHOR_NAME_LEN = 255
# venue.name is VARCHAR(512) and venue.publisher likewise. The longest
# journal name in the current corpus is 455 characters.
MAX_VENUE_NAME_LEN = 512


@dataclass
class RwRow:
    """One parsed Retraction Watch record."""

    rw_record_id: str
    title: str
    nature: str
    original_doi: str | None = None
    original_pubmed_id: str | None = None
    original_year: int | None = None
    retraction_date: date | None = None
    notice_doi: str | None = None
    notice_pubmed_id: str | None = None
    article_type: str | None = None
    paywalled: str = "Unknown"
    notes: str | None = None
    reasons: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    venue_name: str | None = None
    venue_publisher: str | None = None
    venue_kind: str = "unknown"


@dataclass
class Stats:
    read: int = 0
    parsed: int = 0
    skipped_existing: int = 0
    skipped_malformed: int = 0
    papers_with_doi: int = 0
    papers_without_doi: int = 0
    retractions_inserted: int = 0
    reason_links: int = 0
    distinct_authors: int = 0
    distinct_venues: int = 0
    papers_linked_to_venue: int = 0
    author_links: int = 0
    papers_flagged: int = 0
    unknown_natures: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def parse_date(value: str | None) -> date | None:
    """Parse the upstream M/D/YYYY H:MM form. Returns None for blank or malformed.

    7,028 rows carry the reason 'Date of Article and/or Notice Unknown', so a
    missing date is expected data, not an error.
    """
    cleaned = _clean(value)
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, RW_DATE_FORMAT).date()
    except ValueError:
        # Some rows omit the time component entirely.
        try:
            return datetime.strptime(cleaned, "%m/%d/%Y").date()
        except ValueError:
            return None


def parse_pubmed_id(value: str | None) -> str | None:
    """Upstream uses blank OR the literal 0 to mean 'no PubMed ID'."""
    cleaned = _clean(value)
    if not cleaned or cleaned == "0":
        return None
    return cleaned[:MAX_PUBMED_LEN]


def split_multivalued(value: str | None) -> list[str]:
    """Split a semicolon-joined cell. Upstream convention per their README."""
    cleaned = _clean(value)
    if not cleaned:
        return []
    return [part.strip() for part in cleaned.split(";") if part.strip()]


def parse_authors(value: str | None) -> list[str]:
    """Author names from the semicolon-joined Author cell, in listed order.

    The cell is populated on 100% of rows and holds up to 88 names, median 3
    (docs/design/data-inspection.md). Names are canonicalised so that Unicode
    punctuation variants do not split one person into several authors, and
    de-duplicated within the row while PRESERVING ORDER, because author_order
    is stored and the first position is the one that matters.
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for raw_name in split_multivalued(value):
        name = canonical_author_name(raw_name)
        if not name or len(name) > MAX_AUTHOR_NAME_LEN:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(name)
    return ordered


# Venue-kind patterns, checked in this order. Measured against the 8,761
# distinct journal names in the corpus: 9 repository, 628 conference, 11 book,
# 8,113 journal.
#
# THE KIND IS NOT COSMETIC — it decides whether absence from DOAJ means
# anything. DOAJ indexes open-access JOURNALS. It does not index conference
# proceedings or preprint servers, so recording "not in DOAJ" for one of those
# would manufacture a venue flag that says nothing about legitimacy. 628 of
# these venues are conferences; that is 628 false flags avoided.
_VENUE_REPOSITORY_RE = re.compile(
    r"\b(arxiv|biorxiv|medrxiv|chemrxiv|ssrn|preprints?|research\s+square"
    r"|osf\s+preprints|zenodo|figshare)\b", re.IGNORECASE)
# NO WORD BOUNDARY on the left. "2010 2nd IEEE InternationalConference on
# Network Infrastructure" is real data, and \bconference\b does not match it.
_VENUE_CONFERENCE_RE = re.compile(
    r"(conference|proceedings|symposium|workshop|congress|convention"
    r"|colloquium)", re.IGNORECASE)

# Abbreviated forms, which the word list above misses entirely:
# "2010 Intl Conf Innovative Computing", "2011 2nd Intl Conf on ...".
_VENUE_CONFERENCE_ABBREV_RE = re.compile(
    r"\b(conf|procs?|symp|wksp)\b\.?", re.IGNORECASE)

# "2006 Bipolar/BiCMOS Circuits and Technology Meeting". Only 6 names in the
# corpus, all conferences.
_VENUE_MEETING_RE = re.compile(r"\bmeeting\b", re.IGNORECASE)

# A FOUR-DIGIT YEAR ANYWHERE in the name is the strongest signal available,
# and it is what lets the rules above stay narrow. Conference proceedings
# carry the year constantly and in every position — "2011 5th International
# Conference on ...", "AFRICON 2015", "AHFE 2021: Advances in ...",
# "Interspeech 2025" — while journals essentially never do.
#
# MEASURED, not assumed. Of the 64 names holding a year that no other rule
# catches, 62 are conferences. The two that are not are `Periodontology 2000`
# (a real Wiley journal, where 2000 is part of the title) and
# `Der österreichische Ständestaat 1934-1938` (a book).
#
# Those two are accepted because THE TWO ERRORS ARE NOT SYMMETRIC, which is
# the same reasoning the 0.820 match threshold rests on:
#
#   conference mistaken for a journal -> DOAJ is asked -> NOT_LISTED -> a
#       venue flag appears on somebody's reference, which is an accusation
#       the data does not support
#   journal mistaken for a conference -> DOAJ is not asked -> UNKNOWN -> no
#       flag and no claim, just a gap in coverage
#
# So the bias runs toward conference: 62 false flags avoided at the cost of 2
# venues we decline to have an opinion about.
#
# It is also why there is deliberately NO "forum" rule. `\bforum\b` matches
# 33 names of which only about three are conferences — Forum Mathematicum,
# Semigroup Forum, Computer Graphics Forum, Sociological Forum and JAMA
# Health Forum are all journals. The genuine "Forum on ..." conferences all
# carry a year, so this rule catches them without that cost.
_VENUE_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_VENUE_BOOK_RE = re.compile(
    r"\b(handbook|encyclopedia|encyclopaedia|lecture\s+notes|book\s+series)\b",
    re.IGNORECASE)


def parse_venue_name(value: str | None) -> str | None:
    """A venue or publisher name from the CSV.

    Canonicalised with the same function author names use, so a venue
    containing a no-break space or a U+2010 hyphen does not become a second
    row for the same journal. The Journal column carries tabs as well, which
    the whitespace collapse absorbs.

    Only 2 of 8,761 names contain a semicolon, so unlike Author and Reason
    this column is NOT multi-valued and must not be split — splitting would
    turn two legitimate names into four fragments.
    """
    cleaned = canonical_venue_name(_clean(value) or "")
    if not cleaned or len(cleaned) > MAX_VENUE_NAME_LEN:
        # Over the column width means a malformed cell rather than a name.
        # Truncating would mint a venue that does not exist and then attach
        # papers to it.
        return None
    return cleaned


def detect_venue_kind(value: str | None) -> str:
    """Classify a venue name into the venue_kind ENUM.

    Repository is checked before conference because a preprint server name
    can contain "Proceedings"; conference before book because conference
    volumes are often published as "Lecture Notes in ...".
    """
    name = _clean(value) or ""
    if not name:
        return "unknown"
    if _VENUE_REPOSITORY_RE.search(name):
        return "repository"
    if (_VENUE_CONFERENCE_RE.search(name)
            or _VENUE_CONFERENCE_ABBREV_RE.search(name)
            or _VENUE_MEETING_RE.search(name)
            or _VENUE_YEAR_RE.search(name)):
        return "conference"
    if _VENUE_BOOK_RE.search(name):
        return "book"
    return "journal"


def parse_row(raw: dict, stats: Stats) -> RwRow | None:
    """Turn one CSV row into an RwRow, or None if it cannot be used."""
    record_id = _clean(raw.get("Record ID"))
    if not record_id:
        stats.skipped_malformed += 1
        return None

    nature = _clean(raw.get("RetractionNature"))
    if nature not in VALID_NATURES:
        # Record it rather than guessing — an unexpected value means the upstream
        # controlled vocabulary changed and the ENUM needs a migration.
        stats.unknown_natures[nature or "(blank)"] = (
            stats.unknown_natures.get(nature or "(blank)", 0) + 1
        )
        stats.skipped_malformed += 1
        return None

    title = _clean(raw.get("Title")) or "[no title recorded]"

    paywalled = _clean(raw.get("Paywalled")) or "Unknown"
    if paywalled not in VALID_PAYWALLED:
        paywalled = "Unknown"

    original_date = parse_date(raw.get("OriginalPaperDate"))

    # article_type is semicolon-joined; the first value is the primary type.
    article_types = split_multivalued(raw.get("ArticleType"))
    article_type = article_types[0][:MAX_ARTICLE_TYPE_LEN] if article_types else None

    notes = _clean(raw.get("Notes"))

    return RwRow(
        rw_record_id=record_id[:32],
        title=title[:MAX_TITLE_LEN],
        nature=nature,
        original_doi=normalise_doi(raw.get("OriginalPaperDOI")),
        original_pubmed_id=parse_pubmed_id(raw.get("OriginalPaperPubMedID")),
        original_year=original_date.year if original_date else None,
        retraction_date=parse_date(raw.get("RetractionDate")),
        notice_doi=normalise_doi(raw.get("RetractionDOI")),
        notice_pubmed_id=parse_pubmed_id(raw.get("RetractionPubMedID")),
        article_type=article_type,
        paywalled=paywalled,
        notes=notes[:MAX_NOTES_LEN] if notes else None,
        reasons=split_multivalued(raw.get("Reason")),
        authors=parse_authors(raw.get("Author")),
        venue_name=parse_venue_name(raw.get("Journal")),
        venue_publisher=parse_venue_name(raw.get("Publisher")),
        venue_kind=detect_venue_kind(raw.get("Journal")),
    )


def read_csv(path: Path, stats: Stats, limit: int | None = None) -> list[RwRow]:
    """Parse the whole CSV into memory.

    72,831 rows of dataclasses is well under 200 MB, and holding them lets the
    batching phases below group work efficiently instead of per-row round trips.
    """
    csv.field_size_limit(10_000_000)
    rows: list[RwRow] = []
    with path.open(newline="", encoding="utf-8", errors="replace") as handle:
        reader = csv.DictReader(handle)
        for raw in reader:
            stats.read += 1
            parsed = parse_row(raw, stats)
            if parsed is not None:
                rows.append(parsed)
                stats.parsed += 1
            if limit and stats.read >= limit:
                break
    return rows


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

def ingest(rows: list[RwRow], stats: Stats, source_asof: datetime | None) -> None:
    """Write parsed rows to MySQL in batched phases."""
    with db.transaction() as conn:
        run_id = repo.start_ingest_run(conn, JOB_NAME, source_asof)
        try:
            already = repo.existing_rw_record_ids(conn)
            new_rows = [r for r in rows if r.rw_record_id not in already]
            stats.skipped_existing = len(rows) - len(new_rows)

            if not new_rows:
                print(f"  All {len(rows):,} records already present — nothing to insert.")
                repo.finish_ingest_run(
                    conn, run_id, "SUCCESS",
                    rows_read=stats.read, rows_skipped=stats.skipped_existing,
                    detail="no new records",
                )
                return

            print(f"  {len(new_rows):,} new record(s); "
                  f"{stats.skipped_existing:,} already present.")

            # -- Phase 1: reason vocabulary ---------------------------------
            all_reasons = {reason for row in new_rows for reason in row.reasons}
            reason_ids = repo.upsert_reason_vocabulary(conn, all_reasons)
            print(f"  Reason vocabulary: {len(reason_ids):,} distinct term(s).")

            # -- Phase 2 & 3: papers ---------------------------------------
            paper_id_by_doi: dict[str, int] = {}
            rows_with_doi = [r for r in new_rows if r.original_doi]
            rows_without_doi = [r for r in new_rows if not r.original_doi]
            stats.papers_with_doi = len(rows_with_doi)
            stats.papers_without_doi = len(rows_without_doi)

            for start in range(0, len(rows_with_doi), CHUNK_SIZE):
                chunk = rows_with_doi[start:start + CHUNK_SIZE]
                repo.upsert_papers_by_doi(conn, [
                    (r.original_doi, r.title, r.original_year,
                     r.original_pubmed_id, r.article_type)
                    for r in chunk
                ])
            if rows_with_doi:
                unique_dois = sorted({r.original_doi for r in rows_with_doi})
                paper_id_by_doi = repo.map_dois_to_paper_ids(conn, unique_dois)
                print(f"  Papers with DOI: {len(unique_dois):,} unique, "
                      f"{len(paper_id_by_doi):,} mapped.")

            paper_id_by_record: dict[str, int] = {}
            for row in rows_without_doi:
                paper_id_by_record[row.rw_record_id] = repo.insert_paper_without_doi(
                    conn, row.title, row.original_year,
                    row.original_pubmed_id, row.article_type,
                )
            if rows_without_doi:
                print(f"  Papers without DOI: {len(rows_without_doi):,} inserted "
                      "(cannot be deduplicated by DOI).")

            # -- Phase 4: retractions --------------------------------------
            retraction_rows = []
            for row in new_rows:
                paper_id = (
                    paper_id_by_doi.get(row.original_doi)
                    if row.original_doi
                    else paper_id_by_record.get(row.rw_record_id)
                )
                if paper_id is None:
                    stats.skipped_malformed += 1
                    continue
                retraction_rows.append((
                    paper_id, row.rw_record_id, row.nature, row.retraction_date,
                    row.notice_doi, row.notice_pubmed_id, row.paywalled,
                    row.notes, "retraction_watch",
                ))

            for start in range(0, len(retraction_rows), CHUNK_SIZE):
                chunk = retraction_rows[start:start + CHUNK_SIZE]
                stats.retractions_inserted += repo.insert_retractions(conn, chunk)
            print(f"  Retraction notices inserted: {stats.retractions_inserted:,}")

            # -- Phase 5: reason links -------------------------------------
            record_ids = [r.rw_record_id for r in new_rows if r.reasons]
            retraction_id_by_record = repo.map_rw_record_ids_to_retraction_ids(
                conn, record_ids
            )
            pairs: list[tuple[int, int]] = []
            for row in new_rows:
                retraction_id = retraction_id_by_record.get(row.rw_record_id)
                if retraction_id is None:
                    continue
                for reason in row.reasons:
                    reason_id = reason_ids.get(reason)
                    if reason_id is not None:
                        pairs.append((retraction_id, reason_id))

            for start in range(0, len(pairs), CHUNK_SIZE):
                chunk = pairs[start:start + CHUNK_SIZE]
                stats.reason_links += repo.link_retraction_reasons(conn, chunk)
            print(f"  Reason links created: {stats.reason_links:,}")

            # -- Phase 5c: venues ------------------------------------------
            # Journal and Publisher are populated on 100% of rows and were
            # being dropped entirely, which left VENUE_FLAG a demo fixture
            # and the graded v_venue_risk view running over one row.
            stats.distinct_venues, stats.papers_linked_to_venue = _load_venues(
                conn, new_rows, paper_id_by_doi, paper_id_by_record)

            # -- Phase 5b: authorship --------------------------------------
            # Mirrors the reason-vocabulary shape: upsert the distinct values,
            # then link. Without this the author_overlap term in the
            # confidence formula is 0.0 for every candidate, which caps a
            # non-DOI match at 0.750 against a 0.820 threshold and makes the
            # fuzzy branch of the cascade unreachable — see migration 007.
            all_authors = {name for row in new_rows for name in row.authors}
            author_ids = repo.upsert_authors(conn, all_authors)
            stats.distinct_authors = len(author_ids)
            print(f"  Authors: {len(author_ids):,} distinct name(s).")

            authorship_rows: list[tuple[int, int, int]] = []
            for row in new_rows:
                paper_id = (
                    paper_id_by_doi.get(row.original_doi)
                    if row.original_doi
                    else paper_id_by_record.get(row.rw_record_id)
                )
                if paper_id is None:
                    continue
                for order, name in enumerate(row.authors, start=1):
                    author_id = author_ids.get(name)
                    if author_id is not None:
                        authorship_rows.append((paper_id, author_id, order))

            for start in range(0, len(authorship_rows), CHUNK_SIZE):
                chunk = authorship_rows[start:start + CHUNK_SIZE]
                stats.author_links += repo.link_authorships(conn, chunk)
            print(f"  Authorship links created: {stats.author_links:,}")

            # -- Phase 6: is_retracted backfill ----------------------------
            stats.papers_flagged = repo.recompute_is_retracted(conn)
            print(f"  Papers re-evaluated for is_retracted: {stats.papers_flagged:,}")

            repo.finish_ingest_run(
                conn, run_id, "SUCCESS",
                rows_read=stats.read,
                rows_inserted=stats.retractions_inserted,
                rows_skipped=stats.skipped_existing + stats.skipped_malformed,
                detail=(f"{stats.reason_links} reason links; "
                        f"{stats.papers_flagged} papers flagged"),
            )
        except Exception as exc:
            # The surrounding transaction() context manager rolls back, so this
            # bookkeeping write would be lost too. Record the failure on its own
            # connection so the ingest_run row survives.
            with db.transaction() as audit_conn:
                repo.finish_ingest_run(
                    audit_conn, run_id, "FAILED",
                    rows_read=stats.read,
                    detail=f"{type(exc).__name__}: {exc}"[:1000],
                )
            raise


def _load_venues(conn, rows: list[RwRow], paper_id_by_doi: dict,
                 paper_id_by_record: dict) -> tuple[int, int]:
    """Upsert venues and link papers to them. Returns (venues, links).

    Shared by the full ingest and --backfill-venues so the two cannot drift;
    the only difference between them is how a row resolves to a paper_id.
    """
    venues = [
        (row.venue_name, row.venue_publisher, row.venue_kind)
        for row in rows if row.venue_name
    ]
    venue_ids = repo.upsert_venues(conn, venues)
    print(f"  Venues: {len(venue_ids):,} distinct name(s).")

    pairs: list[tuple[int, int]] = []
    for row in rows:
        if not row.venue_name:
            continue
        venue_id = venue_ids.get(row.venue_name)
        if venue_id is None:
            continue

        # BOTH maps are tried, not one or the other on the strength of
        # whether the row carries a DOI. The elsewhere-in-this-file idiom
        # (`by_doi if row.original_doi else by_record`) is correct during a
        # full ingest, where the DOI map is populated — but the backfill
        # resolves every row through the retraction table and passes no DOI
        # map at all. Choosing on the DOI meant the 91.8% of rows that have
        # one looked themselves up in an empty dict and were skipped: 5,951
        # papers linked instead of 72,399, which is exactly the 8.17% with no
        # DOI falling through to the second branch.
        paper_id = None
        if row.original_doi:
            paper_id = paper_id_by_doi.get(row.original_doi)
        if paper_id is None:
            paper_id = paper_id_by_record.get(row.rw_record_id)

        if paper_id is not None:
            pairs.append((venue_id, paper_id))

    linked = 0
    for start in range(0, len(pairs), CHUNK_SIZE):
        linked += repo.link_papers_to_venues(conn, pairs[start:start + CHUNK_SIZE])
    print(f"  Papers linked to a venue: {linked:,}")
    return len(venue_ids), linked


def backfill_venues(rows: list[RwRow], stats: Stats) -> None:
    """Load venues for papers that are ALREADY ingested.

    The same reason backfill_authors exists: ingest() is idempotent on
    rw_record_id, so with the corpus already loaded every row is "already
    present" and the new phase would never run.

    Safe to re-run. upsert_venues is an upsert, and link_papers_to_venues
    only writes where venue_id IS NULL.
    """
    with db.transaction() as conn:
        run_id = repo.start_ingest_run(conn, f"{JOB_NAME}:venues", None)
        try:
            by_record = repo.map_rw_record_ids_to_paper_ids(
                conn, [r.rw_record_id for r in rows]
            )
            print(f"  Resolved {len(by_record):,} of {len(rows):,} record(s) "
                  "to an existing paper.")

            stats.distinct_venues, stats.papers_linked_to_venue = _load_venues(
                conn, rows, {}, by_record)

            repo.finish_ingest_run(
                conn, run_id, "SUCCESS",
                rows_read=len(rows),
                rows_updated=stats.papers_linked_to_venue,
                detail=(f"{stats.distinct_venues} venues; "
                        f"{stats.papers_linked_to_venue} papers linked"),
            )
        except Exception as exc:
            with db.transaction() as audit_conn:
                repo.finish_ingest_run(
                    audit_conn, run_id, "FAILED",
                    rows_read=len(rows),
                    detail=f"{type(exc).__name__}: {exc}"[:1000],
                )
            raise


def backfill_authors(rows: list[RwRow], stats: Stats) -> None:
    """Load authorship for papers that are ALREADY ingested.

    Needed because ingest() is idempotent on rw_record_id: with the corpus
    already loaded, every row is "already present" and the new Phase 5b would
    never run. This resolves each CSV row to its existing paper_id through the
    retraction table — the same join the original ingest made — and links the
    authors it finds.

    Safe to re-run. upsert_authors is an upsert and link_authorships uses
    INSERT IGNORE, so a second pass adds nothing and changes nothing.
    """
    with db.transaction() as conn:
        run_id = repo.start_ingest_run(conn, f"{JOB_NAME}:authors", None)
        try:
            by_record = repo.map_rw_record_ids_to_paper_ids(
                conn, [r.rw_record_id for r in rows]
            )
            print(f"  Resolved {len(by_record):,} of {len(rows):,} record(s) "
                  "to an existing paper.")

            all_authors = {name for row in rows for name in row.authors}
            author_ids = repo.upsert_authors(conn, all_authors)
            stats.distinct_authors = len(author_ids)
            print(f"  Authors: {len(author_ids):,} distinct name(s).")

            authorship_rows: list[tuple[int, int, int]] = []
            for row in rows:
                paper_id = by_record.get(row.rw_record_id)
                if paper_id is None:
                    continue
                for order, name in enumerate(row.authors, start=1):
                    author_id = author_ids.get(name)
                    if author_id is not None:
                        authorship_rows.append((paper_id, author_id, order))

            for start in range(0, len(authorship_rows), CHUNK_SIZE):
                chunk = authorship_rows[start:start + CHUNK_SIZE]
                stats.author_links += repo.link_authorships(conn, chunk)
            print(f"  Authorship links created: {stats.author_links:,}")

            repo.finish_ingest_run(
                conn, run_id, "SUCCESS",
                rows_read=len(rows), rows_inserted=stats.author_links,
                detail=(f"{stats.distinct_authors} distinct authors; "
                        f"{stats.author_links} links"),
            )
        except Exception as exc:
            with db.transaction() as audit_conn:
                repo.finish_ingest_run(
                    audit_conn, run_id, "FAILED",
                    rows_read=len(rows),
                    detail=f"{type(exc).__name__}: {exc}"[:1000],
                )
            raise


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def source_timestamp(csv_path: Path) -> datetime | None:
    """Best-effort 'data as of' from the mirror's README, else the file mtime.

    integrity_report.rw_data_asof needs this: a report generated against a stale
    snapshot is wrong in a way the user cannot detect unless we tell them
    (docs/00 non-negotiable #5).
    """
    readme = csv_path.parent / "README.md"
    if readme.exists():
        import re
        text = readme.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"generated on (\d{4}-\d{2}-\d{2})", text)
        if match:
            try:
                return datetime.strptime(match.group(1), "%Y-%m-%d")
            except ValueError:
                pass
    try:
        return datetime.fromtimestamp(csv_path.stat().st_mtime)
    except OSError:
        return None


def print_summary(stats: Stats) -> None:
    print()
    print("=" * 62)
    print("INGEST SUMMARY")
    print("=" * 62)
    print(f"  CSV rows read              {stats.read:>10,}")
    print(f"  Parsed successfully        {stats.parsed:>10,}")
    print(f"  Skipped (already present)  {stats.skipped_existing:>10,}")
    print(f"  Skipped (malformed)        {stats.skipped_malformed:>10,}")
    print(f"  Papers with DOI            {stats.papers_with_doi:>10,}")
    print(f"  Papers without DOI         {stats.papers_without_doi:>10,}")
    print(f"  Retraction notices added   {stats.retractions_inserted:>10,}")
    print(f"  Reason links added         {stats.reason_links:>10,}")
    print(f"  Distinct author names      {stats.distinct_authors:>10,}")
    print(f"  Authorship links added     {stats.author_links:>10,}")
    print(f"  Distinct venues            {stats.distinct_venues:>10,}")
    print(f"  Papers linked to a venue   {stats.papers_linked_to_venue:>10,}")
    print(f"  Papers flagged retracted   {stats.papers_flagged:>10,}")
    if stats.unknown_natures:
        print()
        print("  WARNING — unexpected RetractionNature values (ENUM may need a")
        print("  migration; these rows were skipped):")
        for value, count in sorted(stats.unknown_natures.items(),
                                   key=lambda kv: -kv[1]):
            print(f"    {value!r}: {count:,}")
    print("=" * 62)


def main() -> int:
    parser = argparse.ArgumentParser(description="Ingest the Retraction Watch CSV")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV,
                        help=f"path to retraction_watch.csv (default: {DEFAULT_CSV})")
    parser.add_argument("--limit", type=int, default=None,
                        help="stop after N CSV rows (smoke testing)")
    parser.add_argument("--dry-run", action="store_true",
                        help="parse and report, write nothing")
    parser.add_argument("--backfill-venues", action="store_true",
                        help="load venues for already-ingested papers "
                             "and do nothing else (safe to re-run)")
    parser.add_argument("--backfill-authors", action="store_true",
                        help="load authorship for already-ingested papers "
                             "and do nothing else (safe to re-run)")
    args = parser.parse_args()

    if not args.csv.exists():
        print(
            f"ERROR: {args.csv} not found.\n"
            "Clone the mirror first:\n"
            "  git clone https://gitlab.com/crossref/retraction-watch-data "
            "data/retraction-watch-data",
            file=sys.stderr,
        )
        return 1

    stats = Stats()
    asof = source_timestamp(args.csv)

    print(f"Reading {args.csv}")
    if asof:
        print(f"Upstream data as of: {asof.date()}")
    rows = read_csv(args.csv, stats, limit=args.limit)
    print(f"Parsed {stats.parsed:,} of {stats.read:,} row(s).")

    if args.dry_run:
        print("\n--dry-run: nothing written.")
        print_summary(stats)
        return 0

    if args.backfill_venues:
        print("\nBackfilling venues only...")
        backfill_venues(rows, stats)
        print_summary(stats)
        return 0

    if args.backfill_authors:
        print("\nBackfilling authorship only...")
        backfill_authors(rows, stats)
        print_summary(stats)
        return 0

    print("\nWriting to MySQL...")
    ingest(rows, stats, asof)
    print_summary(stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
