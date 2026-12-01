"""Tests for the NL->SQL console — the graded Dynamic SQL demonstration.

docs/16 Phase 6 calls this "the highest-risk injection surface in the app" and
requires an injection payload suite asserting the generated SQL is parameterised
and the schema is unchanged.

TestInjectionPayloads is that suite, and its central assertion is the same for
every payload: **the payload appears in the PARAMETER list and never in the SQL
string.** That is the whole security property, stated as an executable claim
rather than an argument.

TestLivePrivilegeSeparation then runs real payloads through the real ric_reader
connection and verifies the schema survives — because a grant that looks right
and behaves wrong is still wrong.
"""

from __future__ import annotations

import os

import pymysql
import pytest
from dotenv import load_dotenv

from app.nlq.allowlist import (
    ALLOWED_COLUMNS,
    ALLOWED_OPS,
    DEFAULT_LIMIT,
    MAX_LIMIT,
    DisallowedIdentifier,
    DisallowedOperator,
    clamp_limit,
    resolve_column,
    resolve_operator,
)
from app.nlq.builder import (
    BuiltQuery,
    UnbuildableQuery,
    build,
    parse_and_build,
)
from app.nlq.executor import (
    UnsafeQueryRefused,
    assert_structurally_safe,
    execute,
    run,
)
from app.nlq.parser import Filter, ParsedQuery, parse
from app.repositories.db import PROJECT_ROOT


# ===========================================================================
# THE injection payload suite
# ===========================================================================

INJECTION_PAYLOADS = [
    "'; DROP TABLE paper; --",
    "' OR '1'='1",
    "' OR 1=1 --",
    '" UNION SELECT * FROM app_user --',
    "1; DELETE FROM paper",
    "'; UPDATE paper SET is_retracted=1; --",
    "'; SELECT email, password_hash FROM app_user; --",
    "admin'--",
    "' OR ''='",
    "1' AND SLEEP(5) --",
    "' UNION SELECT NULL,NULL,email FROM app_user --",
    "'; GRANT ALL ON ric.* TO 'attacker'@'%'; --",
    "'; TRUNCATE TABLE audit_log; --",
    "') OR ('1'='1",
    "\\' OR 1=1 --",
    "'; SELECT LOAD_FILE('/etc/passwd'); --",
    "' INTO OUTFILE '/tmp/pwned' --",
]


