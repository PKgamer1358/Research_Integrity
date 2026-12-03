"""Integration tests for the graded stored procedures (docs/05 §7).

These assert BEHAVIOUR. The headline test is
TestTransactionRollback::test_forced_failure_leaves_no_partial_report — docs/13 §5
calls that "the one to demo live", and it is the whole justification for wrapping
report generation in a transaction.

Procedures that COMMIT internally use the `committed_db` fixture, which cleans up
explicitly rather than relying on rollback.
"""

from __future__ import annotations

import pymysql
import pytest

from app.integrity.scoring import score_report
from tests.conftest import add_reference, make_paper, make_submission, make_user


def call_generate(conn, submission_id: int, max_depth: int = 2) -> None:
    with conn.cursor() as cur:
        cur.execute("CALL sp_generate_report(%s, %s)", (submission_id, max_depth))


def fetch_report(conn, submission_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT report_id, summary_risk_score, risk_band, nodes_visited, "
            "       method_version, rw_data_asof "
            "FROM integrity_report WHERE submission_id = %s", (submission_id,)
        )
        row = cur.fetchone()
        if row is None:
            return None
        return dict(zip(
            ["report_id", "summary_risk_score", "risk_band", "nodes_visited",
             "method_version", "rw_data_asof"], row
        ))


def fetch_items(conn, report_id: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT item_seq, verdict, risk_score, chain_retracted_d1, "
            "       chain_retracted_d2, chain_total_d1, chain_total_d2, "
            "       refs_data_available "
            "FROM report_item WHERE report_id = %s ORDER BY item_seq", (report_id,)
        )
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


# ===========================================================================
# sp_generate_report — the happy path
# ===========================================================================

class TestGenerateReport:
    def test_produces_a_report_with_one_item_per_reference(self, committed_db):
        conn, reg = committed_db
        user_id = make_user(conn, reg)
        sub_id = make_submission(conn, reg, user_id)
        for seq in range(1, 4):
            paper_id = make_paper(conn, reg, title=f"Paper {seq}")
            add_reference(conn, sub_id, seq, paper_id=paper_id, confidence=0.95)

        call_generate(conn, sub_id)

        report = fetch_report(conn, sub_id)
        assert report is not None
        items = fetch_items(conn, report["report_id"])
        assert len(items) == 3

    def test_sets_submission_to_complete(self, committed_db):
        conn, reg = committed_db
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1,
                      paper_id=make_paper(conn, reg), confidence=0.95)

        call_generate(conn, sub_id)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, progress_pct, completed_at IS NOT NULL "
                "FROM submission WHERE submission_id = %s", (sub_id,)
            )
            status, pct, has_completed = cur.fetchone()
        assert status == "COMPLETE"
        assert pct == 100
        assert has_completed == 1

    def test_records_method_version_and_freshness_stamp(self, committed_db):
        """method_version keeps historical reports interpretable after a
        recalibration (docs/15 §B1); rw_data_asof is docs/00 non-negotiable #5."""
        conn, reg = committed_db
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1,
                      paper_id=make_paper(conn, reg), confidence=0.95)

        call_generate(conn, sub_id)

        report = fetch_report(conn, sub_id)
        assert report["method_version"] == "v1"
        # The real RW ingest ran, so a freshness timestamp should exist.
        assert report["rw_data_asof"] is not None

    def test_report_is_one_to_one_with_submission(self, committed_db):
        """uq_report_submission enforces the 1:1. A second call must fail rather
        than silently producing a duplicate report."""
        conn, reg = committed_db
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1,
                      paper_id=make_paper(conn, reg), confidence=0.95)

        call_generate(conn, sub_id)
        with pytest.raises(pymysql.err.IntegrityError):
            call_generate(conn, sub_id)


# ===========================================================================
# Verdict assignment — DECISIONS.md A2b severity order
# ===========================================================================

