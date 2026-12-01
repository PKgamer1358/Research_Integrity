"""Build a demo integrity report from REAL corpus data.

Every verdict card on the report page needs real data behind it, so this picks
actual papers out of the 72,399 ingested Retraction Watch notices rather than
inventing rows:

    RETRACTED       papers whose latest notice is a Retraction
    CONCERN         papers under an Expression of concern
    CONCERN         a REINSTATED paper — the docs/06 §2 contradiction case
    VENUE_FLAG      a clean paper whose venue we mark NOT_LISTED
    CHAIN_RISK      a clean paper given a citation edge to a retracted one
    CLEAN           confidently matched, nothing found
    NOT_APPLICABLE  a book-type reference
    UNVERIFIABLE    references with no resolvable paper

It then runs the real retraction waterfall for each matched reference and stores
the per-source answers in details_json, so the per-source row on each card shows
what three independent sources actually said — including where they disagree.

Costs roughly one OpenAlex credit per reference (about 15 of 100,000/day).
Pass --local to skip the upstream calls entirely and run on the mirror alone;
the cards then honestly report the other two sources as not consulted.

Usage:
    python scripts/seed_demo_report.py
    python scripts/seed_demo_report.py --local
    python scripts/seed_demo_report.py --remove
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.integrity import waterfall as wf  # noqa: E402
from app.integrity.scoring import (  # noqa: E402
    SEVERITY_ORDER,
    gate_verdict_on_match,
)
from app.repositories import db, report_repo, retraction_repo  # noqa: E402

DEMO_EMAIL = "demo@ric.invalid"
DEMO_VENUE = "RIC Demo Unlisted Journal"


def _ulid_like(prefix: str) -> str:
    """A 26-char stand-in for a ULID. Real ULIDs come from Python in the app."""
    return (prefix + uuid.uuid4().hex.upper()).ljust(26, "0")[:26]


# ---------------------------------------------------------------------------
# Picking real papers
# ---------------------------------------------------------------------------

def pick_papers(conn) -> dict[str, list[dict]]:
    """Select real papers from the corpus for each verdict path."""
    picks: dict[str, list[dict]] = {}

    with conn.cursor() as cur:
        # Latest notice is a full Retraction, and the paper has a DOI so the
        # waterfall has something to query upstream with.
        cur.execute(
            """
            SELECT p.paper_id, p.doi, p.title, p.pub_year
              FROM paper p
              JOIN retraction r ON r.paper_id = p.paper_id
             WHERE p.doi IS NOT NULL
               AND p.is_retracted = TRUE
               AND r.nature = 'Retraction'
               AND CHAR_LENGTH(p.title) BETWEEN 30 AND 160
             GROUP BY p.paper_id
             ORDER BY p.paper_id
             LIMIT 3
            """
        )
        picks["retracted"] = _dicts(cur)

        cur.execute(
            """
            SELECT p.paper_id, p.doi, p.title, p.pub_year
              FROM paper p
              JOIN retraction r ON r.paper_id = p.paper_id
             WHERE p.doi IS NOT NULL
               AND r.nature = 'Expression of concern'
               AND CHAR_LENGTH(p.title) BETWEEN 30 AND 160
             GROUP BY p.paper_id
             ORDER BY p.paper_id
             LIMIT 2
            """
        )
        picks["concern"] = _dicts(cur)

        # The interesting one: a paper whose LATEST notice is a Reinstatement.
        # 157 of these exist in the corpus, and they are the case docs/06 §2
        # contradicts itself on.
        cur.execute(
            """
            SELECT p.paper_id, p.doi, p.title, p.pub_year
              FROM paper p
              JOIN (
                SELECT paper_id, nature,
                       ROW_NUMBER() OVER (PARTITION BY paper_id
                           ORDER BY retraction_date DESC, retraction_id DESC) rn
                  FROM retraction
              ) latest ON latest.paper_id = p.paper_id AND latest.rn = 1
             WHERE latest.nature = 'Reinstatement'
               AND p.doi IS NOT NULL
             ORDER BY p.paper_id
             LIMIT 1
            """
        )
        picks["reinstated"] = _dicts(cur)

        # Papers that are genuinely not retracted.
        #
        # TWO THINGS MADE THIS HARDER THAN IT LOOKS, both found by running it.
        #
        # 1. `is_retracted = FALSE` alone is NOT sufficient. A REINSTATED paper
        #    correctly carries is_retracted = FALSE — that is the whole point of
        #    handling reinstatement — so the reinstated paper was also picked as
        #    "clean", landed on three references at once, and its CONCERN verdict
        #    overrode the VENUE_FLAG condition attached to it. That is why
        #    VENUE_FLAG never appeared on the first seeded report.
        #
        # 2. Excluding every paper with ANY notice returns NOTHING, because every
        #    real paper in this table arrived via the Retraction Watch ingest.
        #    The corpus IS a retraction database; there are no untouched papers
        #    in it. (A future OpenAlex backfill would add them.)
        #
        # So the filter is: no RETRACTION and no EXPRESSION OF CONCERN among the
        # paper's notices. A Correction is explicitly fine — docs/06 treats it
        # as a normal part of the research process rather than an integrity
        # problem, which is also why trg_after_insert_retraction leaves
        # is_retracted alone for one.
        cur.execute(
            """
            SELECT p.paper_id, p.doi, p.title, p.pub_year
              FROM paper p
             WHERE p.doi IS NOT NULL
               AND p.is_retracted = FALSE
               AND p.doi NOT LIKE '10.8888/%%'
               AND p.doi NOT LIKE '10.9999/%%'
               AND CHAR_LENGTH(p.title) BETWEEN 30 AND 160
               AND NOT EXISTS (
                     SELECT 1 FROM retraction r
                      WHERE r.paper_id = p.paper_id
                        AND r.nature IN ('Retraction', 'Expression of concern',
                                         'Reinstatement')
                   )
             ORDER BY p.paper_id
             LIMIT 60
            """
        )
        # Over-fetched on purpose: filter_truly_clean validates each against all
        # three sources and most get rejected, because our mirror holding only a
        # Correction does not mean the upstreams agree.
        picks["clean"] = _dicts(cur)

    return picks


def _dicts(cur) -> list[dict]:
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def filter_truly_clean(conn, candidates: list[dict], want: int,
                       engine, mirror_age: int | None) -> list[dict]:
    """Keep only candidates that ALL THREE sources agree are not retracted.

    Needed because "clean according to our mirror" and "clean" are different
    claims, and the difference showed up the moment the seeder ran against live
    upstreams: papers whose only Retraction Watch notice is a Correction came
    back is_retracted=True from OpenAlex. The waterfall's fail-safe correctly
    resolved them to RETRACTED — which is the right behaviour and exactly the
    disagreement three sources exist to catch, but it meant the demo report lost
    its CLEAN and VENUE_FLAG cards.

    So candidates are validated here, at seed time, rather than assumed. The
    seeding run needs network; viewing the resulting report does not.
    """
    kept: list[dict] = []
    rejected = 0

    for paper in candidates:
        if len(kept) >= want:
            break
        doi = paper.get("doi")
        if not doi:
            continue
        notices = retraction_repo.find_retractions_by_doi(conn, doi)
        result = engine.check(doi, mirror_notices=notices,
                              mirror_age_days=mirror_age)
        if result.verdict == "CLEAN":
            kept.append(paper)
        else:
            rejected += 1

    if rejected:
        print(f"  rejected {rejected} candidate(s): at least one source "
              "reported a notice our mirror did not")
    return kept


# ---------------------------------------------------------------------------
# Setting up the VENUE_FLAG and CHAIN_RISK conditions
# ---------------------------------------------------------------------------

def prepare_venue_flag(conn, paper: dict) -> None:
    """Attach the paper to a venue we record as NOT_LISTED.

    The UGC-CARE list itself is out of scope for v1 (PLAN.md §3), so the demo
    creates one explicit listing row rather than pretending to have the full
    list. The card's copy says "not listed in the external lists we check",
    which stays true.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT venue_id FROM venue WHERE name = %s", (DEMO_VENUE,))
        row = cur.fetchone()
        if row:
            venue_id = row[0]
        else:
            cur.execute("INSERT INTO venue (name, venue_kind) VALUES (%s, 'journal')",
                        (DEMO_VENUE,))
            venue_id = cur.lastrowid

        cur.execute(
            "INSERT INTO venue_listing (venue_id, list_name, status, checked_date) "
            "VALUES (%s, 'UGC_CARE', 'NOT_LISTED', CURDATE()) "
            "ON DUPLICATE KEY UPDATE status = VALUES(status)",
            (venue_id,),
        )
        cur.execute(
            "INSERT INTO venue_listing (venue_id, list_name, status, checked_date) "
            "VALUES (%s, 'DOAJ', 'NOT_LISTED', CURDATE()) "
            "ON DUPLICATE KEY UPDATE status = VALUES(status)",
            (venue_id,),
        )
        cur.execute("UPDATE paper SET venue_id = %s WHERE paper_id = %s",
                    (venue_id, paper["paper_id"]))