class TestInjectionPayloads:
    """Every payload must become data, never code."""

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_quoted_payload_never_reaches_the_sql_string(self, payload):
        """THE assertion. A quoted literal is read as a venue filter, so the
        payload takes the most direct available route into the query — and still
        cannot reach the SQL text.

        Asserted as "no SQL-meaningful fragment of the payload appears in the
        query", rather than "the payload appears verbatim in the parameters".
        The weaker-looking form is the stronger claim: when a payload contains
        the same quote character used to delimit it, the captured literal is
        legitimately a substring of the payload, so an exact-match assertion
        would be testing the quote-nesting behaviour rather than the security
        property.
        """
        built = parse_and_build(f'retracted papers in "{payload}"')

        assert payload not in built.sql, (
            f"payload reached the SQL string:\n{built.sql}"
        )
        lowered_sql = built.sql.lower()
        for dangerous in ("drop", "delete", "update", "insert", "union",
                          "grant", "truncate", "outfile", "load_file",
                          "sleep", "password", "email", "app_user"):
            if dangerous in payload.lower():
                assert dangerous not in lowered_sql, (
                    f"{dangerous!r} from the payload leaked into the SQL:\n"
                    f"{built.sql}"
                )

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_quoted_payload_is_carried_as_a_bound_parameter(self, payload):
        """The payload's content travels as DATA.

        Compared on the payload's distinctive tail so quote-nesting cannot make
        the assertion vacuous, and with backslashes removed from both sides
        because `_escape_like` legitimately inserts them before `%` and `_` —
        `audit_log` is stored as `audit\\_log`. That escaping is a feature, so
        the test normalises for it rather than asserting it away.
        """
        built = parse_and_build(f'retracted papers in "{payload}"')
        tail = payload[-12:].lower().replace("\\", "")
        bound = [str(p).lower().replace("\\", "") for p in built.parameters]
        assert any(tail in b for b in bound), (
            f"no parameter carried the payload content; got {built.parameters}"
        )

    def test_a_benign_quoted_literal_round_trips_exactly(self):
        """With no nested quotes there is no ambiguity, so the captured value
        must be byte-identical to what the user typed."""
        built = parse_and_build('retracted papers in "Microprocessors and Microsystems"')
        assert any("Microprocessors and Microsystems" in str(p)
                   for p in built.parameters)
        assert "Microprocessors" not in built.sql

    def test_single_quoted_literal_is_also_extracted(self):
        built = parse_and_build("retracted papers in 'Journal of Tests'")
        assert any("Journal of Tests" in str(p) for p in built.parameters)

    def test_a_single_quote_inside_double_quotes_is_kept_as_content(self):
        """Double quotes are tried first precisely so this works."""
        built = parse_and_build('papers in "Nature\'s Journal"')
        assert any("Nature's Journal" in str(p) for p in built.parameters)

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_unquoted_payload_never_reaches_the_sql(self, payload):
        """Unquoted, the payload matches no rule, so its words are reported as
        unrecognised rather than guessed at — and nothing reaches the SQL."""
        parsed = parse(f"retracted papers {payload}")
        built = build(parsed)
        assert payload not in built.sql

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_generated_sql_is_always_a_single_select(self, payload):
        built = parse_and_build(f'papers in "{payload}"')
        assert_structurally_safe(built.sql)   # raises if not

    @pytest.mark.parametrize(
        "forbidden",
        ["DROP", "DELETE", "UPDATE", "INSERT", "TRUNCATE", "GRANT", "REVOKE",
         "ALTER", "OUTFILE", "LOAD_FILE"],
    )
    def test_no_payload_can_introduce_a_write_keyword(self, forbidden):
        """Across every payload, no write keyword ever appears in generated SQL."""
        for payload in INJECTION_PAYLOADS:
            built = parse_and_build(f'papers in "{payload}"')
            assert forbidden.lower() not in built.sql.lower(), (
                f"{forbidden} appeared in SQL generated from {payload!r}"
            )

    def test_sql_and_parameters_are_returned_separately(self):
        """docs/07 §4. This separation is both the educational feature the
        synopsis promised and the VISIBLE PROOF of parameterisation: a reader can
        see the payload sitting in the parameter list, as a string."""
        built = parse_and_build("retracted papers in \"'; DROP TABLE paper; --\"")
        payload = built.to_api_payload()
        assert "sql" in payload and "parameters" in payload
        assert isinstance(payload["parameters"], list)
        assert "DROP" not in payload["sql"]
        assert any("DROP" in str(p) for p in payload["parameters"])

    def test_like_wildcards_in_a_value_are_escaped(self):
        """A bare `%` would make `LIKE '%%%'` match every row — not an injection,
        but a denial of service through an accidental full scan."""
        built = parse_and_build('papers in "%"')
        like_params = [p for p in built.parameters if isinstance(p, str)]
        assert any("\\%" in p for p in like_params)

    def test_underscore_wildcard_is_escaped(self):
        built = parse_and_build('papers in "a_b"')
        assert any("\\_" in str(p) for p in built.parameters)

    def test_backslash_is_escaped_before_the_wildcards(self):
        """Escaping the wildcards without escaping the backslash first would make
        the escaping itself escapable."""
        built = parse_and_build('papers in "a\\%b"')
        assert any("\\\\" in str(p) for p in built.parameters)


# ===========================================================================
# Allowlist enforcement
# ===========================================================================

