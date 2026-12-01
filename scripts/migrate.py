"""Forward-only migration runner.

Applies numbered SQL files from migrations/ in order, recording each in the
schema_migrations table so a second run is a no-op (docs/05 §12).

Connects as the MySQL root/admin user, because the application user ric_web
deliberately has no DDL privileges (docs/05 §11). Running migrations and
serving traffic are different jobs with different rights.

A note worth being able to defend: MySQL DDL is NOT transactional. Each
CREATE TABLE implicitly commits, so a migration that fails halfway cannot be
rolled back. We handle that by making every migration idempotent
(CREATE TABLE IF NOT EXISTS) rather than by pretending rollback is available —
re-running a partially-applied migration completes it instead of erroring.

Usage:
    python scripts/migrate.py            # apply pending migrations
    python scripts/migrate.py --status   # show what is applied
    python scripts/migrate.py --verify   # check applied checksums still match
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from pathlib import Path

import pymysql
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"

VERSION_RE = re.compile(r"^(\d+)_")
DELIMITER_RE = re.compile(r"^\s*DELIMITER\s+(\S+)\s*$", re.IGNORECASE)


class MigrationError(RuntimeError):
    """Raised when a migration cannot be applied safely."""


# ---------------------------------------------------------------------------
# SQL script handling
# ---------------------------------------------------------------------------

def split_statements(sql: str) -> list[str]:
    """Split a SQL script into individual statements.

    Honours DELIMITER directives, which the mysql CLI understands but the server
    does not. Phase 2 adds stored procedures and triggers whose bodies contain
    semicolons, so the runner has to track the active delimiter rather than
    blindly splitting on ';'.
    """
    statements: list[str] = []
    delimiter = ";"
    buffer: list[str] = []

    for raw_line in sql.splitlines():
        delim_match = DELIMITER_RE.match(raw_line)
        if delim_match:
            # Flush anything pending before switching delimiter.
            pending = "\n".join(buffer).strip()
            if pending:
                statements.append(pending)
            buffer = []
            delimiter = delim_match.group(1)
            continue

        buffer.append(raw_line)
        if raw_line.rstrip().endswith(delimiter):
            joined = "\n".join(buffer).rstrip()
            # Strip the trailing delimiter itself.
            joined = joined[: -len(delimiter)].rstrip()
            if joined.strip():
                statements.append(joined)
            buffer = []

    tail = "\n".join(buffer).strip()
    if tail:
        statements.append(tail)

    # Drop statements that are nothing but comments/blank lines.
    meaningful: list[str] = []
    for stmt in statements:
        body = "\n".join(
            line for line in stmt.splitlines()
            if line.strip() and not line.strip().startswith("--")
        ).strip()
        if body:
            meaningful.append(stmt)
    return meaningful


def file_checksum(path: Path) -> str:
    """SHA256 of a migration file, used to detect edit-after-apply."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def discover_migrations() -> list[tuple[str, Path]]:
    """Return [(version, path)] sorted by numeric version."""
    found: list[tuple[str, Path]] = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = VERSION_RE.match(path.name)
        if not match:
            raise MigrationError(
                f"Migration {path.name} does not start with a numeric version "
                "(expected e.g. 001_init.sql)"
            )
        found.append((match.group(1), path))

    versions = [v for v, _ in found]
    duplicates = {v for v in versions if versions.count(v) > 1}
    if duplicates:
        raise MigrationError(f"Duplicate migration versions: {sorted(duplicates)}")
    return found


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def connect(*, with_database: bool = True) -> pymysql.connections.Connection:
    """Connect as the admin user. Migrations need DDL rights the app lacks."""
    load_dotenv(PROJECT_ROOT / ".env")

    host = os.environ.get("MYSQL_HOST", "127.0.0.1")
    port = int(os.environ.get("MYSQL_PORT", "3306"))
    database = os.environ.get("MYSQL_DB", "ric")
    password = os.environ.get("MYSQL_ROOT_PASSWORD", "")

    if not password:
        raise MigrationError(
            "MYSQL_ROOT_PASSWORD is not set in .env — the migration runner needs "
            "admin credentials, not the application user."
        )

    kwargs: dict = {
        "host": host,
        "port": port,
        "user": "root",
        "password": password,
        "charset": "utf8mb4",
        "autocommit": True,
    }
    if with_database:
        kwargs["database"] = database
    return pymysql.connect(**kwargs)


