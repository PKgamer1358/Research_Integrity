"""The identifier allowlist — the security core of the NL->SQL console.

THIS FILE IS THE ANSWER to "where is SQL injection prevented?". It is deliberately
one small, auditable module rather than logic spread across a query builder.

The rule that makes dynamic SQL both a valid demonstration and not a
vulnerability (docs/05 §10):

    VALUES      -> always bound parameters, never formatted into the query.
    IDENTIFIERS -> only from the hard-coded tables below. User input SELECTS
                   which allowlisted identifier to use; it can never SUPPLY one.
    OPERATORS   -> an allowlisted set, never passed through.
    LIMIT       -> always appended, and the user cannot override it.

WHY AN ALLOWLIST RATHER THAN ESCAPING. MySQL cannot bind an identifier: there is
no placeholder for a table or column name, so `SELECT %s FROM paper` cannot work.
That leaves exactly two options for a query whose shape depends on user input —
interpolate the identifier, or choose from a fixed set. Interpolation with
escaping is a bet that the escaping is perfect forever. An allowlist is a proof:
the set of identifiers that can ever appear in generated SQL is enumerable by
reading this file, and nothing a user types can extend it.

The same principle already appears in `retraction_repo.count_rows`, which
validates a table name against a frozenset for the same reason.
"""

from __future__ import annotations

from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Columns the user may filter and group on
# ---------------------------------------------------------------------------
#
# A user-facing KEY maps to a fully-qualified SQL identifier. The key is what a
# parsed query may name; the value is the only thing that ever reaches the SQL
# string. Adding a column here is a deliberate, reviewable act.
#
# `sql` is the qualified identifier. `kind` drives value coercion and which
# operators are legal, so a text operator cannot be applied to a boolean column.
# `label` is for the human-readable explanation shown alongside the SQL.


@dataclass(frozen=True)
class Column:
    key: str
    sql: str
    kind: str          # 'int' | 'text' | 'bool' | 'date' | 'enum'
    label: str
    enum_values: frozenset[str] = frozenset()


ALLOWED_COLUMNS: dict[str, Column] = {
    "year": Column(
        key="year", sql="p.pub_year", kind="int",
        label="publication year",
    ),
    "retracted": Column(
        key="retracted", sql="p.is_retracted", kind="bool",
        label="retraction status",
    ),
    "title": Column(
        key="title", sql="p.title", kind="text",
        label="paper title",
    ),
    "venue": Column(
        key="venue", sql="v.name", kind="text",
        label="venue name",
    ),
    "publisher": Column(
        key="publisher", sql="v.publisher", kind="text",
        label="publisher",
    ),
    "reason": Column(
        # docs/05 §10 sketches `"reason": "r.reason"`, from the pre-normalisation
        # schema where retraction.reason was a packed VARCHAR. Migration 002
        # replaced that with the reason_vocabulary junction (a 1NF fix driven by
        # the measured data), so the identifier is now the vocabulary's text
        # column. The allowlist is where that change surfaces.
        key="reason", sql="rv.reason_text", kind="text",
        label="retraction reason",
    ),
    "nature": Column(
        key="nature", sql="r.nature", kind="enum",
        label="notice type",
        enum_values=frozenset({
            "Retraction", "Correction", "Expression of concern", "Reinstatement",
        }),
    ),
    "retraction_year": Column(
        key="retraction_year", sql="YEAR(r.retraction_date)", kind="int",
        label="year of the retraction notice",
    ),
    "article_type": Column(
        key="article_type", sql="p.article_type", kind="text",
        label="article type",
    ),
    "paywalled": Column(
        key="paywalled", sql="r.paywalled", kind="enum",
        label="notice paywalled",
        enum_values=frozenset({"Yes", "No", "Unknown"}),
    ),
}

# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------
#
# A user-facing key maps to a SQL operator. Again: the key is selectable, the
# operator string is not supplied.

ALLOWED_OPS: dict[str, str] = {
    "eq": "=",
    "ne": "<>",
    "gt": ">",
    "lt": "<",
    "gte": ">=",
    "lte": "<=",
    "contains": "LIKE",
}

# Which operators make sense for which column kind. Without this, `contains` could
# be applied to a boolean and produce `p.is_retracted LIKE '%x%'` — valid SQL that
# silently means nothing useful.
OPS_BY_KIND: dict[str, frozenset[str]] = {
    "int": frozenset({"eq", "ne", "gt", "lt", "gte", "lte"}),
    "date": frozenset({"eq", "ne", "gt", "lt", "gte", "lte"}),
    "text": frozenset({"eq", "ne", "contains"}),
    "bool": frozenset({"eq"}),
    "enum": frozenset({"eq", "ne"}),
}

