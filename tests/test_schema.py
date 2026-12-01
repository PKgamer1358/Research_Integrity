"""Integration tests for migrations/001_init.sql.

These assert the schema's *behaviour*, not its text. A test that reads the DDL
file proves nothing; a test that inserts a self-citation and watches MySQL reject
it proves the constraint is live.

Each test runs inside a transaction that is rolled back, so the database is left
exactly as it was found.

Requires `docker compose up -d`. Skips cleanly when MySQL is unreachable.
"""

from __future__ import annotations

import pymysql
import pytest


EXPECTED_TABLES = {
    # venue cluster
    "venue", "journal", "conference", "venue_listing",
    # paper + graph
    "paper", "citation",
    # author cluster
    "author", "authorship", "institution", "affiliation",
    # retraction cluster (incl. the 1NF fix)
    "reason_vocabulary", "retraction", "retraction_reason",
    # user / submission / report
    "app_user", "submission", "integrity_report", "report_item",
    # support
    "audit_log", "ingest_run", "schema_migrations",
}


# ---------------------------------------------------------------------------
# Structure
# ---------------------------------------------------------------------------

class TestTablesExist:
    def test_every_expected_table_was_created(self, db):
        with db.cursor() as cur:
            cur.execute(
                "SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE()"
            )
            actual = {row[0] for row in cur.fetchall()}
        missing = EXPECTED_TABLES - actual
        assert not missing, f"missing tables: {sorted(missing)}"

    def test_every_table_is_innodb(self, db):
        """InnoDB is required: MyISAM supports neither FKs nor transactions."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT TABLE_NAME, ENGINE FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND ENGINE <> 'InnoDB'"
            )
            wrong = cur.fetchall()
        assert not wrong, f"non-InnoDB tables: {wrong}"

    def test_every_table_is_utf8mb4(self, db):
        """utf8 (3-byte) would silently truncate CJK and astral-plane codepoints."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT TABLE_NAME, TABLE_COLLATION FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_COLLATION NOT LIKE 'utf8mb4%'"
            )
            wrong = cur.fetchall()
        assert not wrong, f"tables not using utf8mb4: {wrong}"