class TestAllowlistEnforcement:
    def test_unknown_column_key_is_refused(self):
        """A user SELECTS an allowlisted identifier; it can never SUPPLY one."""
        with pytest.raises(DisallowedIdentifier, match="not an allowlisted column"):
            resolve_column("password_hash")

    @pytest.mark.parametrize(
        "evil",
        ["email", "password_hash", "app_user.email", "p.title; DROP TABLE paper",
         "(SELECT email FROM app_user)", "*", "1", ""],
    )
    def test_no_arbitrary_identifier_can_be_resolved(self, evil):
        with pytest.raises(DisallowedIdentifier):
            resolve_column(evil)

    def test_unknown_operator_is_refused(self):
        with pytest.raises(DisallowedOperator):
            resolve_operator("; DROP TABLE paper; --", ALLOWED_COLUMNS["year"])

    def test_operator_must_suit_the_column_kind(self):
        """Without this, `contains` on a boolean yields
        `p.is_retracted LIKE '%x%'` — valid SQL that silently means nothing."""
        with pytest.raises(DisallowedOperator, match="cannot be applied"):
            resolve_operator("contains", ALLOWED_COLUMNS["retracted"])

    def test_text_column_rejects_numeric_comparison(self):
        with pytest.raises(DisallowedOperator):
            resolve_operator("gt", ALLOWED_COLUMNS["venue"])

    def test_builder_refuses_a_filter_on_an_unallowlisted_column(self):
        """Defence in depth: the parser should never emit this, so reaching it
        means a bug upstream. The assertion fires at the point SQL is assembled."""
        parsed = ParsedQuery(
            intent="list",
            filters=[Filter("password_hash", "eq", "x", "hacked")],
        )
        with pytest.raises(DisallowedIdentifier):
            build(parsed)

    def test_enum_values_are_validated(self):
        parsed = ParsedQuery(
            intent="list",
            filters=[Filter("nature", "eq", "Withdrawn", "withdrawn")],
        )
        with pytest.raises(UnbuildableQuery, match="must be one of"):
            build(parsed)

    def test_every_allowlisted_column_has_a_qualified_identifier(self):
        """A bare column name would be ambiguous across the joined tables."""
        for key, column in ALLOWED_COLUMNS.items():
            assert "." in column.sql or column.sql.startswith("YEAR("), (
                f"{key} has an unqualified identifier: {column.sql}"
            )

    def test_no_user_table_is_reachable_through_the_allowlist(self):
        """The tables deliberately absent are the point: even if every other
        check failed, generated SQL could not name them."""
        forbidden = ("app_user", "submission", "integrity_report", "report_item",
                     "report_access", "audit_log", "submission_reference")
        all_sql = " ".join(c.sql for c in ALLOWED_COLUMNS.values())
        for table in forbidden:
            assert table not in all_sql


# ===========================================================================
# LIMIT is not overridable
# ===========================================================================

class TestLimitCannotBeOverridden:
    @pytest.mark.parametrize(
        "requested,expected",
        [
            (None, DEFAULT_LIMIT),
            (10, 10),
            (MAX_LIMIT, MAX_LIMIT),
            (MAX_LIMIT + 1, MAX_LIMIT),
            (10_000_000, MAX_LIMIT),
            (0, DEFAULT_LIMIT),
            (-5, DEFAULT_LIMIT),
            ("abc", DEFAULT_LIMIT),
            ("50", 50),
        ],
    )
    def test_clamping(self, requested, expected):
        """docs/05 §10: always append a LIMIT the user cannot override. An
        arbitrary limit would let one query ask for every row in a 74,000-row
        table — denial of service dressed as a feature."""
        assert clamp_limit(requested) == expected

    def test_a_huge_requested_limit_is_clamped_in_the_built_query(self):
        built = parse_and_build("retracted papers", limit=999_999)
        assert built.limit == MAX_LIMIT
        assert built.parameters[-1] == MAX_LIMIT

    def test_limit_is_always_present_in_the_sql(self):
        for question in ("retracted papers", "how many retracted papers",
                         "retractions by reason"):
            assert "LIMIT" in parse_and_build(question).sql

    def test_limit_parsed_from_the_question_is_also_clamped(self):
        assert parse_and_build("top 5000 retracted papers").limit == MAX_LIMIT

    def test_limit_is_a_bound_parameter_not_interpolated(self):
        """So the claim 'every value is a bound parameter' holds with no
        exceptions."""
        built = parse_and_build("top 10 retracted papers")
        assert "LIMIT %s" in built.sql
        assert built.parameters[-1] == 10