# ---------------------------------------------------------------------------
# Query shapes
# ---------------------------------------------------------------------------
#
# The FROM/JOIN skeleton is FIXED, not assembled from user input. A query can
# only choose among these shapes; it cannot add a table, change a join
# condition, or reach a table that is not here.
#
# Note which tables are absent and deliberately unreachable: app_user,
# submission, integrity_report, report_item, report_access, audit_log. Even if
# every check above were defeated, the generated SQL could not name them — and
# the ric_reader role the query runs as cannot read them either (migration 004).
# Two independent layers, neither relying on the other.

PAPER_SKELETON = """
  FROM paper p
  LEFT JOIN venue v ON v.venue_id = p.venue_id
""".strip()

RETRACTION_SKELETON = """
  FROM retraction r
  JOIN paper p ON p.paper_id = r.paper_id
  LEFT JOIN venue v ON v.venue_id = p.venue_id
  LEFT JOIN retraction_reason rr ON rr.retraction_id = r.retraction_id
  LEFT JOIN reason_vocabulary rv ON rv.reason_id = rr.reason_id
""".strip()

# Which skeleton each column is reachable from. A filter on `reason` requires the
# retraction skeleton, because reason_vocabulary is only joined there.
COLUMNS_BY_SKELETON: dict[str, frozenset[str]] = {
    "paper": frozenset({
        "year", "retracted", "title", "venue", "publisher", "article_type",
    }),
    "retraction": frozenset({
        "year", "retracted", "title", "venue", "publisher", "article_type",
        "reason", "nature", "retraction_year", "paywalled",
    }),
}

# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

DEFAULT_LIMIT = 25
MAX_LIMIT = 100


def clamp_limit(requested: int | None) -> int:
    """Bound the row limit. docs/05 §10: the user cannot override it.

    A requested limit is treated as a HINT, not an instruction. Honouring an
    arbitrary limit would let one query ask for every row in a 74,000-row table,
    which is a denial-of-service vector dressed as a feature.
    """
    if requested is None:
        return DEFAULT_LIMIT
    try:
        value = int(requested)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    if value < 1:
        return DEFAULT_LIMIT
    return min(value, MAX_LIMIT)


# ---------------------------------------------------------------------------
# Validation helpers — the only gates generated SQL passes through
# ---------------------------------------------------------------------------

class DisallowedIdentifier(ValueError):
    """Raised when something tries to use an identifier outside the allowlist.

    Reaching this exception means a bug upstream, not a user error: the parser is
    supposed to emit only allowlisted keys. It is a defence-in-depth assertion at
    the boundary where SQL is actually assembled.
    """


class DisallowedOperator(ValueError):
    """Raised when an operator is not in ALLOWED_OPS, or not legal for the kind."""


def resolve_column(key: str) -> Column:
    """Map a user-facing key to its allowlisted Column, or refuse."""
    column = ALLOWED_COLUMNS.get(key)
    if column is None:
        raise DisallowedIdentifier(
            f"{key!r} is not an allowlisted column; "
            f"allowed: {sorted(ALLOWED_COLUMNS)}"
        )
    return column


def resolve_operator(op_key: str, column: Column) -> str:
    """Map an operator key to its SQL operator, checking it suits the column."""
    sql_op = ALLOWED_OPS.get(op_key)
    if sql_op is None:
        raise DisallowedOperator(
            f"{op_key!r} is not an allowlisted operator; "
            f"allowed: {sorted(ALLOWED_OPS)}"
        )
    legal = OPS_BY_KIND.get(column.kind, frozenset())
    if op_key not in legal:
        raise DisallowedOperator(
            f"operator {op_key!r} cannot be applied to {column.key!r} "
            f"(kind {column.kind}); allowed for this column: {sorted(legal)}"
        )
    return sql_op


def skeleton_for(column_keys: set[str]) -> str:
    """Pick the narrowest fixed skeleton that reaches every requested column."""
    for name in ("paper", "retraction"):
        if column_keys <= COLUMNS_BY_SKELETON[name]:
            return name
    unreachable = column_keys - COLUMNS_BY_SKELETON["retraction"]
    raise DisallowedIdentifier(
        f"no query shape reaches column(s): {sorted(unreachable)}"
    )


def skeleton_sql(name: str) -> str:
    if name == "paper":
        return PAPER_SKELETON
    if name == "retraction":
        return RETRACTION_SKELETON
    raise DisallowedIdentifier(f"{name!r} is not a known query shape")