class TestIndexes:
    def test_fulltext_index_on_paper_title_exists(self, db):
        """Title matching without this is a full table scan (docs/05 §5)."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT INDEX_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'paper' "
                "AND INDEX_TYPE = 'FULLTEXT'"
            )
            names = {row[0] for row in cur.fetchall()}
        assert "ft_paper_title" in names

    def test_reverse_traversal_index_on_citation_exists(self, db):
        """idx_citation_cited serves 'who cites this retracted paper' (docs/05 §5)."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT INDEX_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'citation'"
            )
            names = {row[0] for row in cur.fetchall()}
        assert "idx_citation_cited" in names

    def test_citation_primary_key_is_the_composite_pair(self, db):
        """Forward traversal — the recursive CTE's main access path."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'citation' "
                "AND INDEX_NAME = 'PRIMARY' ORDER BY SEQ_IN_INDEX"
            )
            cols = [row[0] for row in cur.fetchall()]
        assert cols == ["citing_paper_id", "cited_paper_id"]


class TestVerdictEnum:
    def test_verdict_has_seven_states_including_not_applicable(self, db):
        """DECISIONS.md A2 specifies 7 states; docs/05 §4's DDL sketch showed 6.

        DECISIONS.md declares itself the single source of truth, so 7 wins.
        NOT_APPLICABLE is justified by real data: the RW corpus holds 586 Book
        Chapter rows and 141 Guideline rows which must not be scored on the same
        axis as research articles (data-inspection.md §5).
        """
        with db.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'report_item' "
                "AND COLUMN_NAME = 'verdict'"
            )
            column_type = cur.fetchone()[0]

        for state in (
            "RETRACTED", "CONCERN", "VENUE_FLAG", "CHAIN_RISK",
            "CLEAN", "UNVERIFIABLE", "NOT_APPLICABLE",
        ):
            assert state in column_type, f"{state} missing from verdict enum"

    def test_retraction_nature_has_exactly_the_four_observed_values(self, db):
        """Inspection proved the corpus uses exactly these four (data-inspection §2)."""
        with db.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'retraction' "
                "AND COLUMN_NAME = 'nature'"
            )
            column_type = cur.fetchone()[0]
        for nature in ("Retraction", "Correction", "Expression of concern", "Reinstatement"):
            assert nature in column_type


# ---------------------------------------------------------------------------
# Constraints — behaviour, not declaration
# ---------------------------------------------------------------------------

class TestCitationConstraints:
    def test_self_citation_is_rejected(self, db):
        """chk_no_self_cite: a self-loop would make the recursive CTE spin to the
        depth bound, inflating every count on the way."""
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO paper (title) VALUES ('Self-citing paper')"
            )
            paper_id = cur.lastrowid

            with pytest.raises(pymysql.err.OperationalError) as exc:
                cur.execute(
                    "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
                    "VALUES (%s, %s, 'openalex')",
                    (paper_id, paper_id),
                )
        assert "chk_no_self_cite" in str(exc.value)

    def test_citation_to_nonexistent_paper_is_rejected(self, db):
        """FK integrity: a citation edge must point at a real paper."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Citing paper')")
            citing = cur.lastrowid
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
                    "VALUES (%s, %s, 'openalex')",
                    (citing, 999_999_999),
                )

    def test_duplicate_citation_edge_is_rejected(self, db):
        """Composite PK makes repeated ingest of the same edge idempotent."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('A')")
            a = cur.lastrowid
            cur.execute("INSERT INTO paper (title) VALUES ('B')")
            b = cur.lastrowid
            cur.execute(
                "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
                "VALUES (%s, %s, 'openalex')", (a, b),
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
                    "VALUES (%s, %s, 'crossref')", (a, b),
                )


class TestPaperDoiUniqueness:
    def test_duplicate_doi_is_rejected(self, db):
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO paper (doi, title) VALUES ('10.1234/unique', 'First')"
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO paper (doi, title) VALUES ('10.1234/unique', 'Second')"
                )

    def test_multiple_null_dois_are_allowed(self, db):
        """8.17% of RW records legitimately have no DOI (data-inspection §3).

        MySQL treats NULLs as distinct in a UNIQUE index, which is exactly the
        behaviour needed: unique when present, absent otherwise.
        """
        with db.cursor() as cur:
            for i in range(5):
                cur.execute(
                    "INSERT INTO paper (doi, title) VALUES (NULL, %s)",
                    (f"DOI-less paper {i}",),
                )
            cur.execute("SELECT COUNT(*) FROM paper WHERE doi IS NULL")
            assert cur.fetchone()[0] >= 5


class TestWeakEntity:
    def _make_report(self, cur) -> int:
        cur.execute(
            "INSERT INTO app_user (public_id, email, password_hash) "
            "VALUES ('01JTESTUSER0000000000000A', 'weak@example.test', 'x')"
        )
        user_id = cur.lastrowid
        cur.execute(
            "INSERT INTO submission (public_id, user_id, source_kind) "
            "VALUES ('01JTESTSUBM0000000000000A', %s, 'paste_text')",
            (user_id,),
        )
        submission_id = cur.lastrowid
        cur.execute(
            "INSERT INTO integrity_report (submission_id, public_id) "
            "VALUES (%s, '01JTESTREPT0000000000000A')",
            (submission_id,),
        )
        return cur.lastrowid

    def test_report_item_cascades_on_report_delete(self, db):
        """Textbook weak entity: existence-dependent on its owner."""
        with db.cursor() as cur:
            report_id = self._make_report(cur)
            for seq in (1, 2, 3):
                cur.execute(
                    "INSERT INTO report_item "
                    "(report_id, item_seq, raw_reference, verdict) "
                    "VALUES (%s, %s, %s, 'UNVERIFIABLE')",
                    (report_id, seq, f"Reference {seq}"),
                )
            cur.execute(
                "SELECT COUNT(*) FROM report_item WHERE report_id = %s", (report_id,)
            )
            assert cur.fetchone()[0] == 3

            cur.execute("DELETE FROM integrity_report WHERE report_id = %s", (report_id,))
            cur.execute(
                "SELECT COUNT(*) FROM report_item WHERE report_id = %s", (report_id,)
            )
            assert cur.fetchone()[0] == 0, "weak entity did not cascade"

    def test_item_seq_alone_is_not_unique_across_reports(self, db):
        """item_seq is a PARTIAL key — item 1 is meaningless without its report."""
        with db.cursor() as cur:
            first = self._make_report(cur)
            cur.execute(
                "INSERT INTO submission (public_id, source_kind) "
                "VALUES ('01JTESTSUBM0000000000000B', 'paste_text')"
            )
            second_submission = cur.lastrowid
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, '01JTESTREPT0000000000000B')",
                (second_submission,),
            )
            second = cur.lastrowid

            # UNVERIFIABLE, not CLEAN: trg_before_insert_report_item (migration
            # 002) rejects a CLEAN verdict without sufficient match_confidence.
            # This test is about the weak entity's key, so the verdict is
            # incidental — use one that needs no confidence.
            for report_id in (first, second):
                cur.execute(
                    "INSERT INTO report_item "
                    "(report_id, item_seq, raw_reference, verdict) "
                    "VALUES (%s, 1, 'ref', 'UNVERIFIABLE')",
                    (report_id,),
                )
            cur.execute(
                "SELECT COUNT(*) FROM report_item WHERE item_seq = 1 "
                "AND report_id IN (%s, %s)", (first, second),
            )
            assert cur.fetchone()[0] == 2

    def test_duplicate_item_seq_within_one_report_is_rejected(self, db):
        with db.cursor() as cur:
            report_id = self._make_report(cur)
            # UNVERIFIABLE rather than CLEAN — see the note in the test above.
            cur.execute(
                "INSERT INTO report_item (report_id, item_seq, raw_reference, verdict) "
                "VALUES (%s, 1, 'ref', 'UNVERIFIABLE')", (report_id,),
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO report_item (report_id, item_seq, raw_reference, verdict) "
                    "VALUES (%s, 1, 'other ref', 'RETRACTED')", (report_id,),
                )


class TestEerSpecialisation:
    def test_journal_subtype_shares_the_venue_primary_key(self, db):
        """venue_id is simultaneously PK and FK — that is what makes it a
        specialisation rather than an ordinary 1:N relationship."""
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO venue (name, venue_kind) VALUES ('Test Journal', 'journal')"
            )
            venue_id = cur.lastrowid
            cur.execute(
                "INSERT INTO journal (venue_id, print_issn) VALUES (%s, '1234-5678')",
                (venue_id,),
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO journal (venue_id, print_issn) VALUES (%s, '8765-4321')",
                    (venue_id,),
                )

    def test_subtype_cannot_exist_without_its_supertype(self, db):
        with db.cursor() as cur:
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute("INSERT INTO journal (venue_id) VALUES (999999999)")

    def test_deleting_venue_cascades_to_subtype(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO venue (name) VALUES ('Doomed Venue')")
            venue_id = cur.lastrowid
            cur.execute("INSERT INTO conference (venue_id, acronym) VALUES (%s, 'TST')",
                        (venue_id,))
            cur.execute("DELETE FROM venue WHERE venue_id = %s", (venue_id,))
            cur.execute("SELECT COUNT(*) FROM conference WHERE venue_id = %s", (venue_id,))
            assert cur.fetchone()[0] == 0


class TestRetractionIdempotency:
    def test_unique_key_prevents_duplicate_reingest(self, db):
        """uq_retraction is what makes the daily RW re-import idempotent — and
        therefore what stops trg_after_insert_retraction double-firing."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (doi, title) VALUES ('10.1234/retracted', 'R')")
            paper_id = cur.lastrowid
            cur.execute(
                "INSERT INTO retraction (paper_id, nature, notice_doi, source) "
                "VALUES (%s, 'Retraction', '10.1234/notice', 'retraction_watch')",
                (paper_id,),
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO retraction (paper_id, nature, notice_doi, source) "
                    "VALUES (%s, 'Retraction', '10.1234/notice', 'retraction_watch')",
                    (paper_id,),
                )

    def test_rw_record_id_is_unique(self, db):
        """Second idempotency key, for rows whose notice_doi is NULL.

        The record id is deliberately synthetic. An earlier version of this test
        used '73487', which is a REAL Retraction Watch record id — once the
        corpus was ingested the test's own first insert collided and the test
        failed for the wrong reason. Fixtures must not reuse production keys.
        """
        synthetic_id = "SCHEMA-TEST-UNIQ-1"
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('P1')")
            p1 = cur.lastrowid
            cur.execute("INSERT INTO paper (title) VALUES ('P2')")
            p2 = cur.lastrowid
            cur.execute(
                "INSERT INTO retraction (paper_id, rw_record_id, nature, source) "
                "VALUES (%s, %s, 'Retraction', 'retraction_watch')",
                (p1, synthetic_id),
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO retraction (paper_id, rw_record_id, nature, source) "
                    "VALUES (%s, %s, 'Retraction', 'retraction_watch')",
                    (p2, synthetic_id),
                )


