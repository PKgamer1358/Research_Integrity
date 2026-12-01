"""Shared pytest fixtures."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent


VALID_ENV: dict[str, str] = {
    "SECRET_KEY": "test-secret-key-not-for-prod",
    "FLASK_ENV": "testing",
    "MYSQL_HOST": "localhost",
    "MYSQL_PORT": "3306",
    "MYSQL_DB": "ric_test",
    "MYSQL_USER": "ric_test",
    "MYSQL_PASSWORD": "test-pw",
    "MONGO_URI": "mongodb://localhost:27017",
    "MONGO_DB": "ric_test",
    "REDIS_URL": "redis://localhost:6379/1",
    "OPENALEX_API_KEY": "test-openalex-key",
    "CROSSREF_MAILTO": "test@example.com",
}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Seed a full valid RIC environment. Return monkeypatch so tests can tweak further."""
    for key, value in VALID_ENV.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


# ---------------------------------------------------------------------------
# Integration-test support: a live MySQL connection
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def mysql_dsn() -> dict:
    """Connection parameters for the Dockerised MySQL, read from the real .env.

    Skips the whole integration suite when MySQL is unreachable, so the unit
    tests still run on a machine with no Docker.
    """
    pymysql = pytest.importorskip("pymysql")
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    password = os.environ.get("MYSQL_ROOT_PASSWORD", "")
    if not password:
        pytest.skip("MYSQL_ROOT_PASSWORD not set — skipping DB integration tests")

    dsn = {
        "host": os.environ.get("MYSQL_HOST", "127.0.0.1"),
        "port": int(os.environ.get("MYSQL_PORT", "3306")),
        "user": "root",
        "password": password,
        "database": os.environ.get("MYSQL_DB", "ric"),
        "charset": "utf8mb4",
    }

    try:
        probe = pymysql.connect(connect_timeout=5, **dsn)
        probe.close()
    except Exception as exc:
        pytest.skip(f"MySQL unreachable ({type(exc).__name__}) — is `docker compose up -d` running?")

    return dsn


@pytest.fixture
def db(mysql_dsn: dict):
    """A MySQL connection that rolls back everything the test did.

    DML only. DDL implicitly commits in MySQL and would survive the rollback, so
    tests must not create or alter tables.
    """
    import pymysql

    conn = pymysql.connect(autocommit=False, **mysql_dsn)
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


# ---------------------------------------------------------------------------
# Committed connection, for testing procedures that COMMIT internally
# ---------------------------------------------------------------------------

@pytest.fixture
def committed_db(mysql_dsn: dict):
    """Autocommit connection plus a cleanup registry.

    The `db` fixture isolates tests by rolling back. That does not work for
    sp_generate_report, which issues its own START TRANSACTION / COMMIT: in MySQL,
    START TRANSACTION inside an open transaction implicitly commits it, so the
    test's own setup would be committed too and the rollback would protect
    nothing.

    Tests using this fixture register what they create and teardown deletes it in
    FK-safe order. Yields (connection, registry).
    """
    import pymysql

    conn = pymysql.connect(autocommit=True, **mysql_dsn)
    registry: dict[str, list[int]] = {
        "submission": [], "paper": [], "app_user": [], "venue": [],
    }
    try:
        yield conn, registry
    finally:
        with conn.cursor() as cur:
            # submission cascades to integrity_report -> report_item and
            # submission_reference; paper cascades to citation and retraction.
            for table, key in (
                ("submission", "submission_id"),
                ("paper", "paper_id"),
                ("app_user", "user_id"),
                ("venue", "venue_id"),
            ):
                for row_id in registry[table]:
                    try:
                        cur.execute(
                            f"DELETE FROM `{table}` WHERE `{key}` = %s", (row_id,)
                        )
                    except Exception:
                        pass  # best-effort teardown; a later test will still pass
        conn.close()


def make_user(conn, registry, *, email: str | None = None) -> int:
    """Create an app_user and register it for cleanup."""
    import uuid

    token = uuid.uuid4().hex[:20].upper()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO app_user (public_id, email, password_hash) VALUES (%s, %s, %s)",
            (token.ljust(26, "0")[:26], email or f"t-{token[:8]}@example.test", "x"),
        )
        user_id = cur.lastrowid
    registry["app_user"].append(user_id)
    return user_id