class TestVerdictAssignment:
    def _single_ref_verdict(self, conn, reg, **ref_kwargs) -> str:
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1, **ref_kwargs)
        call_generate(conn, sub_id)
        report = fetch_report(conn, sub_id)
        return fetch_items(conn, report["report_id"])[0]["verdict"]

    def test_confidently_matched_clean_paper_is_clean(self, committed_db):
        conn, reg = committed_db
        verdict = self._single_ref_verdict(
            conn, reg, paper_id=make_paper(conn, reg), confidence=0.95
        )
        assert verdict == "CLEAN"

    def test_unmatched_reference_is_unverifiable_never_clean(self, committed_db):
        """docs/16 rule 7: a reference that could not be verified is NEVER
        reported as CLEAN, in any code path, under any circumstances."""
        conn, reg = committed_db
        verdict = self._single_ref_verdict(conn, reg, paper_id=None,
                                           confidence=None, method="none")
        assert verdict == "UNVERIFIABLE"

    def test_low_confidence_match_is_unverifiable(self, committed_db):
        """Below the M1 threshold of 0.820 we cannot assert anything."""
        conn, reg = committed_db
        verdict = self._single_ref_verdict(
            conn, reg, paper_id=make_paper(conn, reg), confidence=0.700
        )
        assert verdict == "UNVERIFIABLE"

    def test_confidence_exactly_at_threshold_is_assessed(self, committed_db):
        """0.820 is the inclusive boundary — at the threshold we DO assess."""
        conn, reg = committed_db
        verdict = self._single_ref_verdict(
            conn, reg, paper_id=make_paper(conn, reg), confidence=0.820
        )
        assert verdict == "CLEAN"

    def test_retracted_paper_is_retracted(self, committed_db):
        conn, reg = committed_db
        paper_id = make_paper(conn, reg, is_retracted=True)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO retraction (paper_id, rw_record_id, nature, "
                "retraction_date, source) "
                "VALUES (%s, %s, 'Retraction', '2024-01-01', 'retraction_watch')",
                (paper_id, f"PROC-R-{paper_id}"),
            )
        verdict = self._single_ref_verdict(conn, reg, paper_id=paper_id,
                                           confidence=0.99)
        assert verdict == "RETRACTED"

    def test_expression_of_concern_is_concern_not_retracted(self, committed_db):
        """CONCERN and RETRACTED are different claims and must not be conflated."""
        conn, reg = committed_db
        paper_id = make_paper(conn, reg, is_retracted=True)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO retraction (paper_id, rw_record_id, nature, "
                "retraction_date, source) VALUES "
                "(%s, %s, 'Expression of concern', '2024-01-01', 'retraction_watch')",
                (paper_id, f"PROC-EOC-{paper_id}"),
            )
        verdict = self._single_ref_verdict(conn, reg, paper_id=paper_id,
                                           confidence=0.99)
        assert verdict == "CONCERN"

    @pytest.mark.parametrize(
        "ref_type", ["book", "chapter", "standard", "web", "dataset"]
    )
    def test_non_article_types_are_not_applicable(self, committed_db, ref_type):
        """586 Book Chapter and 141 Guideline rows exist in the real corpus
        (data-inspection §5). NOT_APPLICABLE means 'this kind of thing is not
        retractable', which is distinct from UNVERIFIABLE."""
        conn, reg = committed_db
        verdict = self._single_ref_verdict(
            conn, reg, paper_id=make_paper(conn, reg), confidence=0.95,
            reference_type=ref_type,
        )
        assert verdict == "NOT_APPLICABLE"

    def test_retraction_outranks_not_applicable(self, committed_db):
        """A retracted book chapter is RETRACTED, not NOT_APPLICABLE — severity
        order in DECISIONS.md A2b puts RETRACTED first."""
        conn, reg = committed_db
        paper_id = make_paper(conn, reg, is_retracted=True)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO retraction (paper_id, rw_record_id, nature, "
                "retraction_date, source) "
                "VALUES (%s, %s, 'Retraction', '2024-01-01', 'retraction_watch')",
                (paper_id, f"PROC-BOOK-{paper_id}"),
            )
        verdict = self._single_ref_verdict(
            conn, reg, paper_id=paper_id, confidence=0.95, reference_type="book"
        )
        assert verdict == "RETRACTED"

    def test_unlisted_venue_is_venue_flag(self, committed_db):
        conn, reg = committed_db
        with conn.cursor() as cur:
            cur.execute("INSERT INTO venue (name) VALUES ('Unlisted Journal')")
            venue_id = cur.lastrowid
            reg["venue"].append(venue_id)
            cur.execute(
                "INSERT INTO venue_listing (venue_id, list_name, status) "
                "VALUES (%s, 'UGC_CARE', 'NOT_LISTED')", (venue_id,)
            )
        verdict = self._single_ref_verdict(
            conn, reg,
            paper_id=make_paper(conn, reg, venue_id=venue_id), confidence=0.95,
        )
        assert verdict == "CLEAN"

        with conn.cursor() as cur:
            cur.execute(
                "UPDATE venue_listing SET status = 'DELISTED' "
                "WHERE venue_id = %s AND list_name = 'UGC_CARE'", (venue_id,)
            )
        verdict_delisted = self._single_ref_verdict(
            conn, reg,
            paper_id=make_paper(conn, reg, venue_id=venue_id), confidence=0.95,
        )
        assert verdict_delisted == "VENUE_FLAG"

    def test_clean_paper_citing_a_retracted_one_is_chain_risk(self, committed_db):
        conn, reg = committed_db
        retracted = make_paper(conn, reg, is_retracted=True, title="Retracted ref")
        citing = make_paper(conn, reg, title="Clean citing paper",
                            refs_fetched=True)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
                "VALUES (%s, %s, 'openalex')", (citing, retracted)
            )
        verdict = self._single_ref_verdict(conn, reg, paper_id=citing,
                                           confidence=0.95)
        assert verdict == "CHAIN_RISK"