class TestReasonNormalisation:
    def test_reason_is_a_junction_not_a_packed_string(self, db):
        """The 1NF fix: Reason holds up to 17 values from a 112-term vocabulary
        (data-inspection §4), so it cannot live in one column."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Multi-reason paper')")
            paper_id = cur.lastrowid
            cur.execute(
                "INSERT INTO retraction (paper_id, rw_record_id, nature, source) "
                "VALUES (%s, 'TEST-MULTI', 'Retraction', 'retraction_watch')",
                (paper_id,),
            )
            retraction_id = cur.lastrowid

            reasons = [
                "Investigation by Journal/Publisher",
                "Compromised Peer Review",
                "Paper Mill",
            ]
            for text in reasons:
                cur.execute(
                    "INSERT INTO reason_vocabulary (reason_text) VALUES (%s) "
                    "ON DUPLICATE KEY UPDATE reason_id = LAST_INSERT_ID(reason_id)",
                    (text,),
                )
                cur.execute(
                    "INSERT INTO retraction_reason (retraction_id, reason_id) "
                    "VALUES (%s, %s)", (retraction_id, cur.lastrowid),
                )

            cur.execute(
                "SELECT COUNT(*) FROM retraction_reason WHERE retraction_id = %s",
                (retraction_id,),
            )
            assert cur.fetchone()[0] == 3

    def test_same_reason_cannot_attach_twice(self, db):
        """Composite PK enforces what a semicolon string could not."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Dup reason paper')")
            paper_id = cur.lastrowid
            cur.execute(
                "INSERT INTO retraction (paper_id, rw_record_id, nature, source) "
                "VALUES (%s, 'TEST-DUP', 'Retraction', 'retraction_watch')", (paper_id,),
            )
            retraction_id = cur.lastrowid
            cur.execute(
                "INSERT INTO reason_vocabulary (reason_text) VALUES ('Paper Mill') "
                "ON DUPLICATE KEY UPDATE reason_id = LAST_INSERT_ID(reason_id)"
            )
            reason_id = cur.lastrowid
            cur.execute(
                "INSERT INTO retraction_reason (retraction_id, reason_id) VALUES (%s, %s)",
                (retraction_id, reason_id),
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO retraction_reason (retraction_id, reason_id) "
                    "VALUES (%s, %s)", (retraction_id, reason_id),
                )