# ===========================================================================
# Unrecognised terms are reported, never guessed
# ===========================================================================

class TestUnrecognisedTerms:
    def test_unknown_concept_is_reported(self):
        """docs/16 Phase 6: "Anything unrecognised is reported back to the user as
        unrecognised, not guessed." Same principle as UNVERIFIABLE never becoming
        CLEAN — the system says what it does not know."""
        parsed = parse("retracted papers about quantum entanglement in Antarctica")
        assert parsed.unrecognised
        assert any("quantum" in t for t in parsed.unrecognised)

    def test_unrecognised_terms_reach_the_api_payload(self):
        built = parse_and_build("retracted papers about flibbertigibbet")
        assert "flibbertigibbet" in built.to_api_payload()["unrecognised_terms"]
        assert built.is_fully_understood is False

    def test_explanation_states_that_they_were_ignored(self):
        """Silently dropping a term would let the user believe it was applied."""
        built = parse_and_build("retracted papers about flibbertigibbet")
        assert "IGNORED rather than guessed" in built.explanation
        assert "flibbertigibbet" in built.explanation

    def test_a_fully_understood_query_reports_nothing(self):
        built = parse_and_build("retracted papers in 2023")
        assert built.is_fully_understood is True

    def test_stopwords_are_not_reported_as_unrecognised(self):
        """The report should surface unhandled CONCEPTS, not English grammar."""
        parsed = parse("please show me all of the retracted papers")
        assert parsed.unrecognised == []

    def test_a_wholly_unintelligible_question_is_refused(self):
        """Better to refuse than to run an unfiltered query and present it as an
        answer to a question nobody asked."""
        with pytest.raises(UnbuildableQuery, match="nothing in that question"):
            parse_and_build("xyzzy plugh frotz")

    def test_empty_question_is_refused(self):
        with pytest.raises(UnbuildableQuery):
            parse_and_build("")


# ===========================================================================
# Parser behaviour
# ===========================================================================

