"""Tests for the Retraction Watch ingest.

Split in two halves:

  * Parser tests are pure and always run. They encode the quirks measured in
    docs/design/data-inspection.md §2, §3, §7 — the US date format, the two
    spellings of "no PubMed ID", the semicolon convention, the exact four
    RetractionNature values.

  * Repository tests need a live MySQL and run inside a rolled-back transaction.
    The important one is the Reinstatement case: a paper whose latest notice is a
    Reinstatement must NOT be reported as retracted.
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.repositories import retraction_repo as repo  # noqa: E402
from scripts.ingest_retraction_watch import (  # noqa: E402
    Stats,
    parse_date,
    parse_pubmed_id,
    parse_row,
    split_multivalued,
)


# ===========================================================================
# Parser — pure, no database
# ===========================================================================

class TestParseDate:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("2/9/2024 0:00", date(2024, 2, 9)),
            ("12/1/2020 0:00", date(2020, 12, 1)),
            ("6/25/2026 0:00", date(2026, 6, 25)),
            ("1/28/2025 0:00", date(2025, 1, 28)),
        ],
    )
    def test_upstream_format_is_parsed(self, raw, expected):
        """Format is M/D/YYYY H:MM — US month-first, unpadded (data-inspection §7)."""
        assert parse_date(raw) == expected

    def test_month_first_not_day_first(self):
        """2/9/2024 is 9 February, not 2 September. Getting this backwards would
        silently shift thousands of retraction dates."""
        assert parse_date("2/9/2024 0:00") == date(2024, 2, 9)

    def test_date_without_time_component(self):
        assert parse_date("3/15/2023") == date(2023, 3, 15)

    @pytest.mark.parametrize("raw", ["", "   ", None, "not a date", "13/45/2024 0:00"])
    def test_blank_or_malformed_returns_none(self, raw):
        """7,028 rows carry 'Date of Article and/or Notice Unknown' — a missing
        date is expected data, not an error."""
        assert parse_date(raw) is None


class TestParsePubmedId:
    @pytest.mark.parametrize("raw", ["0", "", "   ", None])
    def test_zero_and_blank_both_mean_absent(self, raw):
        """Upstream uses blank OR the literal 0 for 'no PubMed ID'."""
        assert parse_pubmed_id(raw) is None

    def test_real_id_is_kept(self):
        assert parse_pubmed_id("34567890") == "34567890"

    def test_oversized_id_is_truncated_to_column_width(self):
        assert len(parse_pubmed_id("1" * 40)) == 16


class TestSplitMultivalued:
    def test_semicolon_separated_list(self):
        raw = "Investigation by Journal/Publisher;Paper Mill;Rogue Editor;"
        assert split_multivalued(raw) == [
            "Investigation by Journal/Publisher", "Paper Mill", "Rogue Editor",
        ]

    def test_trailing_semicolon_produces_no_empty_entry(self):
        assert split_multivalued("A;B;") == ["A", "B"]

    def test_whitespace_around_values_is_stripped(self):
        assert split_multivalued(" A ; B ") == ["A", "B"]

    @pytest.mark.parametrize("raw", ["", "   ", None, ";", ";;;"])
    def test_blank_inputs_produce_empty_list(self, raw):
        assert split_multivalued(raw) == []

    def test_single_value_with_no_separator(self):
        assert split_multivalued("Paper Mill") == ["Paper Mill"]


class TestParseRow:
    def _row(self, **overrides) -> dict:
        base = {
            "Record ID": "73487",
            "Title": "A paper about things",
            "RetractionNature": "Retraction",
            "OriginalPaperDOI": "10.1016/j.micpro.2020.103534",
            "OriginalPaperPubMedID": "0",
            "OriginalPaperDate": "12/1/2020 0:00",
            "RetractionDate": "2/9/2024 0:00",
            "RetractionDOI": "10.1016/j.micpro.2024.105019",
            "RetractionPubMedID": "0",
            "ArticleType": "Research Article;",
            "Reason": "Paper Mill;Compromised Peer Review;",
            "Paywalled": "No",
            "Notes": "See also: https://pubpeer.com/x",
        }
        base.update(overrides)
        return base

    def test_happy_path(self):
        stats = Stats()
        row = parse_row(self._row(), stats)
        assert row is not None
        assert row.rw_record_id == "73487"
        assert row.nature == "Retraction"
        assert row.original_doi == "10.1016/j.micpro.2020.103534"
        assert row.original_year == 2020
        assert row.retraction_date == date(2024, 2, 9)
        assert row.article_type == "Research Article"
        assert row.reasons == ["Paper Mill", "Compromised Peer Review"]
        assert row.paywalled == "No"

    def test_doi_is_normalised_on_the_way_in(self):
        """Every DOI passes through normalise_doi (docs/15 §A1)."""
        stats = Stats()
        row = parse_row(self._row(OriginalPaperDOI="  HTTPS://DOI.ORG/10.1234/ABC.  "), stats)
        assert row.original_doi == "10.1234/abc"

    @pytest.mark.parametrize("marker", ["", "unavailable", "Unavailable"])
    def test_the_three_missing_doi_spellings_become_none(self, marker):
        """All three appear in the corpus (data-inspection §3)."""
        stats = Stats()
        row = parse_row(self._row(OriginalPaperDOI=marker), stats)
        assert row.original_doi is None

    @pytest.mark.parametrize(
        "nature",
        ["Retraction", "Correction", "Expression of concern", "Reinstatement"],
    )
    def test_all_four_observed_natures_are_accepted(self, nature):
        stats = Stats()
        assert parse_row(self._row(RetractionNature=nature), stats) is not None

    def test_unknown_nature_is_recorded_not_guessed(self):
        """An unexpected value means the upstream vocabulary changed and the ENUM
        needs a migration. Silently coercing it would hide that."""
        stats = Stats()
        assert parse_row(self._row(RetractionNature="Withdrawn"), stats) is None
        assert stats.unknown_natures == {"Withdrawn": 1}
        assert stats.skipped_malformed == 1

    def test_blank_nature_is_recorded(self):
        stats = Stats()
        assert parse_row(self._row(RetractionNature=""), stats) is None
        assert "(blank)" in stats.unknown_natures

    def test_row_without_record_id_is_rejected(self):
        """rw_record_id is the idempotency anchor; a row without one cannot be
        safely re-ingested."""
        stats = Stats()
        assert parse_row(self._row(**{"Record ID": ""}), stats) is None
        assert stats.skipped_malformed == 1

    def test_blank_title_gets_a_placeholder(self):
        """paper.title is NOT NULL, so a blank needs a sentinel rather than a crash."""
        stats = Stats()
        row = parse_row(self._row(Title=""), stats)
        assert row is not None
        assert row.title == "[no title recorded]"

    def test_overlong_title_is_truncated_to_column_width(self):
        stats = Stats()
        row = parse_row(self._row(Title="x" * 5000), stats)
        assert len(row.title) == 1000

    def test_only_the_first_article_type_is_kept(self):
        """ArticleType is semicolon-joined; the first value is the primary type."""
        stats = Stats()
        row = parse_row(self._row(ArticleType="Book Chapter/Reference Work;Review Article;"), stats)
        assert row.article_type == "Book Chapter/Reference Work"

    def test_invalid_paywalled_falls_back_to_unknown(self):
        stats = Stats()
        row = parse_row(self._row(Paywalled="maybe"), stats)
        assert row.paywalled == "Unknown"

    def test_many_reasons_are_all_captured(self):
        """The corpus reaches 17 reasons on a single row (data-inspection §4)."""
        stats = Stats()
        reasons = ";".join(f"Reason {i}" for i in range(17))
        row = parse_row(self._row(Reason=reasons), stats)
        assert len(row.reasons) == 17


# ===========================================================================
# Repository — needs a live MySQL, runs inside a rolled-back transaction
# ===========================================================================

class TestReasonVocabulary:
    def test_upsert_returns_ids_for_every_reason(self, db):
        reasons = ["Paper Mill", "Rogue Editor", "Compromised Peer Review"]
        mapping = repo.upsert_reason_vocabulary(db, reasons)
        assert set(mapping) == set(reasons)
        assert all(isinstance(v, int) for v in mapping.values())

    def test_upsert_is_idempotent(self, db):
        first = repo.upsert_reason_vocabulary(db, ["Paper Mill"])
        second = repo.upsert_reason_vocabulary(db, ["Paper Mill"])
        assert first == second

    def test_blank_and_none_entries_are_ignored(self, db):
        mapping = repo.upsert_reason_vocabulary(db, ["Paper Mill", "", "   ", None])
        assert set(mapping) == {"Paper Mill"}


class TestRetractionIdempotency:
    def test_inserting_the_same_notice_twice_adds_one_row(self, db):
        """INSERT IGNORE plus uq_retraction_rw_record is what makes the daily
        re-import a no-op rather than a duplicate or a crash."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Idem paper')")
            paper_id = cur.lastrowid

        row = (paper_id, "IDEM-TEST-1", "Retraction", date(2024, 1, 1),
               "10.1234/notice", None, "No", None, "retraction_watch")

        repo.insert_retractions(db, [row])
        repo.insert_retractions(db, [row])

        with db.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM retraction WHERE rw_record_id = 'IDEM-TEST-1'"
            )
            assert cur.fetchone()[0] == 1

    def test_existing_record_ids_are_reported(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Existing paper')")
            paper_id = cur.lastrowid
        repo.insert_retractions(db, [(
            paper_id, "EXISTING-TEST-1", "Retraction", date(2024, 1, 1),
            None, None, "No", None, "retraction_watch",
        )])
        assert "EXISTING-TEST-1" in repo.existing_rw_record_ids(db)


class TestReinstatementHandling:
    """The case most tools get wrong, and the reason this logic exists.

    162 Reinstatement rows are present in the real corpus
    (docs/design/data-inspection.md §2). A paper whose retraction was itself
    withdrawn must stop being reported as retracted, or we produce a false
    positive that no amount of careful UI copy can excuse.
    """

    def _paper_with_notices(self, db, notices) -> int:
        """notices: [(nature, date)] applied in order."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Reinstatement case')")
            paper_id = cur.lastrowid
        rows = [
            (paper_id, f"REINST-{paper_id}-{i}", nature, when,
             None, None, "No", None, "retraction_watch")
            for i, (nature, when) in enumerate(notices)
        ]
        repo.insert_retractions(db, rows)
        return paper_id

    def _is_retracted(self, db, paper_id: int) -> bool:
        with db.cursor() as cur:
            cur.execute("SELECT is_retracted FROM paper WHERE paper_id = %s", (paper_id,))
            return bool(cur.fetchone()[0])

    def test_retraction_alone_flags_the_paper(self, db):
        paper_id = self._paper_with_notices(db, [("Retraction", date(2024, 1, 1))])
        repo.recompute_is_retracted(db)
        assert self._is_retracted(db, paper_id) is True

    def test_expression_of_concern_flags_the_paper(self, db):
        paper_id = self._paper_with_notices(
            db, [("Expression of concern", date(2024, 1, 1))]
        )
        repo.recompute_is_retracted(db)
        assert self._is_retracted(db, paper_id) is True

    def test_correction_does_not_flag_the_paper(self, db):
        """A correction is a normal part of the research process, not a retraction."""
        paper_id = self._paper_with_notices(db, [("Correction", date(2024, 1, 1))])
        repo.recompute_is_retracted(db)
        assert self._is_retracted(db, paper_id) is False

    def test_later_reinstatement_unflags_a_retracted_paper(self, db):
        """THE case: retracted in 2023, reinstated in 2024 -> not retracted now."""
        paper_id = self._paper_with_notices(db, [
            ("Retraction", date(2023, 1, 1)),
            ("Reinstatement", date(2024, 1, 1)),
        ])
        repo.recompute_is_retracted(db)
        assert self._is_retracted(db, paper_id) is False, (
            "a reinstated paper must not be reported as retracted"
        )

    def test_retraction_after_a_reinstatement_reflags_the_paper(self, db):
        """Reinstated in 2023, retracted again in 2024 -> retracted. The latest
        notice wins, not merely the presence of a Reinstatement row."""
        paper_id = self._paper_with_notices(db, [
            ("Reinstatement", date(2023, 1, 1)),
            ("Retraction", date(2024, 1, 1)),
        ])
        repo.recompute_is_retracted(db)
        assert self._is_retracted(db, paper_id) is True

    def test_naive_any_retraction_exists_logic_would_fail_this(self, db):
        """Regression guard with teeth.

        If someone ever replaces recompute_is_retracted with
        `is_retracted = EXISTS(SELECT 1 FROM retraction WHERE paper_id = ...)`,
        this test is the one that catches it.
        """
        paper_id = self._paper_with_notices(db, [
            ("Retraction", date(2020, 5, 1)),
            ("Expression of concern", date(2021, 6, 1)),
            ("Reinstatement", date(2024, 12, 1)),
        ])
        repo.recompute_is_retracted(db)

        with db.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM retraction WHERE paper_id = %s", (paper_id,)
            )
            assert cur.fetchone()[0] == 3, "all three notices should be stored"

        assert self._is_retracted(db, paper_id) is False


class TestIngestRunBookkeeping:
    def test_run_lifecycle_is_recorded(self, db):
        """docs/04 §8 requires surfacing last-successful-RW-pull; without this
        table integrity_report.rw_data_asof has no source."""
        from datetime import datetime

        run_id = repo.start_ingest_run(db, "test_job", datetime(2026, 10, 1))
        repo.finish_ingest_run(
            db, run_id, "SUCCESS",
            rows_read=100, rows_inserted=90, rows_skipped=10,
            detail="test run",
        )
        with db.cursor() as cur:
            cur.execute(
                "SELECT outcome, rows_read, rows_inserted, rows_skipped, detail "
                "FROM ingest_run WHERE run_id = %s", (run_id,)
            )
            row = cur.fetchone()
        assert row == ("SUCCESS", 100, 90, 10, "test run")

    def test_latest_successful_run_ignores_failures(self, db):
        from datetime import datetime

        failed = repo.start_ingest_run(db, "picky_job", datetime(2026, 1, 1))
        repo.finish_ingest_run(db, failed, "FAILED", detail="boom")
        good = repo.start_ingest_run(db, "picky_job", datetime(2026, 2, 1))
        repo.finish_ingest_run(db, good, "SUCCESS", rows_inserted=5)

        result = repo.latest_successful_run(db, "picky_job")
        assert result is not None
        assert result[0] == good


class TestCountRowsAllowlist:
    def test_allowlisted_table_is_counted(self, db):
        assert isinstance(repo.count_rows(db, "paper"), int)

    @pytest.mark.parametrize(
        "evil",
        [
            "paper; DROP TABLE paper",
            "information_schema.TABLES",
            "`paper`",
            "nonexistent_table",
            "paper WHERE 1=1",
        ],
    )
    def test_non_allowlisted_table_is_rejected(self, db, evil):
        """Table names cannot be bound parameters in MySQL, so an allowlist is the
        only safe way to make this generic — same principle as the NL->SQL module
        in docs/05 §10."""
        with pytest.raises(ValueError, match="allowlist"):
            repo.count_rows(db, evil)


class TestWaterfallFirstStage:
    def test_find_retractions_by_doi_returns_notices_newest_first(self, db):
        """Our own mirror is the system of record, consulted before any external
        API (DECISIONS.md A7)."""
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO paper (doi, title) VALUES ('10.9999/waterfall', 'W')"
            )
            paper_id = cur.lastrowid
        repo.insert_retractions(db, [
            (paper_id, "WF-1", "Retraction", date(2022, 1, 1),
             None, None, "No", None, "retraction_watch"),
            (paper_id, "WF-2", "Reinstatement", date(2024, 1, 1),
             None, None, "No", None, "retraction_watch"),
        ])
        notices = repo.find_retractions_by_doi(db, "10.9999/waterfall")
        assert len(notices) == 2
        assert notices[0]["nature"] == "Reinstatement"
        assert notices[1]["nature"] == "Retraction"

    def test_reasons_are_joined_onto_each_notice(self, db):
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO paper (doi, title) VALUES ('10.9999/reasons', 'R')"
            )
            paper_id = cur.lastrowid
        repo.insert_retractions(db, [(
            paper_id, "WF-REASONS", "Retraction", date(2024, 1, 1),
            None, None, "No", None, "retraction_watch",
        )])
        reason_ids = repo.upsert_reason_vocabulary(db, ["Paper Mill", "Rogue Editor"])
        retraction_id = repo.map_rw_record_ids_to_retraction_ids(
            db, ["WF-REASONS"]
        )["WF-REASONS"]
        repo.link_retraction_reasons(
            db, [(retraction_id, rid) for rid in reason_ids.values()]
        )

        notices = repo.find_retractions_by_doi(db, "10.9999/reasons")
        assert len(notices) == 1
        assert "Paper Mill" in notices[0]["reasons"]
        assert "Rogue Editor" in notices[0]["reasons"]

    def test_unknown_doi_returns_empty_list(self, db):
        assert repo.find_retractions_by_doi(db, "10.0000/nonexistent") == []
