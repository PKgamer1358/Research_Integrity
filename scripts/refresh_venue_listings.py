"""Refresh venue_listing from DOAJ (docs/03 §1.4, §3).

docs/03 §3 puts the DOAJ mirror on a MONTHLY refresh, and that is the right
cadence for two reasons: DOAJ delists journals, so a LISTED status is a fact
with a shelf life rather than a permanent property; and there are 8,110
journals to ask about, which at a deliberately polite 2 requests a second is
about seventy minutes. This is not something to run inside a web request —
see the note on the admin ingest page.

Only JOURNALS are asked about. DOAJ does not index conference proceedings or
preprint servers, and 7.2% of the venues here are conferences; recording
"absent from DOAJ" for one would manufacture a flag that says nothing about
its legitimacy. Those venues get status UNKNOWN written once, without a
request, so the decision not to ask is recorded as explicitly as an answer.

Usage:
    python scripts/refresh_venue_listings.py --limit 50     # a sample
    python scripts/refresh_venue_listings.py                # everything stale
    python scripts/refresh_venue_listings.py --dry-run
    python scripts/refresh_venue_listings.py --stale-days 30
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.clients.doaj import (  # noqa: E402
    ANSWERABLE_KINDS,
    LIST_NAME,
    STATUS_UNKNOWN,
    DoajClient,
)
from app.repositories import db, retraction_repo as repo  # noqa: E402

JOB_NAME = "doaj_venue_refresh"

# Kinds DOAJ cannot answer about. Written as UNKNOWN once so they stop
# appearing in the stale queue on every run.
UNANSWERABLE_KINDS = ("conference", "book", "repository")


def refresh(*, limit: int, stale_days: int, dry_run: bool,
            include_unanswerable: bool) -> int:
    client = DoajClient(redis_client=db.redis_client())

    with db.transaction() as conn:
        run_id = repo.start_ingest_run(conn, JOB_NAME, None)

    counts = {"LISTED": 0, "NOT_LISTED": 0, "UNKNOWN": 0, "skipped": 0}
    asked = 0

    try:
        # -- The venues DOAJ can speak to -------------------------------
        with db.connect(autocommit=True) as conn:
            pending = repo.venues_needing_listing(
                conn, LIST_NAME, kinds=sorted(ANSWERABLE_KINDS),
                stale_days=stale_days, limit=limit,
            )

        print(f"{len(pending):,} journal(s) to check "
              f"(stale after {stale_days} days).")

        for index, venue in enumerate(pending, start=1):
            answer = client.lookup_journal(venue["name"],
                                            venue_kind=venue["venue_kind"])
            counts[answer.status] = counts.get(answer.status, 0) + 1
            asked += 1

            marker = {"LISTED": "+", "NOT_LISTED": "-", "UNKNOWN": "?"}[
                answer.status]
            print(f"  [{index:>5}/{len(pending)}] {marker} "
                  f"{answer.status:<11} {venue['name'][:58]}")

            if not dry_run:
                with db.connect(autocommit=True) as conn:
                    repo.set_venue_listing(
                        conn, venue_id=venue["venue_id"], list_name=LIST_NAME,
                        status=answer.status, source_url=answer.source_url,
                    )

            # Courtesy pause on top of the client's own limiter. DOAJ is a
            # small charity-funded service; there is nothing to gain by
            # going faster.
            time.sleep(0.1)

        # -- The venues it cannot ---------------------------------------
        if include_unanswerable:
            with db.connect(autocommit=True) as conn:
                skip = repo.venues_needing_listing(
                    conn, LIST_NAME, kinds=UNANSWERABLE_KINDS,
                    stale_days=stale_days, limit=100_000,
                )
            print(f"\n{len(skip):,} non-journal venue(s) recorded as UNKNOWN "
                  "without being asked.")
            if not dry_run:
                with db.connect(autocommit=True) as conn:
                    for venue in skip:
                        repo.set_venue_listing(
                            conn, venue_id=venue["venue_id"],
                            list_name=LIST_NAME, status=STATUS_UNKNOWN,
                            source_url=None,
                        )
            counts["skipped"] = len(skip)

        detail = (f"{counts['LISTED']} listed, {counts['NOT_LISTED']} not "
                  f"listed, {counts['UNKNOWN']} unknown, "
                  f"{counts['skipped']} not indexed")
        if not dry_run:
            with db.transaction() as conn:
                repo.finish_ingest_run(
                    conn, run_id, "SUCCESS",
                    rows_read=asked, rows_updated=asked + counts["skipped"],
                    detail=detail,
                )
    except Exception as exc:
        # On its own connection, so the record survives whatever rolled back.
        with db.transaction() as conn:
            repo.finish_ingest_run(
                conn, run_id, "FAILED", rows_read=asked,
                detail=f"{type(exc).__name__}: {exc}"[:1000],
            )
        raise

    print()
    print("=" * 62)
    print("DOAJ REFRESH SUMMARY")
    print("=" * 62)
    print(f"  Journals asked            {asked:>10,}")
    print(f"  Listed in DOAJ            {counts['LISTED']:>10,}")
    print(f"  Not listed                {counts['NOT_LISTED']:>10,}")
    print(f"  Unknown (lookup failed)   {counts['UNKNOWN']:>10,}")
    print(f"  Not indexed by DOAJ       {counts['skipped']:>10,}")
    print(f"  HTTP requests made        {client.request_count:>10,}")
    if dry_run:
        print("  --dry-run: nothing written.")
    print("=" * 62)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Refresh venue_listing from DOAJ")
    parser.add_argument("--limit", type=int, default=100,
                        help="maximum journals to check (default 100; the "
                             "full set is ~8,100 and takes about 70 minutes)")
    parser.add_argument("--stale-days", type=int, default=90,
                        help="re-check a venue older than this (default 90)")
    parser.add_argument("--dry-run", action="store_true",
                        help="query DOAJ and report, write nothing")
    parser.add_argument("--skip-unanswerable", action="store_true",
                        help="do not record UNKNOWN for conferences, books "
                             "and repositories")
    args = parser.parse_args()

    try:
        return refresh(limit=args.limit, stale_days=args.stale_days,
                       dry_run=args.dry_run,
                       include_unanswerable=not args.skip_unanswerable)
    except KeyboardInterrupt:
        # Interrupting is safe and expected on a seventy-minute job: each
        # venue is committed as it is answered, so a re-run picks up where
        # this one stopped rather than starting again.
        print("\nInterrupted. Progress is saved; re-run to continue.",
              file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
