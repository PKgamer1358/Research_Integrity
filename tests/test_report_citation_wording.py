"""Regression tests for report UI citation data explanations and counters.

Verifies:
1. Replaces ambiguous "had no citation data available" wording with:
   "All 3 references were checked for retraction status. However, citation relationship data
   was unavailable for these papers, so their own reference lists could not be examined."
2. Clearly distinguishes direct reference verification, citation metadata availability,
   and citation-chain traversal.
3. Three distinct counters computed and displayed:
   - References checked for retraction
   - References with citation metadata
   - References whose citation chains were examined
4. CLEAN verdict means only that no retraction evidence was found under configured verification rules
   (does not imply that the paper's entire bibliography was examined).
5. Exports (CSV, PDF, text) carry the updated unambiguous explanation.
"""

from __future__ import annotations

import pytest
from app.integrity.scoring import CLEAN, RETRACTED, UNVERIFIABLE
from app.services.report_service import ReportView, ReportItemView
from app.services.export_service import to_csv, to_pdf, _provenance_lines
from app.web.verdicts import presentation, VERDICTS


class TestReportCitationWordingAndCounters:
    """Tests for citation data explanation and distinct verification counters."""

    def test_missing_citation_explanation_when_all_references_lack_citation_data(self):
        """When 3 of 3 references lack citation data, explanation must match required phrasing."""
        items = [
            ReportItemView(seq=1, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 1", doi="10.1001/a",
                           refs_data_available=False, chain_nodes_total=0),
            ReportItemView(seq=2, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 2", doi="10.1001/b",
                           refs_data_available=False, chain_nodes_total=0),
            ReportItemView(seq=3, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 3", doi="10.1001/c",
                           refs_data_available=False, chain_nodes_total=0),
        ]
        report = ReportView(
            report_id=101, public_id="rep_test_wording_3", score=0, band="LOW", band_css="low",
            created_at=None, max_depth_used=2, nodes_visited=0, method_version="v1",
            is_partial=False, needs_recompute=False, reference_count=3, items=items,
            counts={CLEAN: 3},
        )

        assert report.coverage_gap_count == 3
        expected = (
            "All 3 references were checked for retraction status. However, citation relationship "
            "data was unavailable for these papers, so their own reference lists could not be examined."
        )
        assert report.missing_citation_explanation == expected

    def test_missing_citation_explanation_when_partial_references_lack_citation_data(self):
        """When a subset (e.g. 2 of 5) lack citation data."""
        items = [
            ReportItemView(seq=1, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 1", doi="10.1001/a",
                           refs_data_available=True, chain_nodes_total=12),
            ReportItemView(seq=2, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 2", doi="10.1001/b",
                           refs_data_available=True, chain_nodes_total=8),
            ReportItemView(seq=3, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 3", doi="10.1001/c",
                           refs_data_available=True, chain_nodes_total=5),
            ReportItemView(seq=4, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 4", doi="10.1001/d",
                           refs_data_available=False, chain_nodes_total=0),
            ReportItemView(seq=5, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 5", doi="10.1001/e",
                           refs_data_available=False, chain_nodes_total=0),
        ]
        report = ReportView(
            report_id=102, public_id="rep_test_wording_5", score=0, band="LOW", band_css="low",
            created_at=None, max_depth_used=2, nodes_visited=25, method_version="v1",
            is_partial=False, needs_recompute=False, reference_count=5, items=items,
            counts={CLEAN: 5},
        )

        assert report.coverage_gap_count == 2
        expected = (
            "All 5 references were checked for retraction status. However, citation relationship "
            "data was unavailable for 2 of 5 references, so their own reference lists could not be examined."
        )
        assert report.missing_citation_explanation == expected

    def test_three_separate_counters(self):
        """Validates separate counters for direct retraction check, metadata availability, and chain traversal."""
        items = [
            # Item 1: Checked, has metadata, chain traversed
            ReportItemView(seq=1, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 1", paper_id=1, doi="10.1001/a",
                           refs_data_available=True, chain_nodes_total=10),
            # Item 2: Checked, has metadata (empty refs fetched), chain evaluated (0 nodes)
            ReportItemView(seq=2, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 2", paper_id=2, doi="10.1001/b",
                           refs_data_available=True, chain_nodes_total=0),
            # Item 3: Checked, no citation metadata, no chain traversed
            ReportItemView(seq=3, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 3", paper_id=3, doi="10.1001/c",
                           refs_data_available=False, chain_nodes_total=0),
            # Item 4: Checked, no paper matched, no citation metadata, no chain traversed
            ReportItemView(seq=4, verdict=UNVERIFIABLE, headline="Unverifiable", label="unverifiable", icon="?",
                           css_key="unverifiable", raw_reference="Ref 4", paper_id=None, doi=None,
                           refs_data_available=False, chain_nodes_total=0),
        ]
        report = ReportView(
            report_id=103, public_id="rep_counters", score=5, band="LOW", band_css="low",
            created_at=None, max_depth_used=2, nodes_visited=10, method_version="v1",
            is_partial=False, needs_recompute=False, reference_count=4, items=items,
            counts={CLEAN: 3, UNVERIFIABLE: 1},
        )

        # Counter 1: References checked for retraction (all 4 references submitted were evaluated)
        assert report.references_checked_count == 4

        # Counter 2: References with citation metadata (Items 1 and 2 had refs_data_available)
        assert report.references_with_citation_data_count == 2

        # Counter 3: References whose citation chains were examined (Items 1 and 2 had chains inspected)
        assert report.references_chains_examined_count == 2

    def test_clean_verdict_presentation_does_not_imply_entire_bibliography_examined(self):
        """CLEAN definition must confirm only that no retraction evidence was found."""
        p = presentation(CLEAN)
        assert "configured verification rules" in p.description
        assert "does not imply its entire bibliography was examined" in p.description

    def test_provenance_lines_in_exports_use_improved_wording(self):
        """Export provenance must carry the unambiguous explanation."""
        items = [
            ReportItemView(seq=1, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 1", doi="10.1001/a",
                           refs_data_available=False, chain_nodes_total=0),
            ReportItemView(seq=2, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 2", doi="10.1001/b",
                           refs_data_available=False, chain_nodes_total=0),
            ReportItemView(seq=3, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Ref 3", doi="10.1001/c",
                           refs_data_available=False, chain_nodes_total=0),
        ]
        report = ReportView(
            report_id=104, public_id="rep_export_wording", score=0, band="LOW", band_css="low",
            created_at=None, max_depth_used=2, nodes_visited=0, method_version="v1",
            is_partial=False, needs_recompute=False, reference_count=3, items=items,
            counts={CLEAN: 3},
        )

        prov = _provenance_lines(report)
        prov_text = "\n".join(prov)
        assert "All 3 references were checked for retraction status" in prov_text
        assert "citation relationship data was unavailable for these papers" in prov_text
        assert "their own reference lists could not be examined" in prov_text
        assert "had no citation data available" not in prov_text

        csv_text = to_csv(report)
        assert "All 3 references were checked for retraction status" in csv_text


