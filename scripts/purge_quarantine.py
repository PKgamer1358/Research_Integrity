"""Delete anything left in the upload quarantine (docs/12 §4 step 9).

THE BACKSTOP, NOT THE MECHANISM. Uploads are deleted in a `finally` block the
moment extraction finishes — DECISIONS.md A3 targets under 60 seconds and
calls that "the largest single risk reduction available to us". This script
exists for what that cannot cover: a process killed mid-request, a disk error
on unlink, a crash between write and extract. In each case a manuscript stays
on disk, and the retention promise quietly becomes indefinite storage of
someone else's unpublished work.

docs/03 §3 puts this on a daily schedule, and UPLOAD_RETENTION_HOURS (24 by
default) is the deadline DECISIONS.md A11b sets.

Usage:
    python scripts/purge_quarantine.py
    python scripts/purge_quarantine.py --dry-run
    python scripts/purge_quarantine.py --max-age-hours 1
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.config import load_config  # noqa: E402
from app.security.uploads import ALLOWED_EXTENSIONS  # noqa: E402


def purge(directory: Path, *, max_age_hours: int, dry_run: bool) -> int:
    if not directory.exists():
        print(f"{directory} does not exist — nothing to purge.")
        return 0

    cutoff = time.time() - (max_age_hours * 3600)
    deleted = kept = failed = 0
    total_bytes = 0

    for path in sorted(directory.iterdir()):
        if not path.is_file():
            # Directories are not created here, so one appearing means
            # something unexpected wrote to this path. Reported rather than
            # recursed into.
            print(f"  SKIP (not a file) {path.name}")
            continue

        try:
            stat = path.stat()
        except OSError as exc:
            print(f"  FAILED to stat {path.name}: {exc}")
            failed += 1
            continue

        age_hours = (time.time() - stat.st_mtime) / 3600

        if stat.st_mtime > cutoff:
            # A recent file is very likely an upload being processed right
            # now. Deleting it underneath a live request would turn a
            # successful check into a confusing failure.
            kept += 1
            print(f"  keep  ({age_hours:5.1f}h) {path.name}")
            continue

        if path.suffix.lower() not in ALLOWED_EXTENSIONS:
            # Still deleted — anything in this directory is an upload by
            # definition, and an unexpected extension is more reason to
            # remove it, not less. Flagged because it should not happen.
            print(f"  UNEXPECTED EXTENSION, deleting anyway: {path.name}")

        if dry_run:
            print(f"  would delete ({age_hours:5.1f}h) {path.name}")
            deleted += 1
            total_bytes += stat.st_size
            continue

        try:
            path.unlink()
            deleted += 1
            total_bytes += stat.st_size
            # The NAME is logged, never the contents, and the name is a
            # generated UUID — the user's filename never reached the
            # filesystem (docs/12 §4), so there is nothing identifying here.
            print(f"  deleted ({age_hours:5.1f}h) {path.name}")
        except OSError as exc:
            print(f"  FAILED to delete {path.name}: {exc}")
            failed += 1

    print()
    print("=" * 58)
    print(f"  Deleted            {deleted:>8,}  ({total_bytes / 1048576:.2f} MB)")
    print(f"  Kept (too recent)  {kept:>8,}")
    print(f"  Failed             {failed:>8,}")
    if dry_run:
        print("  --dry-run: nothing was removed.")
    print("=" * 58)

    if failed:
        # A non-zero exit so a scheduler notices. A file that cannot be
        # deleted is the exact condition this script exists to catch, and
        # failing silently would hide it.
        return 1
    return 0


def main() -> int:
    config = load_config()
    parser = argparse.ArgumentParser(
        description="Delete expired uploads from the quarantine directory")
    parser.add_argument("--dir", default=config.upload_quarantine_dir,
                        help="quarantine directory "
                             f"(default: {config.upload_quarantine_dir})")
    parser.add_argument("--max-age-hours", type=int,
                        default=config.upload_retention_hours,
                        help="delete files older than this "
                             f"(default: {config.upload_retention_hours})")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be deleted, remove nothing")
    args = parser.parse_args()

    directory = Path(args.dir)
    print(f"Purging {directory.resolve() if directory.exists() else directory}")
    print(f"Retention: {args.max_age_hours} hours")
    print()
    return purge(directory, max_age_hours=args.max_age_hours,
                 dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