def make_submission(conn, registry, user_id: int | None = None, *,
                    depth: int = 2) -> int:
    """Create a submission and register it for cleanup."""
    import uuid

    token = uuid.uuid4().hex[:20].upper()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO submission (public_id, user_id, source_kind, requested_depth) "
            "VALUES (%s, %s, 'paste_text', %s)",
            (token.ljust(26, "0")[:26], user_id, depth),
        )
        submission_id = cur.lastrowid
    registry["submission"].append(submission_id)
    return submission_id


def make_paper(conn, registry, *, title: str = "Test paper",
               doi: str | None = None, is_retracted: bool = False,
               venue_id: int | None = None,
               refs_fetched: bool = False) -> int:
    """Create a paper and register it for cleanup."""
    import uuid

    if doi is None:
        doi = f"10.9999/t-{uuid.uuid4().hex[:16]}"
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO paper (doi, title, is_retracted, venue_id, refs_fetched_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            (doi, title, is_retracted, venue_id,
             "2026-10-01 00:00:00" if refs_fetched else None),
        )
        paper_id = cur.lastrowid
    registry["paper"].append(paper_id)
    return paper_id


def add_reference(conn, submission_id: int, ref_seq: int, *,
                  paper_id: int | None = None,
                  confidence: float | None = None,
                  method: str = "doi_exact",
                  reference_type: str = "article",
                  raw: str | None = None) -> None:
    """Add a submission_reference row — the matching stage's output."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO submission_reference "
            "(submission_id, ref_seq, raw_reference, reference_type, paper_id, "
            " match_confidence, match_method, matched_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())",
            (submission_id, ref_seq, raw or f"Reference {ref_seq}",
             reference_type, paper_id, confidence, method),
        )


# ---------------------------------------------------------------------------
# The hand-verified citation graph from docs/13 §3
# ---------------------------------------------------------------------------

# 8 nodes, 8 edges, 3 retracted, 1 deliberate cycle.
#
#            A                     <- the submitted reference (depth 0)
#          / | \
#         B  C  D                  depth 1   C is RETRACTED
#        /    \
#       E      F                   depth 2   F is RETRACTED
#      / \      \
#     G   H      B  <- cycle       depth 3   G is RETRACTED
#
# B is reachable at depth 1 AND at depth 3 (via A -> C -> F -> B). The MIN(depth)
# dedup must count it once, at depth 1 — which is why total_d3 is 2, not 3.
#
# The SQL equivalent of this fixture, for demoing in MySQL Workbench, lives at
# tests/fixtures/eight_node_graph.sql with the full derivation in its header.

GRAPH_NODES: dict[str, bool] = {
    # name: is_retracted
    "A": False,
    "B": False,
    "C": True,
    "D": False,
    "E": False,
    "F": True,
    "G": True,
    "H": False,
}

GRAPH_EDGES: list[tuple[str, str]] = [
    ("A", "B"),
    ("A", "C"),
    ("A", "D"),
    ("B", "E"),
    ("C", "F"),
    ("E", "G"),
    ("E", "H"),
    ("F", "B"),  # the cycle, back to a depth-1 node
]


@pytest.fixture
def eight_node_graph(db) -> dict[str, int]:
    """Insert the docs/13 §3 fixture graph. Returns {node_name: paper_id}.

    Uses a uuid-suffixed DOI per run so the fixture cannot collide with the real
    72,831-record corpus already loaded in the development database. Everything is
    rolled back by the `db` fixture when the test ends.
    """
    import uuid

    run = uuid.uuid4().hex[:12]
    ids: dict[str, int] = {}

    with db.cursor() as cur:
        for name, is_retracted in GRAPH_NODES.items():
            cur.execute(
                "INSERT INTO paper (doi, title, pub_year, is_retracted) "
                "VALUES (%s, %s, %s, %s)",
                (
                    f"10.9999/fixture-{run}.{name.lower()}",
                    f"FIXTURE {name}",
                    2024,
                    is_retracted,
                ),
            )
            ids[name] = cur.lastrowid

        cur.executemany(
            "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
            "VALUES (%s, %s, 'openalex')",
            [(ids[citing], ids[cited]) for citing, cited in GRAPH_EDGES],
        )

    return ids
