"""Integration tests for the graded views (docs/05 §9).

The headline test is TestUserReportIsolation — docs/13 §5 requires proving that
user A cannot see user B's rows. That is the graded row-level-security
demonstration, and the test that would catch the most damaging possible
regression.
"""

from __future__ import annotations

import pytest


def make_user_with_report(cur, token: str, *, score: int = 0,
                          band: str = "LOW") -> tuple[int, int]:
    """Create a user, a submission and a report. Returns (user_id, report_id)."""
    cur.execute(
        "INSERT INTO app_user (public_id, email, password_hash) VALUES (%s, %s, 'x')",
        (token.ljust(26, "0")[:26], f"{token.lower()}@example.test"),
    )
    user_id = cur.lastrowid
    cur.execute(
        "INSERT INTO submission (public_id, user_id, source_kind, reference_count) "
        "VALUES (%s, %s, 'paste_text', 3)",
        (("S" + token).ljust(26, "0")[:26], user_id),
    )
    submission_id = cur.lastrowid
    cur.execute(
        "INSERT INTO integrity_report (submission_id, public_id, "
        "summary_risk_score, risk_band) VALUES (%s, %s, %s, %s)",
        (submission_id, ("R" + token).ljust(26, "0")[:26], score, band),
    )
    return user_id, cur.lastrowid


def add_item(cur, report_id: int, seq: int, verdict: str,
             *, confidence: float | None = None,
             refs_available: bool = False) -> None:
    if verdict == "CLEAN" and confidence is None:
        confidence = 0.990  # the trigger requires it
    cur.execute(
        "INSERT INTO report_item (report_id, item_seq, raw_reference, verdict, "
        "match_confidence, refs_data_available) VALUES (%s, %s, %s, %s, %s, %s)",
        (report_id, seq, f"ref {seq}", verdict, confidence, refs_available),
    )


# ===========================================================================
# v_user_reports — the graded row-level isolation
# ===========================================================================

class TestUserReportIsolation:
    def test_user_a_sees_only_their_own_reports(self, db):
        with db.cursor() as cur:
            user_a, report_a = make_user_with_report(cur, "VIEWUSERA")
            user_b, report_b = make_user_with_report(cur, "VIEWUSERB")

            cur.execute("SET @ric_user_id = %s", (user_a,))
            cur.execute("SELECT report_id FROM v_user_reports")
            visible = {r[0] for r in cur.fetchall()}

        assert report_a in visible
        assert report_b not in visible, "user A can see user B's report"

    def test_user_b_sees_only_their_own_reports(self, db):
        with db.cursor() as cur:
            user_a, report_a = make_user_with_report(cur, "VIEWUSERC")
            user_b, report_b = make_user_with_report(cur, "VIEWUSERD")

            cur.execute("SET @ric_user_id = %s", (user_b,))
            cur.execute("SELECT report_id FROM v_user_reports")
            visible = {r[0] for r in cur.fetchall()}

        assert report_b in visible
        assert report_a not in visible

    def test_switching_the_session_variable_switches_the_result(self, db):
        """Proves the filter is evaluated per query rather than cached. If
        ric_current_user_id() were declared DETERMINISTIC, the optimiser could
        reuse the first value it saw — which would be a security bug."""
        with db.cursor() as cur:
            user_a, report_a = make_user_with_report(cur, "VIEWSWAPA")
            user_b, report_b = make_user_with_report(cur, "VIEWSWAPB")

            cur.execute("SET @ric_user_id = %s", (user_a,))
            cur.execute("SELECT report_id FROM v_user_reports")
            first = {r[0] for r in cur.fetchall()}

            cur.execute("SET @ric_user_id = %s", (user_b,))
            cur.execute("SELECT report_id FROM v_user_reports")
            second = {r[0] for r in cur.fetchall()}

        assert report_a in first and report_a not in second
        assert report_b in second and report_b not in first

    def test_unset_variable_yields_zero_rows_not_every_row(self, db):
        """FAILS SAFE. With @ric_user_id unset the function returns NULL,
        `s.user_id = NULL` is NULL, and the view yields nothing.

        This is the whole argument for putting the filter inside the view: a
        forgotten assignment produces an empty page, which is visible and
        harmless. The rejected design (view exposes user_id, application adds
        WHERE) leaks every user's reports on exactly the same mistake.
        """
        with db.cursor() as cur:
            make_user_with_report(cur, "VIEWUNSET")
            cur.execute("SET @ric_user_id = NULL")
            cur.execute("SELECT COUNT(*) FROM v_user_reports")
            assert cur.fetchone()[0] == 0

    def test_nonexistent_user_id_yields_zero_rows(self, db):
        with db.cursor() as cur:
            make_user_with_report(cur, "VIEWNOUSER")
            cur.execute("SET @ric_user_id = 999999999")
            cur.execute("SELECT COUNT(*) FROM v_user_reports")
            assert cur.fetchone()[0] == 0

    def test_anonymous_submissions_are_not_visible_to_any_user(self, db):
        """A submission with user_id NULL belongs to nobody, so no logged-in user
        should see it through this view."""
        with db.cursor() as cur:
            user_a, _ = make_user_with_report(cur, "VIEWANONA")
            cur.execute(
                "INSERT INTO submission (public_id, user_id, source_kind) "
                "VALUES ('VIEWANONSUB0000000000000A', NULL, 'paste_text')"
            )
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, 'VIEWANONRPT0000000000000A')", (cur.lastrowid,)
            )
            anon_report = cur.lastrowid

            cur.execute("SET @ric_user_id = %s", (user_a,))
            cur.execute("SELECT report_id FROM v_user_reports")
            visible = {r[0] for r in cur.fetchall()}

        assert anon_report not in visible

    def test_view_exposes_the_fields_the_report_list_needs(self, db):
        with db.cursor() as cur:
            user_a, report_a = make_user_with_report(cur, "VIEWFIELDS",
                                                     score=45, band="HIGH")
            cur.execute("SET @ric_user_id = %s", (user_a,))
            cur.execute(
                "SELECT summary_risk_score, risk_band, submission_status, "
                "       reference_count, method_version "
                "FROM v_user_reports WHERE report_id = %s", (report_a,)
            )
            score, band, status, ref_count, method = cur.fetchone()

        assert int(score) == 45
        assert band == "HIGH"
        assert status == "QUEUED"
        assert ref_count == 3
        assert method == "v1"