class TestRangeConstraints:
    def test_confidence_above_one_is_rejected(self, db):
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO submission (public_id, source_kind) "
                "VALUES ('01JTESTSUBM0000000000000C', 'paste_text')"
            )
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, '01JTESTREPT0000000000000C')", (cur.lastrowid,),
            )
            report_id = cur.lastrowid
            with pytest.raises(pymysql.err.OperationalError) as exc:
                cur.execute(
                    "INSERT INTO report_item "
                    "(report_id, item_seq, raw_reference, verdict, match_confidence) "
                    "VALUES (%s, 1, 'ref', 'CLEAN', 1.500)", (report_id,),
                )
            assert "chk_item_confidence" in str(exc.value)

    def test_submission_depth_outside_one_to_three_is_rejected(self, db):
        with db.cursor() as cur:
            with pytest.raises(pymysql.err.OperationalError) as exc:
                cur.execute(
                    "INSERT INTO submission (public_id, source_kind, requested_depth) "
                    "VALUES ('01JTESTSUBM0000000000000D', 'paste_text', 7)"
                )
            assert "chk_submission_depth" in str(exc.value)

    def test_negative_author_order_is_rejected(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Ordered paper')")
            paper_id = cur.lastrowid
            cur.execute("INSERT INTO author (display_name) VALUES ('A Author')")
            author_id = cur.lastrowid
            with pytest.raises(pymysql.err.OperationalError) as exc:
                cur.execute(
                    "INSERT INTO authorship (paper_id, author_id, author_order) "
                    "VALUES (%s, %s, 0)", (paper_id, author_id),
                )
            assert "chk_author_order_positive" in str(exc.value)


class TestVenueListingNormalisation:
    def test_one_row_per_venue_and_list(self, db):
        """docs/05 §3.2: status depends on the COMBINATION of venue and list, which
        is why this is a table and not ugc_care_status/doaj_status columns."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO venue (name) VALUES ('Listed Journal')")
            venue_id = cur.lastrowid
            cur.execute(
                "INSERT INTO venue_listing (venue_id, list_name, status) "
                "VALUES (%s, 'UGC_CARE', 'LISTED')", (venue_id,),
            )
            cur.execute(
                "INSERT INTO venue_listing (venue_id, list_name, status) "
                "VALUES (%s, 'DOAJ', 'NOT_LISTED')", (venue_id,),
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cur.execute(
                    "INSERT INTO venue_listing (venue_id, list_name, status) "
                    "VALUES (%s, 'UGC_CARE', 'DELISTED')", (venue_id,),
                )