# ===========================================================================
# Chain risk via the multi-root recursive CTE
# ===========================================================================

class TestChainRiskInProcedure:
    def test_chain_counts_are_populated_per_reference(self, committed_db):
        """The multi-root CTE computes each reference's chain independently in a
        single statement."""
        conn, reg = committed_db
        retracted = make_paper(conn, reg, is_retracted=True)
        citing = make_paper(conn, reg, refs_fetched=True)
        clean_leaf = make_paper(conn, reg, refs_fetched=True)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
                "VALUES (%s, %s, 'openalex')", (citing, retracted)
            )

        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1, paper_id=citing, confidence=0.95)
        add_reference(conn, sub_id, 2, paper_id=clean_leaf, confidence=0.95)
        call_generate(conn, sub_id, max_depth=2)

        items = fetch_items(conn, fetch_report(conn, sub_id)["report_id"])
        by_seq = {i["item_seq"]: i for i in items}

        assert by_seq[1]["chain_retracted_d1"] == 1
        assert by_seq[1]["chain_total_d1"] == 1
        assert by_seq[2]["chain_retracted_d1"] == 0
        assert by_seq[2]["chain_total_d1"] == 0

    def test_nodes_visited_is_recorded_on_the_report(self, committed_db):
        conn, reg = committed_db
        a = make_paper(conn, reg)
        b = make_paper(conn, reg)
        citing = make_paper(conn, reg, refs_fetched=True)
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
                "VALUES (%s, %s, 'openalex')", [(citing, a), (citing, b)]
            )
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1, paper_id=citing, confidence=0.95)
        call_generate(conn, sub_id, max_depth=2)

        assert fetch_report(conn, sub_id)["nodes_visited"] == 2

    def test_refs_data_available_distinguishes_no_data_from_no_risk(
        self, committed_db
    ):
        """41% of real works have zero referenced_works (data-inspection §10.1).
        'No risky citations found' and 'we hold no citation data' are different
        claims and the report must be able to tell them apart."""
        conn, reg = committed_db
        never_fetched = make_paper(conn, reg, refs_fetched=False)
        fetched_empty = make_paper(conn, reg, refs_fetched=True)

        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1, paper_id=never_fetched, confidence=0.95)
        add_reference(conn, sub_id, 2, paper_id=fetched_empty, confidence=0.95)
        call_generate(conn, sub_id)

        items = fetch_items(conn, fetch_report(conn, sub_id)["report_id"])
        by_seq = {i["item_seq"]: i for i in items}
        assert by_seq[1]["refs_data_available"] == 0
        assert by_seq[2]["refs_data_available"] == 1


# ===========================================================================
# THE transaction showcase
# ===========================================================================

