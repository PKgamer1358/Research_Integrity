"""Executes a built query on the READ-ONLY connection.

docs/16 Phase 6 item 4: the console runs on a SEPARATE connection authenticated
as `ric_reader`, which migration 004 grants SELECT on bibliographic tables only
and no access whatsoever to app_user, submission, integrity_report, report_item,
report_access, audit_log or submission_reference.

THREE INDEPENDENT LAYERS protect this surface, and none relies on another:

  1. The identifier allowlist  — generated SQL can only name constants from
                                 allowlist.py, so it cannot reference a user
                                 table or an unexpected column.
  2. Bound parameters          — every user-supplied value is bound, so no input
                                 is ever parsed as SQL.
  3. Database privileges       — the connection cannot write anything and cannot
                                 read a single user record, so even total failure
                                 of layers 1 and 2 cannot modify data or leak PII.

Layer 3 is the one worth emphasising in a viva: it holds even against a bug we
have not thought of, because it is enforced by MySQL rather than by our own code.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from app.nlq.builder import BuiltQuery

logger = logging.getLogger(__name__)

# Statement timeout for console queries. A question that cannot be answered in
# five seconds is a question that should be refused rather than allowed to hold a
# connection — the console is a demonstration, not an analytics warehouse.
STATEMENT_TIMEOUT_MS = 5000

_LEADING_SELECT_RE = re.compile(r"^\s*SELECT\b", re.IGNORECASE)
# One statement only. A ';' anywhere outside a trailing position would mean the
# builder produced something it never should.
_STATEMENT_SPLIT_RE = re.compile(r";\s*\S")


class UnsafeQueryRefused(RuntimeError):
    """The built SQL failed a final structural check.

    Reaching this is a BUG IN OUR BUILDER, not a user action — the builder
    assembles SQL from constants, so it cannot legitimately produce anything that
    fails these checks. It exists as a tripwire: if a future change to the builder
    ever allowed interpolation, this fires before the statement reaches MySQL.
    """


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    row_count: int
    elapsed_ms: float
    truncated: bool
    sql: str
    parameters: list[Any] = field(default_factory=list)

    def to_api_payload(self) -> dict[str, Any]:
        return {
            "columns": list(self.columns),
            "rows": [list(r) for r in self.rows],
            "row_count": self.row_count,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "truncated": self.truncated,
        }


def assert_structurally_safe(sql: str) -> None:
    """Final tripwire before execution.

    Deliberately paranoid about things the builder cannot produce. If any of
    these ever fires, the builder has regressed — which is exactly when a
    tripwire earns its place.
    """
    if not _LEADING_SELECT_RE.match(sql):
        raise UnsafeQueryRefused(
            f"generated SQL must begin with SELECT; got {sql[:60]!r}"
        )
    if _STATEMENT_SPLIT_RE.search(sql):
        raise UnsafeQueryRefused(
            "generated SQL contains more than one statement"
        )
    lowered = sql.lower()
    for forbidden in (
        " insert ", " update ", " delete ", " drop ", " alter ", " create ",
        " truncate ", " grant ", " revoke ", " into outfile", " load_file",
    ):
        if forbidden in f" {lowered} ":
            raise UnsafeQueryRefused(
                f"generated SQL contains the forbidden keyword {forbidden.strip()!r}"
            )


def execute(
    built: BuiltQuery,
    *,
    connection_factory=None,
) -> QueryResult:
    """Run a built query on the read-only connection and return its rows.

    :param connection_factory: injectable for tests. Defaults to
        `db.connect_reader`, the ric_reader connection.
    """
    assert_structurally_safe(built.sql)

    if connection_factory is None:
        from app.repositories import db

        connection_factory = db.connect_reader

    conn = connection_factory()
    started = time.perf_counter()
    try:
        with conn.cursor() as cur:
            # Server-side cap, so a pathological plan cannot hold the connection
            # even though the row limit is already bound.
            try:
                cur.execute(
                    "SET SESSION MAX_EXECUTION_TIME = %s", (STATEMENT_TIMEOUT_MS,)
                )
            except Exception:
                # MAX_EXECUTION_TIME is MySQL 5.7.8+; a missing variable should
                # not block the query, and the LIMIT remains in force.
                logger.debug("MAX_EXECUTION_TIME unavailable on this server")

            cur.execute(built.sql, tuple(built.parameters))
            columns = [c[0] for c in (cur.description or [])]
            rows = list(cur.fetchall())
    finally:
        conn.close()

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return QueryResult(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        elapsed_ms=elapsed_ms,
        # Equal to the limit means there may be more rows than shown. Saying so
        # matters for the same reason PARTIAL reports must be labelled: a
        # truncated answer presented as complete is a lie by omission.
        truncated=len(rows) >= built.limit,
        sql=built.sql,
        parameters=list(built.parameters),
    )


def run(question: str, *, limit: int | None = None,
        connection_factory=None) -> dict[str, Any]:
    """Parse, build and execute — the console's single entry point.

    Returns the docs/07 §4 payload, with `sql` and `parameters` kept separate so
    the UI can render them apart. That separation is the visible proof of
    parameterisation.
    """
    from app.nlq.builder import parse_and_build

    built = parse_and_build(question, limit=limit)
    result = execute(built, connection_factory=connection_factory)
    return {
        "question": question,
        "query": built.to_api_payload(),
        "result": result.to_api_payload(),
    }