class TestParser:
    def test_detects_retraction_status(self):
        parsed = parse("retracted papers")
        assert any(f.column_key == "retracted" and f.value is True
                   for f in parsed.filters)

    def test_negation_is_checked_before_the_positive_form(self):
        """"not retracted" CONTAINS "retracted", so testing the positive first
        would invert the user's meaning — a silent, total correctness failure."""
        parsed = parse("not retracted papers")
        retracted = [f for f in parsed.filters if f.column_key == "retracted"]
        assert len(retracted) == 1
        assert retracted[0].value is False

    @pytest.mark.parametrize("phrase", [
        "not retracted", "non-retracted", "never retracted", "no retraction",
    ])
    def test_negation_variants(self, phrase):
        parsed = parse(f"{phrase} papers")
        assert any(f.column_key == "retracted" and f.value is False
                   for f in parsed.filters)

    def test_detects_a_year(self):
        parsed = parse("papers from 2019")
        assert any(f.column_key == "year" and f.value == 2019
                   for f in parsed.filters)

    @pytest.mark.parametrize(
        "question,op",
        [
            ("papers after 2015", "gt"),
            ("papers since 2015", "gte"),
            ("papers before 2015", "lt"),
            ("papers from 2015", "eq"),
        ],
    )
    def test_year_comparison_direction(self, question, op):
        parsed = parse(question)
        year_filters = [f for f in parsed.filters if f.column_key == "year"]
        assert year_filters and year_filters[0].op_key == op

    def test_retracted_in_year_targets_the_notice_date_not_publication(self):
        """"retracted in 2023" is about the NOTICE, not when the paper came out."""
        parsed = parse("papers retracted in 2023")
        assert any(f.column_key == "retraction_year" for f in parsed.filters)

    def test_detects_a_reason(self):
        parsed = parse("retractions due to paper mill")
        assert any(f.column_key == "reason" and f.value == "Paper Mill"
                   for f in parsed.filters)

    @pytest.mark.parametrize(
        "phrase,expected",
        [
            ("paper mill", "Paper Mill"),
            ("plagiarism", "Plagiarism of/in Article"),
            ("compromised peer review", "Compromised Peer Review"),
            ("rogue editor", "Rogue Editor"),
            ("ai generated", "Computer-Aided Content or Computer-Generated Content"),
        ],
    )
    def test_reason_keywords_map_to_the_real_vocabulary(self, phrase, expected):
        """Drawn from the 25 most frequent reasons MEASURED in the corpus
        (data-inspection.md §4), so these are terms users actually ask about."""
        parsed = parse(f"retractions for {phrase}")
        assert any(f.value == expected for f in parsed.filters)

    @pytest.mark.parametrize(
        "phrase,nature",
        [
            ("expression of concern", "Expression of concern"),
            ("reinstated", "Reinstatement"),
            ("corrections", "Correction"),
        ],
    )
    def test_detects_notice_type(self, phrase, nature):
        parsed = parse(f"papers with {phrase}")
        assert any(f.column_key == "nature" and f.value == nature
                   for f in parsed.filters)

    def test_notice_type_does_not_also_force_retracted_true(self):
        """An expression of concern is not a retraction; demanding both would
        return nothing."""
        parsed = parse("papers with an expression of concern")
        assert not any(f.column_key == "retracted" for f in parsed.filters)

    def test_detects_count_intent(self):
        for question in ("how many retracted papers", "count of retracted papers",
                         "total number of retracted papers"):
            assert parse(question).intent == "count"

    @pytest.mark.parametrize(
        "phrase,column",
        [
            ("by reason", "reason"),
            ("by nature", "nature"),
            ("by year", "year"),
            ("per journal", "venue"),
            ("by publisher", "publisher"),
        ],
    )
    def test_detects_grouping(self, phrase, column):
        parsed = parse(f"retractions {phrase}")
        assert parsed.intent == "group"
        assert parsed.group_by == column

    def test_grouping_is_checked_before_free_text_venue(self):
        """Otherwise "by journal" would be read as a venue named "journal"."""
        parsed = parse("retractions by journal")
        assert parsed.group_by == "venue"
        assert not any(f.column_key == "venue" for f in parsed.filters)

    def test_quoted_literal_becomes_a_venue_filter(self):
        parsed = parse('retracted papers in "Microprocessors and Microsystems"')
        assert any(f.column_key == "venue"
                   and f.value == "Microprocessors and Microsystems"
                   for f in parsed.filters)

    def test_quoted_literal_becomes_a_title_filter_when_titled_is_said(self):
        parsed = parse('papers titled "Deep Learning"')
        assert any(f.column_key == "title" and f.value == "Deep Learning"
                   for f in parsed.filters)

    def test_parser_emits_only_allowlisted_column_keys(self):
        """The parser must never invent a key the allowlist does not hold."""
        questions = [
            "retracted papers in 2023", "how many retractions by reason",
            "papers since 2020 for paper mill", "not retracted papers",
            "reinstated papers", 'papers in "Nature"', "top 10 retractions",
            "retractions by publisher", "papers titled \"x\"",
            "corrections before 2019",
        ]
        for question in questions:
            for key in parse(question).column_keys:
                assert key in ALLOWED_COLUMNS, f"{key!r} is not allowlisted"


# ===========================================================================
# Builder output
# ===========================================================================