# ===========================================================================
# v_report_summary
# ===========================================================================

class TestReportSummary:
    def test_counts_each_verdict(self, db):
        """One query powers the report header instead of one per verdict chip."""
        with db.cursor() as cur:
            _, report_id = make_user_with_report(cur, "VIEWSUMM")
            verdicts = (
                ["RETRACTED"] * 2 + ["CONCERN"] * 1 + ["VENUE_FLAG"] * 3
                + ["CHAIN_RISK"] * 1 + ["CLEAN"] * 5 + ["UNVERIFIABLE"] * 4
                + ["NOT_APPLICABLE"] * 2
            )
            for seq, verdict in enumerate(verdicts, start=1):
                add_item(cur, report_id, seq, verdict)

            cur.execute(
                "SELECT total_items, n_retracted, n_concern, n_venue_flag, "
                "       n_chain_risk, n_clean, n_unverifiable, n_not_applicable "
                "FROM v_report_summary WHERE report_id = %s", (report_id,)
            )
            row = cur.fetchone()

        assert row == (18, 2, 1, 3, 1, 5, 4, 2)

    def test_reports_worst_item_risk(self, db):
        with db.cursor() as cur:
            _, report_id = make_user_with_report(cur, "VIEWWORST")
            add_item(cur, report_id, 1, "CLEAN")
            add_item(cur, report_id, 2, "UNVERIFIABLE")
            cur.execute(
                "UPDATE report_item SET risk_score = 45 "
                "WHERE report_id = %s AND item_seq = 2", (report_id,)
            )
            cur.execute(
                "SELECT worst_item_risk FROM v_report_summary WHERE report_id = %s",
                (report_id,),
            )
            assert int(cur.fetchone()[0]) == 45

    def test_coverage_is_reported_separately_from_verdict(self, db):
        """41% of real works have zero reference data (data-inspection §10.1), so
        'no risky citations found' and 'we hold no citation data' must be
        distinguishable in the report header."""
        with db.cursor() as cur:
            _, report_id = make_user_with_report(cur, "VIEWCOVER")
            add_item(cur, report_id, 1, "CLEAN", refs_available=True)
            add_item(cur, report_id, 2, "CLEAN", refs_available=True)
            add_item(cur, report_id, 3, "CLEAN", refs_available=False)

            cur.execute(
                "SELECT total_items, n_with_refs_data FROM v_report_summary "
                "WHERE report_id = %s", (report_id,)
            )
            total, with_data = cur.fetchone()

        assert total == 3
        assert with_data == 2

    def test_report_with_no_items_still_appears(self, db):
        """LEFT JOIN, not INNER: a report whose generation failed before inserting
        items must still be visible rather than vanishing from the summary."""
        with db.cursor() as cur:
            _, report_id = make_user_with_report(cur, "VIEWEMPTY")
            cur.execute(
                "SELECT total_items, n_retracted FROM v_report_summary "
                "WHERE report_id = %s", (report_id,)
            )
            row = cur.fetchone()
        assert row == (0, 0)

    def test_carries_the_freshness_and_depth_metadata(self, db):
        with db.cursor() as cur:
            _, report_id = make_user_with_report(cur, "VIEWMETA")
            cur.execute(
                "UPDATE integrity_report SET rw_data_asof = '2026-10-01 00:00:00', "
                "nodes_visited = 42, max_depth_used = 3 WHERE report_id = %s",
                (report_id,),
            )
            cur.execute(
                "SELECT rw_data_asof, nodes_visited, max_depth_used "
                "FROM v_report_summary WHERE report_id = %s", (report_id,)
            )
            asof, nodes, depth = cur.fetchone()
        assert asof is not None
        assert nodes == 42
        assert depth == 3