class TestReportHtmlRendering:
    """Integration test verifying template rendering of report HTML."""

    @pytest.fixture
    def client(self):
        from app import create_app
        app = create_app()
        app.config["TESTING"] = True
        return app.test_client()

    def test_report_html_contains_counters_and_new_wording(self, client, monkeypatch):
        """Renders report page and verifies UI elements and wording."""
        from app.services import report_service

        items = [
            ReportItemView(seq=1, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Bossard et al. Food-101. 2014.", doi="10.1007/978-3-319-10599-4_29",
                           refs_data_available=False, chain_nodes_total=0),
            ReportItemView(seq=2, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="He et al. Deep Residual Learning. 2016.", doi="10.1109/cvpr.2016.90",
                           refs_data_available=False, chain_nodes_total=0),
            ReportItemView(seq=3, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
                           css_key="clean", raw_reference="Simonyan et al. Very Deep Convolutional. 2014.", doi="10.48550/arxiv.1409.1556",
                           refs_data_available=False, chain_nodes_total=0),
        ]
        mock_report = ReportView(
            report_id=105, public_id="R_TEST_WORDING_UI", score=0, band="LOW", band_css="low",
            created_at=None, max_depth_used=2, nodes_visited=0, method_version="v1",
            is_partial=False, needs_recompute=False, reference_count=3, items=items,
            counts={CLEAN: 3},
        )

        monkeypatch.setattr(report_service, "load_report", lambda conn, pub_id, **kw: mock_report)

        resp = client.get("/report/R_TEST_WORDING_UI")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        # 1. Ambiguous wording must NOT appear
        assert "had no citation data available" not in html

        # 2. Required unambiguous wording MUST appear
        assert "All 3 references were checked for retraction status. However, citation relationship data was unavailable for these papers, so their own reference lists could not be examined." in html

        # 3. All 3 separate counters must be present in the UI
        assert "Direct Retraction Check" in html
        assert "references checked for retraction" in html
        assert "Citation Metadata" in html
        assert "references with citation metadata" in html
        assert "Citation Chains Examined" in html
        assert "references whose chains were examined" in html

        # 4. Clean explanation clarifies direct verification
        assert "No retraction notices or expressions of concern were found in checked sources under configured verification rules." in html
        assert "Clean status confirms no direct retraction evidence was found for the work itself." in html