class TestTransactionRollback:
    def test_forced_failure_leaves_no_partial_report(self, committed_db):
        """docs/13 §5: "the one to demo live".

        max_depth = 9 violates chk_submission_depth's sibling CHECK on
        integrity_report.max_depth_used, so the very first INSERT inside the
        transaction fails. The EXIT HANDLER rolls back and RESIGNALs.

        Assert ZERO report rows and ZERO item rows afterwards. A half-written
        report is worse than no report: a user shown 12 of 50 references with no
        indication the other 38 were never assessed would reasonably conclude the
        missing ones are fine.
        """
        conn, reg = committed_db
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        for seq in range(1, 6):
            add_reference(conn, sub_id, seq,
                          paper_id=make_paper(conn, reg), confidence=0.95)

        with pytest.raises(pymysql.err.OperationalError):
            call_generate(conn, sub_id, max_depth=9)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM integrity_report WHERE submission_id = %s",
                (sub_id,),
            )
            assert cur.fetchone()[0] == 0, "a partial report survived the rollback"

            cur.execute(
                "SELECT COUNT(*) FROM report_item i "
                "JOIN integrity_report r ON r.report_id = i.report_id "
                "WHERE r.submission_id = %s", (sub_id,),
            )
            assert cur.fetchone()[0] == 0, "orphaned report items survived"

    def test_forced_failure_marks_submission_failed_scoring(self, committed_db):
        """The status UPDATE happens AFTER the ROLLBACK, so it survives — the
        failure is recorded even though the report is not."""
        conn, reg = committed_db
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1,
                      paper_id=make_paper(conn, reg), confidence=0.95)

        with pytest.raises(pymysql.err.OperationalError):
            call_generate(conn, sub_id, max_depth=9)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM submission WHERE submission_id = %s", (sub_id,)
            )
            assert cur.fetchone()[0] == "FAILED_SCORING"

    def test_error_is_resignalled_not_swallowed(self, committed_db):
        """Without RESIGNAL the Python worker would believe the report was
        produced. The caller must learn the job failed."""
        conn, reg = committed_db
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        add_reference(conn, sub_id, 1,
                      paper_id=make_paper(conn, reg), confidence=0.95)

        with pytest.raises(pymysql.err.OperationalError):
            call_generate(conn, sub_id, max_depth=9)


# ===========================================================================
# sp_recompute_report_risk — and the Python/SQL cross-check
# ===========================================================================

