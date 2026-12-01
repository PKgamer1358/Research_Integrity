"""Builds parameterised SQL from a parsed query.

THE INVARIANT this module exists to guarantee, and which its tests assert
directly: **no user-supplied text ever appears in the returned SQL string.**

Everything a user typed becomes a BOUND PARAMETER. Every identifier in the SQL
comes from `allowlist.py`. The SQL is therefore assembled entirely from constants
that are enumerable by reading two files — which is what makes "where is
injection prevented?" answerable with a pointer rather than an argument.

The console returns `sql` and `parameters` as SEPARATE fields (docs/07 §4) and
the UI renders them separately. That is simultaneously the educational feature
the synopsis promised and the VISIBLE PROOF of parameterisation: a reader can see
that `'; DROP TABLE paper; --` sits in the parameter list, as a string, and never
in the query text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.nlq.allowlist import (
    ALLOWED_COLUMNS,
    DisallowedIdentifier,
    clamp_limit,
    resolve_column,
    resolve_operator,
    skeleton_for,
    skeleton_sql,
)
from app.nlq.parser import INTENT_COUNT, INTENT_GROUP, ParsedQuery


@dataclass(frozen=True)
class BuiltQuery:
    """A ready-to-execute query, with values held apart from the text."""

    sql: str
    parameters: list[Any]
    explanation: str
    result_columns: list[str]
    limit: int
    shape: str
    unrecognised: list[str] = field(default_factory=list)

    @property
    def is_fully_understood(self) -> bool:
        return not self.unrecognised

    def to_api_payload(self) -> dict[str, Any]:
        """docs/07 §4: sql and parameters as separate fields, never pre-joined."""
        return {
            "sql": self.sql,
            "parameters": list(self.parameters),
            "explanation": self.explanation,
            "result_columns": list(self.result_columns),
            "limit": self.limit,
            "shape": self.shape,
            "unrecognised_terms": list(self.unrecognised),
        }


class UnbuildableQuery(ValueError):
    """Raised when a parsed query cannot be turned into anything meaningful."""


def _escape_like(value: str) -> str:
    """Neutralise LIKE wildcards inside a user-supplied value.

    Without this, a user typing `%` gets `LIKE '%%%'` and matches every row —
    not an injection, but a denial-of-service through an accidental full scan.
    The backslash itself is escaped first, or escaping the wildcards would be
    escapable in turn.

    Note this operates on the PARAMETER, never on the SQL text.
    """
    return (
        value.replace("\\", "\\\\")
             .replace("%", "\\%")
             .replace("_", "\\_")
    )


def _coerce(value: Any, kind: str, column_key: str) -> Any:
    """Coerce a value to its column's type, refusing what will not convert.

    Type errors are caught here rather than reaching MySQL, where a string in an
    integer comparison would be silently coerced to 0 and quietly return the
    wrong rows.
    """
    if kind == "int":
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise UnbuildableQuery(
                f"{column_key} expects a number; got {value!r}"
            ) from exc
    if kind == "bool":
        if isinstance(value, bool):
            return value
        raise UnbuildableQuery(f"{column_key} expects true or false; got {value!r}")
    if kind == "enum":
        column = ALLOWED_COLUMNS[column_key]
        text = str(value)
        if text not in column.enum_values:
            raise UnbuildableQuery(
                f"{column_key} must be one of {sorted(column.enum_values)}; "
                f"got {text!r}"
            )
        return text
    return str(value)


def build(parsed: ParsedQuery, *, limit: int | None = None) -> BuiltQuery:
    """Assemble parameterised SQL from allowlisted keys.

    :raises UnbuildableQuery: when nothing in the question was understood, or a
        value cannot be coerced to its column's type.
    :raises DisallowedIdentifier: when a column key is outside the allowlist.
        Reaching this means a bug in the parser, not a user error — it is a
        defence-in-depth assertion at the point SQL is actually assembled.
    """
    if not parsed.understood_anything:
        raise UnbuildableQuery(
            "nothing in that question matched a known filter. "
            f"Understood columns: {sorted(ALLOWED_COLUMNS)}"
        )

    shape = skeleton_for(parsed.column_keys)
    from_clause = skeleton_sql(shape)

    parameters: list[Any] = []
    conditions: list[str] = []

    for filt in parsed.filters:
        # Both of these refuse rather than interpolate. The returned strings are
        # constants from allowlist.py, never anything the user typed.
        column = resolve_column(filt.column_key)
        sql_op = resolve_operator(filt.op_key, column)
        value = _coerce(filt.value, column.kind, column.key)

        if filt.op_key == "contains":
            conditions.append(f"{column.sql} LIKE %s")
            parameters.append(f"%{_escape_like(str(value))}%")
        else:
            conditions.append(f"{column.sql} {sql_op} %s")
            parameters.append(value)

    where_clause = ""
    if conditions:
        where_clause = "\n   AND ".join(conditions)
        where_clause = f" WHERE {where_clause}"

    effective_limit = clamp_limit(limit if limit is not None else parsed.limit)

    # -- SELECT, GROUP BY, ORDER BY per intent ----------------------------
    if parsed.intent == INTENT_GROUP:
        if parsed.group_by is None:
            raise UnbuildableQuery("grouping was requested without a column")
        group_column = resolve_column(parsed.group_by)
        select_clause = (
            f"SELECT {group_column.sql} AS grouping_key,\n"
            f"       COUNT(*) AS n"
        )
        tail = (
            f"\n GROUP BY {group_column.sql}"
            f"\n ORDER BY n DESC"
            f"\n LIMIT %s"
        )
        result_columns = ["grouping_key", "n"]

    elif parsed.intent == INTENT_COUNT:
        # COUNT(DISTINCT) because the retraction skeleton fans out: one notice
        # with 9 reasons produces 9 rows, and a bare COUNT(*) would report 9
        # papers where there is one. The measured mean is ~3.9 reasons per
        # notice (282,389 links across 72,399 notices), so this is not a corner
        # case — it would inflate nearly every count.
        select_clause = "SELECT COUNT(DISTINCT p.paper_id) AS n"
        tail = "\n LIMIT %s"
        result_columns = ["n"]

    else:
        select_clause = (
            "SELECT DISTINCT p.paper_id,\n"
            "       p.doi,\n"
            "       p.title,\n"
            "       p.pub_year,\n"
            "       p.is_retracted,\n"
            "       v.name AS venue_name"
        )
        tail = "\n ORDER BY p.paper_id\n LIMIT %s"
        result_columns = ["paper_id", "doi", "title", "pub_year",
                          "is_retracted", "venue_name"]

    # LIMIT is bound too, so the claim "every value is a bound parameter" holds
    # with no exceptions. The value is clamped before binding, so a request for
    # a million rows cannot become a full scan of a 74,000-row table.
    parameters.append(effective_limit)

    sql = f"{select_clause}\n{from_clause}{where_clause}{tail}"

    return BuiltQuery(
        sql=sql,
        parameters=parameters,
        explanation=explain(parsed, effective_limit, shape),
        result_columns=result_columns,
        limit=effective_limit,
        shape=shape,
        unrecognised=list(parsed.unrecognised),
    )


def explain(parsed: ParsedQuery, limit: int, shape: str) -> str:
    """A deterministic, template-generated description of the query.

    docs/16 §1: "Verdict explanations are generated from deterministic templates —
    never generated prose." The same rule applies here. A model-written
    explanation could describe a query it did not actually produce, which is
    worse than no explanation at all.
    """
    if parsed.intent == INTENT_GROUP and parsed.group_by:
        label = ALLOWED_COLUMNS[parsed.group_by].label
        head = f"Counting records grouped by {label}"
    elif parsed.intent == INTENT_COUNT:
        head = "Counting distinct papers"
    else:
        head = "Listing papers"

    if parsed.filters:
        clauses = " and ".join(f.describe() for f in parsed.filters)
        head = f"{head} where {clauses}"

    source = ("the retraction notices, joined to papers, venues and reasons"
              if shape == "retraction" else "the paper catalogue")
    parts = [f"{head}, from {source}.", f"Returning at most {limit} row(s)."]

    if parsed.unrecognised:
        parts.append(
            "Not understood, and therefore IGNORED rather than guessed at: "
            + ", ".join(repr(t) for t in parsed.unrecognised)
            + ". Those terms had no effect on the query above."
        )

    return " ".join(parts)


def parse_and_build(question: str, *, limit: int | None = None) -> BuiltQuery:
    """Convenience: parse then build."""
    from app.nlq.parser import parse

    return build(parse(question), limit=limit)
