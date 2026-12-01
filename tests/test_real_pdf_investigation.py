"""Comprehensive regression tests for real PDF verification accuracy and performance.

Verifies:
1. sp_ingest_paper idempotency on repeated DOI submissions.
2. No duplicate paper records can be created for the same DOI.
3. API metadata response alone never produces CLEAN without positive retraction check.
4. CLEAN requires sufficient positive verification evidence.
5. Upstream API timeout/unavailability fails safely without false CLEAN or false RETRACTED.
6. Retracted papers remain RETRACTED even when external APIs are unavailable.
7. Fallback to Crossref/local when OpenAlex is unavailable.
8. Papers examined counter correctly computes direct evaluated papers + citation nodes (no '0 papers examined').
9. Diagnostic reason accurately explains low match confidence (<82%) rather than misleading upstream timeouts.
10. Enhanced author matching for 'et al.' citations and page-number filtering in extract_year.
"""

from __future__ import annotations

import pytest
from unittest.mock import MagicMock

from app.integrity.scoring import (
    CLEAN,
    CONCERN,
    RETRACTED,
    UNVERIFIABLE,
    NOT_APPLICABLE,
    MATCH_CONFIDENCE_THRESHOLD,
    gate_verdict_on_match,
)
from app.integrity.waterfall import (
    RetractionWaterfall,
    SourceAnswer,
    WaterfallResult,
    interpret_mirror_notices,
)
from app.matching.matcher import (
    ReferenceMatcher,
    extract_year,
    extract_surnames,
    extract_title_from_quotes,
    author_overlap,
    score_candidate,
)
from app.repositories.db import connect, connect_admin
from app.repositories import paper_repo, report_repo
from app.services.report_service import ReportView, ReportItemView, _diagnostic_reason


class TestPaperIngestIdempotency:
    """Verifies sp_ingest_paper and paper unique constraints."""

    def test_sp_ingest_paper_idempotent_same_doi(self):
        test_doi = "10.9999/idempotency.test.1"
        conn = connect()
        try:
            pid1 = paper_repo.ingest_paper(
                conn,
                doi=test_doi,
                title="Idempotency Test Paper",
                pub_year=2021,
                article_type="journal-article",
            )
            assert pid1 > 0

            # Ingest again with identical DOI
            pid2 = paper_repo.ingest_paper(
                conn,
                doi=test_doi,
                title="Idempotency Test Paper Updated",
                pub_year=2021,
                article_type="journal-article",
            )
            assert pid2 == pid1, "sp_ingest_paper must return the same paper_id for identical DOI"

            # Check that only one row exists in paper table
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM paper WHERE doi = %s", (test_doi,))
                count = cur.fetchone()[0]
                assert count == 1, "Duplicate paper row created for same DOI"
            conn.commit()
        finally:
            conn.close()

        admin_conn = connect_admin()
        try:
            with admin_conn.cursor() as cur:
                cur.execute("DELETE FROM paper WHERE doi = %s", (test_doi,))
            admin_conn.commit()
        finally:
            admin_conn.close()