class TestRecomputeReportRisk:
    def _build_report_with_verdicts(self, conn, reg, verdicts: list[str]) -> int:
        """Insert a report whose items carry the given verdicts. Returns report_id.

        CLEAN items get confidence 0.99 so trg_before_insert_report_item permits
        them; everything else gets NULL, which the trigger allows.
        """
        sub_id = make_submission(conn, reg, make_user(conn, reg))
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, %s)",
                (sub_id, f"RPT{sub_id}".ljust(26, "0")[:26]),
            )
            report_id = cur.lastrowid
            for seq, verdict in enumerate(verdicts, start=1):
                confidence = 0.990 if verdict == "CLEAN" else None
                cur.execute(
                    "INSERT INTO report_item (report_id, item_seq, raw_reference, "
                    "verdict, match_confidence) VALUES (%s, %s, %s, %s, %s)",
                    (report_id, seq, f"ref {seq}", verdict, confidence),
                )
        return report_id

    def _score_and_band(self, conn, report_id: int) -> tuple[int, str]:
        with conn.cursor() as cur:
            cur.execute("CALL sp_recompute_report_risk(%s)", (report_id,))
            cur.execute(
                "SELECT summary_risk_score, risk_band, needs_recompute "
                "FROM integrity_report WHERE report_id = %s", (report_id,)
            )
            score, band, needs = cur.fetchone()
        assert needs == 0, "needs_recompute should be cleared after recompute"
        return int(score), band

    @pytest.mark.parametrize(
        "verdicts,expected_score,expected_band",
        [
            (["RETRACTED"], 45, "HIGH"),
            (["RETRACTED"] * 5, 65, "HIGH"),
            (["RETRACTED"] * 12, 100, "CRITICAL"),
            (["CONCERN"], 20, "MODERATE"),
            (["CONCERN"] * 4, 35, "MODERATE"),
            (["VENUE_FLAG"] * 3, 25, "MODERATE"),
            (["CLEAN"] * 10, 0, "LOW"),
            (["UNVERIFIABLE"] * 60, 5, "LOW"),
            (["NOT_APPLICABLE"] * 5, 0, "LOW"),
        ],
    )
    def test_a5c_formula_in_sql(self, committed_db, verdicts, expected_score,
                                expected_band):
        """DECISIONS.md A5c, computed in SQL. Same hand-derived numbers as the
        Python tests."""
        conn, reg = committed_db
        report_id = self._build_report_with_verdicts(conn, reg, verdicts)
        score, band = self._score_and_band(conn, report_id)
        assert (score, band) == (expected_score, expected_band)

    def test_unverifiable_does_not_escalate_in_sql_either(self, committed_db):
        """The case that decided A5c. A capped-sum SQL implementation would give
        100/CRITICAL on a bibliography with nothing wrong with it."""
        conn, reg = committed_db
        verdicts = ["UNVERIFIABLE"] * 60 + ["CLEAN"] * 240
        report_id = self._build_report_with_verdicts(conn, reg, verdicts)
        score, band = self._score_and_band(conn, report_id)
        assert (score, band) == (5, "LOW")

    @pytest.mark.parametrize(
        "verdicts",
        [
            ["RETRACTED"],
            ["RETRACTED", "RETRACTED", "CLEAN"],
            ["RETRACTED"] * 12,
            ["CONCERN", "VENUE_FLAG", "CHAIN_RISK"],
            ["UNVERIFIABLE"] * 60 + ["CLEAN"] * 240,
            ["CLEAN"] * 50,
            ["NOT_APPLICABLE", "UNVERIFIABLE", "CLEAN"],
            ["RETRACTED", "CONCERN", "VENUE_FLAG", "CHAIN_RISK",
             "UNVERIFIABLE", "NOT_APPLICABLE", "CLEAN"],
        ],
    )
    def test_sql_and_python_implementations_agree(self, committed_db, verdicts):
        """THE test that makes the duplication safe.

        A5c is implemented twice: in app/integrity/scoring.py (used by the Python
        pipeline) and inside sp_recompute_report_risk (so the whole rollup happens
        in one transaction). Duplication is a consistency risk; this test is what
        makes it acceptable. If the two ever drift, this fails.
        """
        conn, reg = committed_db
        report_id = self._build_report_with_verdicts(conn, reg, verdicts)
        sql_score, sql_band = self._score_and_band(conn, report_id)

        python_result = score_report(verdicts)

        assert sql_score == python_result.score, (
            f"SQL gave {sql_score}, Python gave {python_result.score} "
            f"for {len(verdicts)} refs — the two A5c implementations have drifted"
        )
        assert sql_band == python_result.band


# ===========================================================================
# sp_recompute_stale_reports — the cursor
# ===========================================================================

class TestRecomputeStaleReports:
    def test_cursor_recomputes_every_stale_report(self, committed_db):
        """A cursor is unavoidable here: the body must CALL a procedure per row,
        which cannot be expressed set-based."""
        conn, reg = committed_db
        report_ids = []
        for _ in range(3):
            sub_id = make_submission(conn, reg, make_user(conn, reg))
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO integrity_report "
                    "(submission_id, public_id, needs_recompute) "
                    "VALUES (%s, %s, TRUE)",
                    (sub_id, f"STALE{sub_id}".ljust(26, "0")[:26]),
                )
                report_id = cur.lastrowid
                cur.execute(
                    "INSERT INTO report_item (report_id, item_seq, raw_reference, "
                    "verdict) VALUES (%s, 1, 'ref', 'RETRACTED')", (report_id,)
                )
            report_ids.append(report_id)

        with conn.cursor() as cur:
            cur.execute("CALL sp_recompute_stale_reports(@n)")
            cur.execute("SELECT @n")
            recomputed = cur.fetchone()[0]

        assert recomputed >= 3

        with conn.cursor() as cur:
            placeholders = ", ".join(["%s"] * len(report_ids))
            cur.execute(
                f"SELECT COUNT(*) FROM integrity_report "
                f"WHERE report_id IN ({placeholders}) AND needs_recompute = TRUE",
                report_ids,
            )
            assert cur.fetchone()[0] == 0, "stale flags were not cleared"

            cur.execute(
                f"SELECT DISTINCT summary_risk_score FROM integrity_report "
                f"WHERE report_id IN ({placeholders})", report_ids,
            )
            scores = {int(r[0]) for r in cur.fetchall()}
        assert scores == {45}, "each single-RETRACTED report should score 45"


