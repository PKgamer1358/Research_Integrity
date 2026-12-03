"""Comprehensive tests for Historical UGC-CARE & DOAJ Journal Verification."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest

from app.clients.base import UpstreamError
from app.clients.doaj import (
    STATUS_LISTED,
    STATUS_NOT_LISTED,
    STATUS_UNKNOWN,
    DoajClient,
    normalise_issn,
)
from app.services.report_service import _build_journal_indexing
from app.services.ugc_care_pdf_extractor import _clean_ocr_issn, parse_coverage_period
from app.services.venue_service import (
    _match_venue_id,
    assess_ugc_suggestive_parameters,
    evaluate_historical_ugc_care,
    import_venue_list_records,
    import_venue_list_text,
    verify_venues_for_papers,
)


class TestJournalIdentificationAndIssn:
    def test_1_exact_print_issn_match(self):
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchone.return_value = (101,)
        conn.cursor.return_value.__enter__.return_value = cur

        vid = _match_venue_id(conn, title="Any Title", print_issn="2456-253X")
        assert vid == 101
        sql, params = cur.execute.call_args[0]
        assert "j.print_issn = %s" in sql
        assert "2456-253X" in params

    def test_2_exact_electronic_issn_match(self):
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchone.return_value = (202,)
        conn.cursor.return_value.__enter__.return_value = cur

        vid = _match_venue_id(conn, title="Any Title", electronic_issn="1336-9245")
        assert vid == 202
        sql, params = cur.execute.call_args[0]
        assert "j.electronic_issn = %s" in sql
        assert "1336-9245" in params

    def test_3_title_variation_matches_exact_normalised_only(self):
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchall.return_value = [(303, "Acta Germanica: German Studies in Africa", None)]
        conn.cursor.return_value.__enter__.return_value = cur

        # Case/punctuation variation matches
        assert _match_venue_id(conn, title="acta germanica german studies in africa") == 303
        # Partial/generic title does NOT match
        assert _match_venue_id(conn, title="German Studies") is None


class TestHistoricalUgcCareEvaluation:
    def test_4_historically_listed_during_publication_period(self):
        row = {
            "status": "LISTED",
            "coverage_start_date": date(2020, 4, 1),
            "coverage_end_date": date(2025, 2, 10),
            "coverage_raw": "From April 2020 to 10th February 2025",
        }
        res = evaluate_historical_ugc_care(
            row, pub_year=2023, identity_confirmed=True, snapshot_loaded=True,
        )
        assert res["status"] == "HISTORICALLY_LISTED"
        assert "discontinued" in (res["note"] or "").lower()
        assert "2023" in (res["pub_date_comparison"] or "")

    def test_5_listing_period_expired_before_publication(self):
        row = {
            "status": "LISTED",
            "coverage_start_date": date(2019, 6, 1),
            "coverage_end_date": date(2020, 7, 31),
            "coverage_raw": "From June 2019 to July 2020",
        }
        res = evaluate_historical_ugc_care(
            row, pub_year=2024, identity_confirmed=True, snapshot_loaded=True,
        )
        assert res["status"] == "LISTING_PERIOD_EXPIRED"
        assert "expired" in (res["note"] or "").lower()

    def test_6_journal_absent_from_final_list_never_predatory(self):
        res = evaluate_historical_ugc_care(
            None, pub_year=2024, identity_confirmed=True, snapshot_loaded=True,
        )
        assert res["status"] == "NOT_FOUND_IN_FINAL_LIST"
        assert "predatory" not in (res["note"] or "").lower()

    def test_8_unknown_journal_identity_unconfirmed(self):
        res = evaluate_historical_ugc_care(
            None, pub_year=2024, identity_confirmed=False, snapshot_loaded=True,
        )
        assert res["status"] == "IDENTITY_UNCONFIRMED"

    def test_9_missing_or_outdated_source_data(self):
        res = evaluate_historical_ugc_care(
            None, pub_year=2024, identity_confirmed=True, snapshot_loaded=False,
        )
        assert res["status"] == "DATA_UNAVAILABLE"

        conn = MagicMock()
        old_date = (date.today() - timedelta(days=365)).isoformat()
        summary = import_venue_list_records(
            conn,
            [{"title": "Old Journal", "issn": "1111-2222", "status": "LISTED"}],
            list_name="UGC_CARE",
            source_name="Old Snapshot",
            source_pub_date=old_date,
            allow_outdated=False,
        )
        assert summary.inserted == 0
        assert summary.outdated_warning is not None


class TestIngestionAndDuplicates:
    def _fake_conn(self):
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchone.return_value = (42,)
        cur.fetchall.return_value = []
        conn.cursor.return_value.__enter__.return_value = cur
        return conn

    def test_7_duplicate_issn_skipped_and_coverage_parsed(self):
        s_d, e_d = parse_coverage_period("From April 2020 10th February 2025 to")
        assert s_d == date(2020, 4, 1)
        assert e_d == date(2025, 2, 10)
        assert _clean_ocr_issn("2456-253x") == "2456-253X"

        csv_data = (
            "title,print_issn,electronic_issn,publisher,status,coverage_start_date,coverage_end_date\n"
            "Journal One,1234-5678,1234-567X,Pub A,LISTED,2020-04-01,2025-02-10\n"
            "Journal One Duplicate,1234-5678,,Pub A,LISTED,2020-04-01,2025-02-10\n"
        )
        conn = self._fake_conn()
        with patch("app.services.venue_service.repo.start_ingest_run", return_value=1), \
             patch("app.services.venue_service.repo.finish_ingest_run"), \
             patch("app.services.venue_service.repo.set_venue_listing"):
            summary = import_venue_list_text(
                conn, csv_data, fmt="csv", list_name="UGC_CARE",
                source_name="UGC Official Archive", source_pub_date="2025-07-16",
            )
        assert summary.inserted == 1
        assert summary.duplicates_skipped == 1

    def test_10_failed_ingestion_logs_failed_outcome(self):
        conn = self._fake_conn()
        with patch("app.services.venue_service.repo.start_ingest_run", return_value=7), \
             patch("app.services.venue_service.repo.finish_ingest_run") as mock_finish:
            summary = import_venue_list_records(
                conn,
                [{"title": "", "issn": "BAD"}],
                list_name="UGC_CARE",
                source_name="Broken Import",
                source_pub_date="2025-07-16",
            )
        assert summary.inserted == 0
        assert summary.invalid_skipped == 1
        mock_finish.assert_called_once()
        assert mock_finish.call_args.args[2] == "FAILED"


class TestVenueFlagAndLiveIntegration:
    def test_11_venue_flag_triggers_on_delisted_not_absent(self):
        from pathlib import Path
        sql = Path("migrations/012_ugc_care_historical_framework.sql").read_text(encoding="utf-8")
        assert "vl.status = 'DELISTED'" in sql
        assert "YEAR(vl.coverage_end_date) < p.pub_year" in sql
        assert "'NOT_LISTED'" not in sql.split("CREATE PROCEDURE sp_generate_report")[1]

    def test_12_full_submission_to_report_and_suggestive_params(self):
        conn = MagicMock()
        cur = MagicMock()
        cur.description = [
            ("paper_id",), ("venue_id",), ("venue_name",),
            ("issn_l",), ("venue_kind",), ("print_issn",), ("electronic_issn",),
        ]
        cur.fetchall.return_value = [
            (101, 55, "PLoS ONE", "1932-6203", "journal", "1932-6203", "1932-6203"),
        ]
        cur.fetchone.return_value = None
        conn.cursor.return_value.__enter__.return_value = cur

        doaj = DoajClient()
        with patch.object(doaj, "lookup_journal") as mock_lookup, \
             patch("app.services.venue_service.set_venue_listing_provenance"):
            mock_lookup.return_value = MagicMock(
                status=STATUS_LISTED,
                source_url="https://doaj.org/toc/abc123",
                error=None,
            )
            res = verify_venues_for_papers(conn, [101], doaj_client=doaj)
        assert res[55]["doaj_status"] == STATUS_LISTED

        ji = _build_journal_indexing(
            "Acta Germanica: German Studies in Africa",
            [
                {
                    "list_name": "UGC_CARE",
                    "status": "LISTED",
                    "coverage_start_date": date(2019, 6, 1),
                    "coverage_end_date": date(2025, 2, 10),
                    "coverage_raw": "From June 2019 to 10th February 2025",
                    "source_name": "UGC Official Final List",
                    "source_pub_date": date(2025, 7, 16),
                }
            ],
            {
                "venue_name": "Acta Germanica: German Studies in Africa",
                "print_issn": "0065-1273",
                "issn_l": "0065-1273",
            },
            identity_confirmed=True,
            pub_year=2023,
            paper_doi="10.1/test",
            source_labels=["Crossref", "OpenAlex"],
            snapshot_loaded=True,
        )
        assert ji is not None
        assert ji.ugc_care_status == "HISTORICALLY_LISTED"
        assert ji.print_issn == "0065-1273"
        assert len(ji.suggestive_parameters) == 8