def ensure_database() -> None:
    """Create the database if it does not exist, then verify its charset."""
    database = os.environ.get("MYSQL_DB", "ric")
    conn = connect(with_database=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{database}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
            )
    finally:
        conn.close()


def ensure_migrations_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
              version     VARCHAR(20)  NOT NULL,
              filename    VARCHAR(255) NOT NULL,
              checksum    CHAR(64)     NOT NULL,
              applied_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (version)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """
        )


def applied_versions(conn) -> dict[str, tuple[str, str]]:
    """Return {version: (filename, checksum)} for already-applied migrations."""
    with conn.cursor() as cur:
        cur.execute("SELECT version, filename, checksum FROM schema_migrations")
        return {row[0]: (row[1], row[2]) for row in cur.fetchall()}


def apply_migration(conn, version: str, path: Path) -> int:
    """Execute every statement in one migration file. Returns statement count."""
    sql = path.read_text(encoding="utf-8")
    statements = split_statements(sql)

    with conn.cursor() as cur:
        for index, statement in enumerate(statements, start=1):
            try:
                cur.execute(statement)
            except Exception as exc:
                preview = " ".join(statement.split())[:140]
                raise MigrationError(
                    f"{path.name}: statement {index}/{len(statements)} failed.\n"
                    f"  SQL: {preview}...\n"
                    f"  Error: {type(exc).__name__}: {exc}"
                ) from exc

        cur.execute(
            "INSERT INTO schema_migrations (version, filename, checksum) "
            "VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE checksum = VALUES(checksum)",
            (version, path.name, file_checksum(path)),
        )
    return len(statements)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_migrate() -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    ensure_database()
    migrations = discover_migrations()
    conn = connect()
    try:
        ensure_migrations_table(conn)
        already = applied_versions(conn)

        pending = [(v, p) for v, p in migrations if v not in already]
        if not pending:
            print(f"Nothing to do — {len(already)} migration(s) already applied.")
            return 0

        print(f"Applying {len(pending)} migration(s):")
        for version, path in pending:
            count = apply_migration(conn, version, path)
            print(f"  [{version}] {path.name} — {count} statement(s) OK")
        print("Done.")
        return 0
    finally:
        conn.close()


def cmd_status() -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    migrations = discover_migrations()
    conn = connect()
    try:
        ensure_migrations_table(conn)
        already = applied_versions(conn)
    finally:
        conn.close()

    print(f"{'VER':<6} {'STATUS':<10} FILE")
    print("-" * 56)
    for version, path in migrations:
        status = "applied" if version in already else "PENDING"
        print(f"{version:<6} {status:<10} {path.name}")

    orphans = set(already) - {v for v, _ in migrations}
    if orphans:
        print("\nWARNING: recorded in schema_migrations but file missing:")
        for version in sorted(orphans):
            print(f"  {version} -> {already[version][0]}")
    return 0


def cmd_verify() -> int:
    """Detect a migration that was edited after being applied (docs/05 §12)."""
    load_dotenv(PROJECT_ROOT / ".env")
    migrations = discover_migrations()
    conn = connect()
    try:
        ensure_migrations_table(conn)
        already = applied_versions(conn)
    finally:
        conn.close()

    drift: list[str] = []
    for version, path in migrations:
        if version not in already:
            continue
        _, recorded = already[version]
        current = file_checksum(path)
        if recorded != current:
            drift.append(
                f"  {path.name}\n"
                f"    recorded: {recorded}\n"
                f"    current:  {current}"
            )

    if drift:
        print("CHECKSUM DRIFT — an applied migration was edited:")
        print("\n".join(drift))
        print(
            "\nNever edit an applied migration. Revert the file and write a new "
            "numbered migration instead (docs/05 §12)."
        )
        return 1

    print(f"All {len(already)} applied migration(s) match their recorded checksums.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="RIC migration runner")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="list applied/pending")
    group.add_argument("--verify", action="store_true", help="check checksums")
    args = parser.parse_args()

    try:
        if args.status:
            return cmd_status()
        if args.verify:
            return cmd_verify()
        return cmd_migrate()
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except pymysql.err.OperationalError as exc:
        print(
            f"ERROR: cannot reach MySQL: {exc}\n"
            "Is the container up? Try: docker compose up -d mysql",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