# ===========================================================================
# v_venue_risk
# ===========================================================================

class TestVenueRisk:
    def test_counts_papers_and_retractions_per_venue(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO venue (name) VALUES ('Venue Risk Test A')")
            venue_id = cur.lastrowid
            for i, retracted in enumerate([True, True, False, False, False]):
                cur.execute(
                    "INSERT INTO paper (title, venue_id, is_retracted) "
                    "VALUES (%s, %s, %s)", (f"VR paper {i}", venue_id, retracted)
                )

            cur.execute(
                "SELECT papers_held, papers_retracted FROM v_venue_risk "
                "WHERE venue_id = %s", (venue_id,)
            )
            held, retracted_count = cur.fetchone()

        assert held == 5
        assert retracted_count == 2

    def test_pivots_list_status_into_columns(self, db):
        """status depends on the COMBINATION of venue and list (docs/05 §3.2), so
        it is stored one row per pair and pivoted here for display."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO venue (name) VALUES ('Venue Risk Test B')")
            venue_id = cur.lastrowid
            cur.executemany(
                "INSERT INTO venue_listing (venue_id, list_name, status) "
                "VALUES (%s, %s, %s)",
                [
                    (venue_id, "UGC_CARE", "LISTED"),
                    (venue_id, "DOAJ", "NOT_LISTED"),
                    (venue_id, "SCOPUS", "DELISTED"),
                ],
            )
            cur.execute(
                "SELECT ugc_care_status, doaj_status, scopus_status "
                "FROM v_venue_risk WHERE venue_id = %s", (venue_id,)
            )
            row = cur.fetchone()

        assert row == ("LISTED", "NOT_LISTED", "DELISTED")

    def test_venue_with_no_papers_still_appears(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO venue (name) VALUES ('Venue Risk Empty')")
            venue_id = cur.lastrowid
            cur.execute(
                "SELECT papers_held, papers_retracted FROM v_venue_risk "
                "WHERE venue_id = %s", (venue_id,)
            )
            assert cur.fetchone() == (0, 0)

    def test_missing_list_status_is_null_not_a_guess(self, db):
        """A venue we have never checked against DOAJ must read NULL, not
        'NOT_LISTED'. Absence of data is not evidence of absence — the same
        principle as UNVERIFIABLE never becoming CLEAN."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO venue (name) VALUES ('Venue Risk Unchecked')")
            venue_id = cur.lastrowid
            cur.execute(
                "INSERT INTO venue_listing (venue_id, list_name, status) "
                "VALUES (%s, 'UGC_CARE', 'LISTED')", (venue_id,)
            )
            cur.execute(
                "SELECT ugc_care_status, doaj_status FROM v_venue_risk "
                "WHERE venue_id = %s", (venue_id,)
            )
            ugc, doaj = cur.fetchone()

        assert ugc == "LISTED"
        assert doaj is None, "an unchecked list must be NULL, never a default status"

    def test_view_computes_no_risk_label_or_ranking(self, db):
        """DECISIONS.md G4 forbids publishing venue rankings and G1 forbids the
        words 'predatory', 'fraudulent' or 'misconduct' as our own claim. This view
        therefore exposes only counts and list membership — facts traceable to a
        source — and deliberately derives no score, label or rank.
        """
        with db.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'v_venue_risk'"
            )
            columns = {r[0].lower() for r in cur.fetchall()}

        forbidden = {
            "risk_score", "risk_band", "risk_label", "rank", "venue_rank",
            "predatory", "quality_score", "grade",
        }
        assert not (columns & forbidden), (
            f"v_venue_risk must not expose a ranking or label: found "
            f"{sorted(columns & forbidden)}"
        )


# ===========================================================================
# ric_current_user_id — the function the view depends on
# ===========================================================================

class TestCurrentUserFunction:
    def test_returns_the_session_variable(self, db):
        with db.cursor() as cur:
            cur.execute("SET @ric_user_id = 4242")
            cur.execute("SELECT ric_current_user_id()")
            assert int(cur.fetchone()[0]) == 4242

    def test_returns_null_when_unset(self, db):
        with db.cursor() as cur:
            cur.execute("SET @ric_user_id = NULL")
            cur.execute("SELECT ric_current_user_id()")
            assert cur.fetchone()[0] is None

    def test_is_declared_not_deterministic(self, db):
        """DETERMINISTIC would let the optimiser cache the first value it saw,
        allowing one user's id to be reused for another user's query — a security
        bug, not a performance detail."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT IS_DETERMINISTIC FROM information_schema.ROUTINES "
                "WHERE ROUTINE_SCHEMA = DATABASE() "
                "AND ROUTINE_NAME = 'ric_current_user_id'"
            )
            assert cur.fetchone()[0] == "NO"