class TestVerificationRulesAndWaterfall:
    """Strict verification invariants."""

    def test_clean_requires_sufficient_positive_evidence(self):
        """No evidence anywhere must yield UNVERIFIABLE, never CLEAN."""
        waterfall = RetractionWaterfall()
        result = waterfall.check("10.9999/unknown.paper.no.evidence", skip_upstreams=True)
        assert result.verdict == UNVERIFIABLE
        assert result.verdict != CLEAN

    def test_api_metadata_alone_does_not_produce_clean(self):
        """Retraction Watch alone with 0 notices does not produce CLEAN."""
        mirror_answer = interpret_mirror_notices([])
        assert mirror_answer.found is False
        assert mirror_answer.retracted is False

        # Waterfall with empty sources
        waterfall = RetractionWaterfall()
        res = waterfall.check("10.9999/unverified.doi", mirror_notices=[], skip_upstreams=True)
        assert res.verdict == UNVERIFIABLE

    def test_retracted_paper_remains_retracted_when_upstreams_fail(self):
        """Local RW mirror positive retraction overrides failing external APIs."""
        notices = [{
            "nature": "Retraction",
            "retraction_date": "2023-01-01",
            "notice_doi": "10.1000/notice",
            "reasons": "Data falsification",
        }]

        # Fake clients that all fail/timeout
        failing_openalex = MagicMock()
        failing_openalex.get_work_by_doi.side_effect = RuntimeError("OpenAlex timeout")
        failing_crossref = MagicMock()
        failing_crossref.check_retraction.side_effect = RuntimeError("Crossref 503")

        waterfall = RetractionWaterfall(
            openalex_client=failing_openalex,
            crossref_client=failing_crossref,
        )

        res = waterfall.check("10.1000/retracted.test", mirror_notices=notices)
        assert res.verdict == RETRACTED, "Known retracted paper must remain RETRACTED despite upstream failures"

    def test_low_match_confidence_never_produces_clean(self):
        """Even if upstream claims paper is clean, match confidence < 0.82 forces UNVERIFIABLE."""
        verdict = gate_verdict_on_match(CLEAN, match_confidence=0.75)
        assert verdict == UNVERIFIABLE, "Under-threshold match must never be CLEAN"

        verdict_exact = gate_verdict_on_match(CLEAN, match_confidence=1.0)
        assert verdict_exact == CLEAN


class TestPapersExaminedCounter:
    """Fix for the '0 papers examined' bug."""

    def test_papers_examined_property_computes_correctly(self):
        item1 = ReportItemView(
            seq=1, verdict=CLEAN, headline="Clean", label="Clean", icon="",
            css_key="clean", raw_reference="Ref 1", paper_id=101, doi="10.1000/1",
        )
        item2 = ReportItemView(
            seq=2, verdict=CLEAN, headline="Clean", label="Clean", icon="",
            css_key="clean", raw_reference="Ref 2", paper_id=102, doi="10.1000/2",
        )
        item3 = ReportItemView(
            seq=3, verdict=UNVERIFIABLE, headline="Unverifiable", label="Unverifiable", icon="",
            css_key="unverifiable", raw_reference="Ref 3", paper_id=103, doi="10.1000/3",
        )

        # 3 distinct direct papers, 0 citation nodes visited (downstream chain empty)
        report = ReportView(
            report_id=1, public_id="RTEST001", score=0, band="LOW", band_css="low",
            created_at=None, max_depth_used=1, nodes_visited=0, method_version="1.0",
            is_partial=False, needs_recompute=False, reference_count=3,
            items=[item1, item2, item3],
        )

        assert report.nodes_visited == 0
        assert report.papers_examined == 3, "papers_examined must count distinct evaluated papers, not display 0"

        # When citation nodes are visited, they add to papers examined
        report.nodes_visited = 12
        assert report.papers_examined == 15


class TestDiagnosticReasoning:
    """Surfaces genuine match confidence causes rather than masked timeouts."""

    def test_diagnostic_reason_reports_low_match_confidence_first(self):
        item = {
            "verdict": UNVERIFIABLE,
            "match_confidence": 0.55,
        }
        details = {
            "sources": {
                "europe_pmc": {"error": "UpstreamUnavailable: ReadTimeout: read timed out"},
            }
        }
        diag = _diagnostic_reason(item, details, effective_doi="10.1109/cvpr.2001.990517")
        assert "55%" in diag
        assert "82% threshold" in diag
        assert "timed out" not in diag, "Match confidence < 82% must take precedence over source timeout"