# ===========================================================================
# sp_ingest_paper
# ===========================================================================

class TestIngestPaper:
    def _ingest(self, conn, **kwargs) -> int:
        params = {
            "doi": None, "openalex_id": None, "title": "Ingested paper",
            "pub_year": 2024, "venue_name": None, "venue_issn": None,
            "article_type": None,
        }
        params.update(kwargs)
        with conn.cursor() as cur:
            cur.execute(
                "CALL sp_ingest_paper(%s, %s, %s, %s, %s, %s, %s, @pid)",
                (params["doi"], params["openalex_id"], params["title"],
                 params["pub_year"], params["venue_name"], params["venue_issn"],
                 params["article_type"]),
            )
            cur.execute("SELECT @pid")
            return int(cur.fetchone()[0])

    def test_inserts_a_new_paper_and_returns_its_id(self, committed_db):
        conn, reg = committed_db
        paper_id = self._ingest(conn, doi="10.9999/ingest-new", title="Fresh")
        reg["paper"].append(paper_id)
        assert paper_id > 0

    def test_is_idempotent_on_doi(self, committed_db):
        """The LAST_INSERT_ID(paper_id) trick returns the EXISTING row's id on
        conflict, so a repeat call upserts rather than duplicating."""
        conn, reg = committed_db
        first = self._ingest(conn, doi="10.9999/ingest-idem", title="First")
        reg["paper"].append(first)
        second = self._ingest(conn, doi="10.9999/ingest-idem", title="Second")
        assert first == second

        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM paper WHERE doi = '10.9999/ingest-idem'"
            )
            assert cur.fetchone()[0] == 1

    def test_does_not_erase_data_a_previous_payload_supplied(self, committed_db):
        """COALESCE on update: a later payload missing a field must not blank it."""
        conn, reg = committed_db
        paper_id = self._ingest(conn, doi="10.9999/ingest-coalesce",
                                 title="Has year", pub_year=2019)
        reg["paper"].append(paper_id)
        self._ingest(conn, doi="10.9999/ingest-coalesce",
                     title="Has year", pub_year=None)

        with conn.cursor() as cur:
            cur.execute("SELECT pub_year FROM paper WHERE paper_id = %s", (paper_id,))
            assert cur.fetchone()[0] == 2019

    def test_creates_and_links_the_venue(self, committed_db):
        conn, reg = committed_db
        paper_id = self._ingest(conn, doi="10.9999/ingest-venue",
                                 venue_name="Journal of Testing",
                                 venue_issn="1234-9999")
        reg["paper"].append(paper_id)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT v.name, v.issn_l FROM paper p "
                "JOIN venue v ON v.venue_id = p.venue_id WHERE p.paper_id = %s",
                (paper_id,),
            )
            name, issn = cur.fetchone()
            cur.execute("SELECT venue_id FROM venue WHERE issn_l = %s", (issn,))
            reg["venue"].append(cur.fetchone()[0])
        assert name == "Journal of Testing"
        assert issn == "1234-9999"

    def test_reuses_an_existing_venue_by_issn(self, committed_db):
        conn, reg = committed_db
        p1 = self._ingest(conn, doi="10.9999/ingest-v1",
                          venue_name="Shared Journal", venue_issn="5555-0001")
        p2 = self._ingest(conn, doi="10.9999/ingest-v2",
                          venue_name="Shared Journal", venue_issn="5555-0001")
        reg["paper"].extend([p1, p2])
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(DISTINCT venue_id) FROM paper "
                "WHERE paper_id IN (%s, %s)", (p1, p2)
            )
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT venue_id FROM venue WHERE issn_l = '5555-0001'")
            reg["venue"].append(cur.fetchone()[0])

    def test_paper_without_any_identifier_is_inserted_fresh(self, committed_db):
        """No DOI and no OpenAlex id means no dedup key. 8.17% of RW records are
        in this position (data-inspection §3)."""
        conn, reg = committed_db
        first = self._ingest(conn, title="No identifiers at all")
        second = self._ingest(conn, title="No identifiers at all")
        reg["paper"].extend([first, second])
        assert first != second
