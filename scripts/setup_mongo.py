"""Create the MongoDB indexes and report archive status.

MongoDB has no migration concept equivalent to the numbered SQL files in
migrations/, because there is no schema to version — that is the whole reason the
raw payloads live here rather than in MySQL (docs/04 §6). What it does need is
its indexes created, which is idempotent and therefore safe to re-run.

Usage:
    python scripts/setup_mongo.py            # create indexes, then report
    python scripts/setup_mongo.py --stats    # report only
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.repositories import mongo  # noqa: E402


def report(db) -> None:
    stats = mongo.collection_stats(db)
    print()
    print("=" * 62)
    print(f"MongoDB — {mongo.RAW_RESPONSES}")
    print("=" * 62)
    print(f"  Documents            {stats['total']:>12,}")
    if stats["by_source"]:
        for source, count in sorted(stats["by_source"].items()):
            print(f"    {source:<18} {count:>12,}")
    print(f"  Oldest fetched_at    {stats['oldest_fetched_at'] or '-'}")
    print(f"  Newest fetched_at    {stats['newest_fetched_at'] or '-'}")
    print(f"  Indexes              {', '.join(stats['indexes'])}")
    print(f"  TTL retention        {mongo.DEFAULT_RETENTION_DAYS} days")
    print("=" * 62)
    print()
    print("  The SQL/NoSQL split rule (docs/04 §6):")
    print("    If the user-facing report depends on it  -> MySQL")
    print("    If it exists to reprocess or audit later -> MongoDB")
    print()


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up MongoDB for RIC")
    parser.add_argument("--stats", action="store_true",
                        help="report status without creating indexes")
    args = parser.parse_args()

    try:
        db = mongo.connect()
    except mongo.MongoUnavailable as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if not args.stats:
        created = mongo.ensure_indexes(db)
        print(f"Ensured {len(created)} index(es): {', '.join(created)}")

    report(db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