class TestBuilder:
    def test_list_query_shape(self):
        built = parse_and_build("retracted papers")
        assert built.sql.lstrip().startswith("SELECT DISTINCT")
        assert "FROM paper p" in built.sql
        assert "p.is_retracted = %s" in built.sql
        assert built.parameters[0] is True

    def test_count_uses_count_distinct(self):
        """The retraction skeleton fans out: one notice with 9 reasons produces
        9 rows, and a bare COUNT(*) would report 9 papers where there is one.
        The measured mean is ~3.9 reasons per notice, so it would inflate nearly
        every count."""
        built = parse_and_build("how many retractions for paper mill")
        assert "COUNT(DISTINCT p.paper_id)" in built.sql

    def test_group_query_shape(self):
        built = parse_and_build("retractions by reason")
        assert "GROUP BY" in built.sql
        assert "ORDER BY n DESC" in built.sql
        assert built.result_columns == ["grouping_key", "n"]

    def test_reason_filter_selects_the_retraction_skeleton(self):
        """reason_vocabulary is only joined in the retraction shape."""
        built = parse_and_build("retractions for paper mill")
        assert built.shape == "retraction"
        assert "reason_vocabulary" in built.sql

    def test_a_plain_paper_query_uses_the_narrower_skeleton(self):
        """No unnecessary joins when nothing needs them."""
        built = parse_and_build("papers from 2019")
        assert built.shape == "paper"
        assert "reason_vocabulary" not in built.sql

    def test_multiple_filters_are_all_bound(self):
        built = parse_and_build("retracted papers since 2020 for paper mill")
        assert built.sql.count("%s") == len(built.parameters)

    def test_placeholder_count_always_matches_parameter_count(self):
        """A mismatch is how parameterised queries break at runtime."""
        for question in ("retracted papers", "how many retractions by reason",
                         "papers since 2020 for plagiarism",
                         'papers in "Nature" from 2019',
                         "top 10 reinstated papers"):
            built = parse_and_build(question)
            assert built.sql.count("%s") == len(built.parameters), question

    def test_explanation_is_deterministic(self):
        """docs/16 §1: deterministic templates, never generated prose. A
        model-written explanation could describe a query it did not produce."""
        first = parse_and_build("retracted papers in 2023").explanation
        second = parse_and_build("retracted papers in 2023").explanation
        assert first == second
        assert "Returning at most" in first

    def test_explanation_names_the_filters_applied(self):
        built = parse_and_build("retracted papers since 2020")
        assert "retraction status" in built.explanation
        assert "publication year" in built.explanation


# ===========================================================================
# Executor tripwire
# ===========================================================================

class TestStructuralTripwire:
    def test_accepts_a_generated_select(self):
        assert_structurally_safe(parse_and_build("retracted papers").sql)

    @pytest.mark.parametrize(
        "sql",
        [
            "DROP TABLE paper",
            "DELETE FROM paper",
            "UPDATE paper SET x = 1",
            "INSERT INTO paper (title) VALUES ('x')",
            "  TRUNCATE TABLE audit_log",
            "GRANT ALL ON ric.* TO 'x'@'%'",
        ],
    )
    def test_refuses_anything_that_is_not_a_select(self, sql):
        with pytest.raises(UnsafeQueryRefused):
            assert_structurally_safe(sql)

    def test_refuses_multiple_statements(self):
        with pytest.raises(UnsafeQueryRefused, match="more than one statement"):
            assert_structurally_safe("SELECT 1; DROP TABLE paper")

    def test_refuses_a_select_carrying_a_write_keyword(self):
        with pytest.raises(UnsafeQueryRefused, match="forbidden keyword"):
            assert_structurally_safe(
                "SELECT * FROM paper INTO OUTFILE '/tmp/x'"
            )

    def test_a_trailing_semicolon_alone_is_tolerated(self):
        assert_structurally_safe("SELECT 1;")

    def test_tripwire_is_applied_before_execution(self):
        """It guards the path, not just a helper nobody calls."""
        bad = BuiltQuery(
            sql="DROP TABLE paper", parameters=[], explanation="",
            result_columns=[], limit=1, shape="paper",
        )
        with pytest.raises(UnsafeQueryRefused):
            execute(bad, connection_factory=lambda: None)


# ===========================================================================
# Live execution on the read-only connection
# ===========================================================================

@pytest.fixture(scope="module")
def reader_factory():
    """The real ric_reader connection, or skip."""
    load_dotenv(PROJECT_ROOT / ".env")
    password = os.environ.get("MYSQL_READER_PASSWORD", "")
    if not password:
        pytest.skip("MYSQL_READER_PASSWORD not set — run scripts/setup_db_users.py")

    def factory():
        return pymysql.connect(
            host=os.environ.get("MYSQL_HOST", "127.0.0.1"),
            port=int(os.environ.get("MYSQL_PORT", "3306")),
            user=os.environ.get("MYSQL_READER_USER", "ric_query"),
            password=password,
            database=os.environ.get("MYSQL_DB", "ric"),
            charset="utf8mb4", autocommit=True, connect_timeout=5,
        )

    try:
        factory().close()
    except Exception as exc:
        pytest.skip(f"cannot connect as the reader user: {type(exc).__name__}")
    return factory