def prepare_chain_risk(conn, citing: dict, retracted: dict) -> None:
    """Give a clean paper a citation edge to a retracted one.

    Also sets refs_fetched_at, because a NULL there means "we never asked
    OpenAlex", which is a different claim from "it has no references" — the
    distinction the report surfaces per item.
    """
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
            "VALUES (%s, %s, 'openalex') "
            "ON DUPLICATE KEY UPDATE source = VALUES(source)",
            (citing["paper_id"], retracted["paper_id"]),
        )
        cur.execute(
            "UPDATE paper SET refs_fetched_at = NOW() WHERE paper_id = %s",
            (citing["paper_id"],),
        )


# ---------------------------------------------------------------------------
# Building the submission
# ---------------------------------------------------------------------------

def format_citation(paper: dict) -> str:
    """A plausible reference string, so the raw_reference column looks real."""
    bits = [paper.get("title") or "Untitled"]
    if paper.get("pub_year"):
        bits.append(str(paper["pub_year"]))
    if paper.get("doi"):
        bits.append(f"doi:{paper['doi']}")
    return ". ".join(bits) + "."


def build_submission(conn, picks: dict) -> tuple[int, int]:
    """Create the user, submission and submission_reference rows.

    Returns (submission_id, reference_count).
    """
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM app_user WHERE email = %s", (DEMO_EMAIL,))
        row = cur.fetchone()
        if row:
            user_id = row[0]
        else:
            cur.execute(
                "INSERT INTO app_user (public_id, email, password_hash, display_name) "
                "VALUES (%s, %s, %s, %s)",
                (_ulid_like("U"), DEMO_EMAIL, "!demo-account-no-login!", "Demo user"),
            )
            user_id = cur.lastrowid

        cur.execute(
            "INSERT INTO submission (public_id, user_id, source_kind, "
            "requested_depth, status) VALUES (%s, %s, 'paste_text', 2, 'SCORING')",
            (_ulid_like("S"), user_id),
        )
        submission_id = cur.lastrowid

    rows: list[tuple] = []
    seq = 0

    def add(paper: dict | None, *, confidence, method, ref_type="article",
            raw=None) -> None:
        nonlocal seq
        seq += 1
        rows.append((
            submission_id, seq,
            raw or (format_citation(paper) if paper else "unknown reference"),
            ref_type,
            paper["paper_id"] if paper else None,
            confidence, method,
        ))

    # RETRACTED — two of them, so the escalating bonus in A5c is exercised.
    for paper in picks["retracted"][:2]:
        add(paper, confidence=1.000, method="doi_exact")

    # CONCERN
    for paper in picks["concern"][:1]:
        add(paper, confidence=1.000, method="doi_exact")

    # CONCERN via reinstatement
    for paper in picks["reinstated"][:1]:
        add(paper, confidence=1.000, method="doi_exact")

    clean = picks["clean"]
    # VENUE_FLAG and CHAIN_RISK use clean papers with conditions attached.
    if len(clean) >= 2:
        add(clean[0], confidence=1.000, method="doi_exact")   # venue flag
        add(clean[1], confidence=0.940, method="crossref_biblio")  # chain risk
    # Plain CLEAN
    for paper in clean[2:5]:
        add(paper, confidence=0.970, method="doi_exact")

    # NOT_APPLICABLE — identified, but not the kind of work a retraction
    # notice applies to.
    if len(clean) >= 6:
        add(clean[5], confidence=0.960, method="doi_exact", ref_type="book")

    # UNVERIFIABLE — one with no match at all, one matched too weakly to assert
    # anything. Both must come back UNVERIFIABLE and never CLEAN.
    add(None, confidence=None, method="none",
        raw="Sharma P. Regional study of groundwater quality. "
            "Indian Journal of Environmental Studies, 2016.")
    add(None, confidence=None, method="none",
        raw="Ibid., pp. 44-51.")
    if clean:
        add(clean[0], confidence=0.610, method="fuzzy_title",
            raw="Kumar, R. An earlier conference version of a similar study. 2018.")

    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO submission_reference (submission_id, ref_seq, "
            "raw_reference, reference_type, paper_id, match_confidence, "
            "match_method, matched_at) VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())",
            rows,
        )
    return submission_id, len(rows)