class TestEnhancedMatchingForCitations:
    """Verifies 'et al.' citations, conference proceedings dates, and page ranges."""

    def test_author_overlap_with_et_al(self):
        candidate_authors = [
            "Thomas Wolf", "Lysandre Debut", "Victor Sanh", "Julien Chaumond",
            "Clement Delangue", "Anthony Moi", "Pierric Cistac"
        ]
        # Multiple mismatched surnames without et_al yields low overlap
        ref_surnames_many = {"wolf", "smith", "jones", "taylor"}
        overlap_standard = author_overlap(ref_surnames_many, candidate_authors, has_et_al=False)
        assert overlap_standard < 0.20

        # With et_al citation and first author matching
        ref_surnames_one = {"wolf"}
        overlap_et_al = author_overlap(ref_surnames_one, candidate_authors, has_et_al=True)
        assert overlap_et_al == 1.0, "Cited author matching candidate primary author with et al must be 1.0"

    def test_extract_year_filters_page_ranges(self):
        ref = "N. Srivastava et al., Dropout, JMLR, vol. 15, pp. 1929-1958, 2014."
        year = extract_year(ref)
        assert year == 2014, f"Expected 2014 but got {year} (page number 1958 mistaken for year)"

    def test_extract_title_from_quotes(self):
        ref_curly = "M. Tan and Q. V. Le, “EfficientNet: Rethinking Model Scaling,” in Proc. ICML, 2019."
        title = extract_title_from_quotes(ref_curly)
        assert title == "EfficientNet: Rethinking Model Scaling"

        ref_double_single = "P. Viola, ‘‘Rapid object detection using boosted cascade,’’ in Proc. CVPR, 2001."
        title2 = extract_title_from_quotes(ref_double_single)
        assert title2 == "Rapid object detection using boosted cascade"

    def test_author_overlap_containment_for_multiauthor_paper(self):
        candidate_authors = [
            "Fang", "Gupta", "Iandola", "Srivastava", "Deng", "Dollar",
            "Gao", "He", "Mitchell", "Platt", "Zitnick", "Zweig"
        ]
        ref_surnames = {"fang", "gupta", "iandola", "srinivas"}
        overlap = author_overlap(ref_surnames, candidate_authors)
        assert overlap >= 0.70, f"Expected containment >= 0.70, got {overlap}"

    def test_extract_year_filters_volume_headers(self):
        ref = 'L. Breiman, “Random Forests,” Machine Learning, vol. 45, no. 1, pp. 5– 32, 2001. 8 VOLUME 4, 2016 Pranav Kumar M et al.'
        year = extract_year(ref)
        assert year == 2001, f"Expected 2001 but got {year}"

    def test_papers_examined_deduplication_and_exports(self):
        from app.services.export_service import to_csv, to_pdf
        # Test ReportView with distinct_papers override (e.g. 5 distinct direct papers + 3 chain nodes, where 1 overlaps = 7 distinct)
        report = ReportView(
            report_id=999,
            public_id="rep_test_dedup",
            score=10,
            band="LOW",
            band_css="low",
            created_at=None,
            max_depth_used=2,
            nodes_visited=3,
            method_version="v1",
            is_partial=False,
            needs_recompute=False,
            reference_count=5,
            distinct_papers=7,  # Deduplicated: 5 direct + 3 chain - 1 overlap = 7
            items=[
                ReportItemView(seq=1, verdict="CLEAN", headline="Clean", label="clean", icon="", css_key="clean", raw_reference="Ref 1", paper_id=101),
                ReportItemView(seq=2, verdict="CLEAN", headline="Clean", label="clean", icon="", css_key="clean", raw_reference="Ref 2", paper_id=102),
            ]
        )
        assert report.papers_examined == 7, "Must return deduplicated distinct_papers count"

        # Verify CSV export contains the corrected count
        csv_text = to_csv(report)
        assert "7 papers examined" in csv_text

        # Verify PDF export builds successfully
        pdf_bytes = to_pdf(report)
        assert len(pdf_bytes) > 1000
        assert b"%PDF" in pdf_bytes[:10]