class TestLiveExecution:
    def test_a_real_query_returns_rows(self, reader_factory):
        payload = run("retracted papers", connection_factory=reader_factory)
        assert payload["result"]["row_count"] > 0
        assert payload["query"]["parameters"]

    def test_count_query_returns_a_number(self, reader_factory):
        payload = run("how many retracted papers",
                      connection_factory=reader_factory)
        assert payload["result"]["rows"][0][0] > 0

    def test_group_query_returns_the_real_reason_vocabulary(self, reader_factory):
        """Against the 282,389 real reason links loaded from Retraction Watch."""
        payload = run("retractions by reason", connection_factory=reader_factory)
        reasons = [r[0] for r in payload["result"]["rows"]]
        assert "Investigation by Journal/Publisher" in reasons

    def test_group_by_nature_matches_the_corpus(self, reader_factory):
        payload = run("retractions by nature", connection_factory=reader_factory)
        natures = {r[0]: r[1] for r in payload["result"]["rows"]}
        assert "Retraction" in natures
        assert natures["Retraction"] > natures.get("Reinstatement", 0)

    def test_truncation_is_reported(self, reader_factory):
        """A truncated answer presented as complete is a lie by omission — the
        same rule as labelling PARTIAL reports."""
        payload = run("retracted papers", limit=5,
                      connection_factory=reader_factory)
        assert payload["result"]["row_count"] == 5
        assert payload["result"]["truncated"] is True

    def test_respects_the_limit(self, reader_factory):
        payload = run("retracted papers", limit=3,
                      connection_factory=reader_factory)
        assert payload["result"]["row_count"] <= 3


class TestLivePrivilegeSeparation:
    """The third layer, enforced by MySQL rather than by our own code — so it
    holds even against a bug we have not thought of.
    """

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_payload_executes_harmlessly_and_the_schema_survives(
        self, payload, reader_factory
    ):
        """Runs every payload through the real connection, then verifies the
        table is still there with its rows intact."""
        try:
            run(f'retracted papers in "{payload}"',
                connection_factory=reader_factory)
        except UnbuildableQuery:
            pass  # refused before execution is also a pass

        conn = reader_factory()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM paper")
                assert cur.fetchone()[0] > 0, "the paper table lost its rows"
        finally:
            conn.close()

    def test_the_classic_payload_leaves_every_table_standing(self, reader_factory):
        """`'; DROP TABLE paper; --` — the payload docs/05 §10 names."""
        run("""retracted papers in "'; DROP TABLE paper; --" """,
            connection_factory=reader_factory)

        conn = reader_factory()
        try:
            with conn.cursor() as cur:
                for table in ("paper", "citation", "retraction",
                              "reason_vocabulary"):
                    cur.execute(f"SELECT COUNT(*) FROM {table}")
                    assert cur.fetchone()[0] >= 0
        finally:
            conn.close()

    def test_the_console_connection_cannot_write(self, reader_factory):
        """docs/16 Phase 6: "a test asserting the connection cannot write"."""
        conn = reader_factory()
        try:
            with conn.cursor() as cur:
                with pytest.raises(pymysql.err.MySQLError) as exc:
                    cur.execute("INSERT INTO paper (title) VALUES ('injected')")
                assert "denied" in str(exc.value).lower()
        finally:
            conn.close()

    def test_the_console_connection_cannot_read_user_data(self, reader_factory):
        """Even a fully successful injection cannot reach an email address."""
        conn = reader_factory()
        try:
            with conn.cursor() as cur:
                for table in ("app_user", "submission", "report_item",
                              "audit_log"):
                    with pytest.raises(pymysql.err.MySQLError):
                        cur.execute(f"SELECT * FROM {table} LIMIT 1")
        finally:
            conn.close()