# ---------------------------------------------------------------------------
# Waterfall detail
# ---------------------------------------------------------------------------

def build_engine(local_only: bool):
    """Construct the waterfall with real clients when available."""
    openalex = crossref = None
    if not local_only:
        try:
            from app.clients.crossref import CrossrefClient
            from app.clients.openalex import OpenAlexClient

            key = os.environ.get("OPENALEX_API_KEY", "")
            mailto = os.environ.get("CROSSREF_MAILTO") or None
            # Shared Redis so this script's credit spend lands in the same
            # counter the application reads, rather than in a private one.
            shared = db.redis_client()
            if key:
                openalex = OpenAlexClient(key, mailto=mailto,
                                          redis_client=shared)
            crossref = CrossrefClient(mailto=mailto, redis_client=shared)
        except Exception as exc:
            print(f"  upstream clients unavailable ({exc}); using the mirror only")
    return wf.RetractionWaterfall(openalex_client=openalex,
                                  crossref_client=crossref)


def mirror_age(conn) -> int | None:
    last_run = retraction_repo.latest_successful_run(
        conn, "retraction_watch_ingest"
    )
    asof = (last_run[3] or last_run[2]) if last_run else None
    return wf.mirror_age_days(asof)


def attach_waterfall_detail(conn, report_id: int, *, local_only: bool) -> int:
    """Run the real waterfall per reference and store the per-source answers.

    The procedure assigns verdicts from database state; the waterfall supplies
    the per-source evidence the card displays. Where the waterfall finds a MORE
    severe answer than the procedure did, the item's verdict is raised — never
    lowered, because a source reporting a retraction we had not recorded is new
    information, while a source being quiet is not.
    """
    engine = build_engine(local_only)
    age = mirror_age(conn)
    items = report_repo.report_items(conn, report_id)
    severity = {v: i for i, v in enumerate(SEVERITY_ORDER)}
    updated = 0

    for item in items:
        doi = item.get("doi")
        if not doi:
            continue

        notices = retraction_repo.find_retractions_by_doi(conn, doi)
        result = engine.check(
            doi,
            mirror_notices=notices,
            mirror_age_days=age,
            skip_upstreams=local_only,
        )

        import json

        with conn.cursor() as cur:
            cur.execute(
                "UPDATE report_item SET details_json = %s "
                "WHERE report_id = %s AND item_seq = %s",
                (json.dumps(result.to_details_json(), default=str),
                 report_id, item["item_seq"]),
            )

            # Raise the verdict only if the waterfall is strictly more severe —
            # AND only after the match gate. Without the gate this promoted a
            # 0.610-confidence reference from UNVERIFIABLE to CONCERN, which is
            # a finding about a paper we had not identified.
            current = item["verdict"]
            proposed = gate_verdict_on_match(
                result.verdict, item.get("match_confidence")
            )
            if severity.get(proposed, 99) < severity.get(current, 99):
                cur.execute(
                    "UPDATE report_item SET verdict = %s "
                    "WHERE report_id = %s AND item_seq = %s",
                    (proposed, report_id, item["item_seq"]),
                )
        updated += 1

    return updated


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def seed(local_only: bool) -> int:
    with db.transaction() as conn:
        picks = pick_papers(conn)

        missing = [k for k in ("retracted", "clean") if not picks.get(k)]
        if missing:
            print(f"ERROR: corpus has no candidates for {missing}. "
                  "Run scripts/ingest_retraction_watch.py first.",
                  file=sys.stderr)
            return 1

        print(f"Candidates: {len(picks['retracted'])} retracted, "
              f"{len(picks['concern'])} under concern, "
              f"{len(picks['reinstated'])} reinstated, "
              f"{len(picks['clean'])} possibly-clean")

        print("Validating clean candidates against all sources...")
        picks["clean"] = filter_truly_clean(
            conn, picks["clean"], want=6,
            engine=build_engine(local_only), mirror_age=mirror_age(conn),
        )
        print(f"  {len(picks['clean'])} confirmed clean by every source")

        clean = picks["clean"]
        if len(clean) >= 2 and picks["retracted"]:
            prepare_venue_flag(conn, clean[0])
            prepare_chain_risk(conn, clean[1], picks["retracted"][0])
            print("Prepared the venue-flag and chain-risk conditions")

        submission_id, count = build_submission(conn, picks)
        print(f"Created submission {submission_id} with {count} references")

        with conn.cursor() as cur:
            cur.execute("UPDATE submission SET reference_count = %s "
                        "WHERE submission_id = %s", (count, submission_id))
            cur.execute("CALL sp_generate_report(%s, 2)", (submission_id,))
        print("sp_generate_report completed")

        with conn.cursor() as cur:
            cur.execute("SELECT report_id FROM integrity_report "
                        "WHERE submission_id = %s", (submission_id,))
            report_id = cur.fetchone()[0]

            # sp_generate_report mints a LEFT-padded placeholder id
            # (`LPAD(CONCAT('R', id), 26, '0')`), which renders as a wall of
            # zeros: "000000000000000000000R1280". In production Python supplies
            # a real ULID and the procedure's value is never used, so rather
            # than migrate a graded procedure for a cosmetic default, the seed
            # replaces it with something readable.
            public_id = _ulid_like("R")
            cur.execute(
                "UPDATE integrity_report SET public_id = %s WHERE report_id = %s",
                (public_id, report_id),
            )

        mode = "mirror only" if local_only else "all three sources"
        print(f"Running the waterfall ({mode})...")
        updated = attach_waterfall_detail(conn, report_id,
                                          local_only=local_only)
        print(f"  attached source evidence to {updated} reference(s)")

        with conn.cursor() as cur:
            cur.execute("CALL sp_recompute_report_risk(%s)", (report_id,))
            cur.execute(
                "SELECT summary_risk_score, risk_band FROM integrity_report "
                "WHERE report_id = %s", (report_id,)
            )
            score, band = cur.fetchone()

        with conn.cursor() as cur:
            cur.execute(
                "SELECT verdict, COUNT(*) FROM report_item "
                "WHERE report_id = %s GROUP BY verdict", (report_id,)
            )
            breakdown = dict(cur.fetchall())

    print()
    print("=" * 64)
    print(f"  Score {score}/100 — {band}")
    for verdict, n in sorted(breakdown.items()):
        print(f"    {verdict:<16} {n}")
    print("=" * 64)
    print()
    print(f"  http://127.0.0.1:5057/report/{public_id}")
    print("  (or just /report for the most recent)")
    return 0


def remove() -> int:
    """Delete demo submissions. Needs admin rights: ric_app has DELETE on
    submission but not on venue, and migration 004 means that on purpose."""
    conn = db.connect_admin(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE s FROM submission s JOIN app_user u "
                "ON u.user_id = s.user_id WHERE u.email = %s", (DEMO_EMAIL,)
            )
            removed = cur.rowcount
            cur.execute("DELETE FROM app_user WHERE email = %s", (DEMO_EMAIL,))
            cur.execute("DELETE FROM venue WHERE name = %s", (DEMO_VENUE,))
        print(f"Removed {removed} demo submission(s) and the demo user.")
        return 0
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed a demo integrity report")
    parser.add_argument("--local", action="store_true",
                        help="mirror only; no upstream API calls")
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()

    if args.remove:
        return remove()
    return seed(local_only=args.local)


if __name__ == "__main__":
    sys.exit(main())
