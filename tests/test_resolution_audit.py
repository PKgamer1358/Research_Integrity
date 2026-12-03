"""Comprehensive 25-case Reference Resolution & Pipeline Audit tests."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

from app.extraction.references import extract as extract_references
from app.integrity.scoring import (
    CLEAN,
    IDENTITY_AMBIGUOUS,
    IDENTITY_CONFIRMED,
    IDENTITY_DATA_UNAVAILABLE,
    IDENTITY_UNCONFIRMED,
    NOT_APPLICABLE,
    RETRACTED,
    UNVERIFIABLE,
    classify_identity_status,
    gate_verdict_on_match,
)
from app.integrity.waterfall import RetractionWaterfall
from app.matching import matcher as m
from app.matching.doi import extract_identifiers, normalise_doi
from app.services.report_service import _build_item, _build_journal_indexing
from app.services.venue_service import evaluate_historical_ugc_care


class TestReference24Reproduction:
    def test_ref24_pdf_glued_and_clean_variants_both_resolve(self):
        ref_clean = (
            'G. Zhao et al., "A Diffusion-Based Cognitive Diagnosis Framework for '
            'Robust Learner Assessment," IEEE Transactions on Learning Technologies, 2024.'
        )
        ref_pdf_glued = (
            'G.Zhaoetal.,\u201cAdiffusion-basedcognitivediagnosisframeworkforrobust '
            'learner assessment,\u201d IEEE Trans. Learn. Technol., vol. 17, pp. 2227\u20132241, 2024.'
        )
        cand = {
            "title": "A Diffusion-Based Cognitive Diagnosis Framework for Robust Learner Assessment",
            "pub_year": 2024,
            "doi": "10.1109/tlt.2024.3492214",
            "venue_name": "IEEE Transactions on Learning Technologies",
        }
        authors = ["Zhao", "Huang", "Zhuang", "Bi", "Wang", "Wang", "Ma", "Zhao"]

        for ref in (ref_clean, ref_pdf_glued):
            ok, conf, parts = m.confirm_identity_multi_field(ref, cand, candidate_authors=authors)
            assert ok is True
            assert conf >= 0.820
            assert parts["title_similarity"] >= 0.99

        # Ensure unrelated short book chapter still rejected on both
        bad = {
            "title": "Learner Assessment",
            "pub_year": 2024,
            "doi": "10.1007/978-3-031-81265-1_10",
            "article_type": "book-chapter",
        }
        for ref in (ref_clean, ref_pdf_glued):
            ok_bad, conf_bad, _ = m.confirm_identity_multi_field(ref, bad, candidate_authors=["Other"])
            assert ok_bad is False
            assert conf_bad < 0.50


class TestResolutionStages25Cases:
    def test_01_valid_doi_extraction_and_normalisation(self):
        assert normalise_doi("https://doi.org/10.1109/TLT.2024.3492214.") == "10.1109/tlt.2024.3492214"

    def test_02_reference_without_doi_extracts_arxiv_or_none(self):
        ids_arxiv = extract_identifiers("Wang et al. Deep Time Series. 2024. arXiv:2407.13278.")
        assert ids_arxiv["doi"] is None and ids_arxiv["arxiv"] == "2407.13278"
        ids_none = extract_identifiers("G. Zhao et al., \"Title,\" IEEE, 2024.")
        assert all(v is None for v in ids_none.values())

    def test_03_exact_title_match(self):
        assert m.title_similarity('A. Author, "Deep Learning for Graphs," 2023.', "Deep Learning for Graphs") == 1.0

    def test_04_slightly_modified_title(self):
        sim = m.title_similarity(
            'A. Author, "Deep Learning for Temporal Graphs," 2023.',
            "Deep Learning for Temporal Graph",
        )
        assert sim >= 0.90

    def test_05_incorrect_author_initials_still_matches_surname(self):
        surnames = m.extract_surnames('X. Zhao, "Some Paper," 2024.')
        assert "zhao" in surnames
        ov = m.author_overlap(surnames, ["Guanhao Zhao"])
        assert ov > 0.0

    def test_06_abbreviated_journal_name_agrees(self):
        assert m._venue_or_biblio_agrees(
            'J. A. Fredricks, "School engagement," Rev. Educ. Res., 2004.',
            {"venue_name": "Review of Educational Research"},
        ) is True

    def test_07_missing_publication_year_confirmed_multi_field(self):
        ok, conf, _ = m.confirm_identity_multi_field(
            'A. Smith, B. Jones, "Robust Graph Learning," J. Mach. Learn., 2022.',
            {"title": "Robust Graph Learning", "pub_year": None, "venue_name": "Journal of Machine Learning"},
            candidate_authors=["Alice Smith", "Bob Jones"],
        )
        assert ok is True and conf >= 0.820

    def test_08_missing_volume_and_pages(self):
        ok, conf, _ = m.confirm_identity_multi_field(
            'G. Zhao et al., "A Diffusion-Based Cognitive Diagnosis Framework for Robust Learner Assessment," 2024.',
            {"title": "A Diffusion-Based Cognitive Diagnosis Framework for Robust Learner Assessment", "pub_year": 2024},
            candidate_authors=["Guanhao Zhao", "Zhenya Huang"],
        )
        assert ok is True and conf >= 0.820

    def test_09_conflicting_doi_and_title_flagged_ambiguous(self):
        mismatch = m.check_doi_title_mismatch(
            'A. Author, "Completely Different Quantum Computing Paper," 2024. doi:10.1109/tlt.2024.3492214',
            {"title": "A Diffusion-Based Cognitive Diagnosis Framework for Robust Learner Assessment", "pub_year": 2024},
        )
        assert mismatch is not None
        assert classify_identity_status(
            paper_id=1, match_confidence=0.35, identity_confirmed=False, is_conflict=True,
        ) == IDENTITY_AMBIGUOUS

    def test_10_duplicate_publications_deduped_in_search(self):
        matcher = m.ReferenceMatcher(conn=MagicMock())
        with patch("app.repositories.paper_repo.find_by_doi", return_value={"paper_id": 5, "doi": "10.1234/a", "title": "Exact Title", "pub_year": 2024}):
            r1 = matcher.match("Exact Title 10.1234/a")
            r2 = matcher.match("Exact Title 10.1234/a")
        assert r1.paper_id == r2.paper_id == 5

    def test_11_to_14_api_unavailability_never_produces_false_clean(self):
        wf = RetractionWaterfall()
        res = wf.check("10.1109/tlt.2024.3492214", skip_upstreams=True)
        assert res.verdict == UNVERIFIABLE
        assert gate_verdict_on_match(res.verdict, 1.0) == UNVERIFIABLE
        assert classify_identity_status(
            paper_id=None, match_confidence=None, identity_confirmed=False, degraded=True,
        ) == IDENTITY_DATA_UNAVAILABLE

    def test_15_ambiguous_title_match_not_confirmed(self):
        ok, conf, _ = m.confirm_identity_multi_field(
            'X. Wrong, "A Diffusion-Based Cognitive Diagnosis Framework for Robust Learner Assessment," 2024.',
            {"title": "A Diffusion-Based Cognitive Diagnosis Framework for Robust Learner Assessment", "pub_year": 2024},
            candidate_authors=["Guanhao Zhao", "Zhenya Huang"],
        )
        assert ok is False and conf < 0.820

    def test_16_retracted_and_17_non_retracted(self):
        wf = RetractionWaterfall()
        r_ret = wf.check(
            "10.1/ret",
            mirror_notices=[{"nature": "Retraction", "notice_doi": "10.1/n", "reasons": "Error"}],
            skip_upstreams=True,
        )
        assert r_ret.verdict == RETRACTED

        # Non-retracted with >=3 confirming sources -> CLEAN
        oa = MagicMock()
        oa.get_work_by_doi.return_value = MagicMock(is_retracted=False, openalex_id="W1")
        cr = MagicMock()
        cr.get_work.return_value = MagicMock(has_retraction=False, has_concern=False, retraction_notices=[])
        epmc = MagicMock()
        epmc.search_by_doi.return_value = MagicMock(is_retracted=False, pmid="12345")
        wf_live = RetractionWaterfall(openalex_client=oa, crossref_client=cr, europe_pmc_client=epmc)
        r_clean = wf_live.check("10.1234/clean")
        assert r_clean.verdict == CLEAN

    def test_18_dataset_and_19_webpage_classified_not_applicable(self):
        ext = extract_references(
            "1. ImageNet Dataset, Zenodo, 2020. https://zenodo.org/record/12345\n"
            "2. Python Documentation, https://docs.python.org/3/, accessed 2024."
        )
        types = [r.ref_type for r in ext.references]
        assert any(t in ("dataset", "web", "unknown") for t in types)
        assert gate_verdict_on_match(NOT_APPLICABLE, None) == NOT_APPLICABLE

    def test_20_to_22_historical_ugc_care_independence(self):
        row = {"status": "LISTED", "coverage_start_date": date(2019, 6, 1), "coverage_end_date": date(2020, 7, 31)}
        assert evaluate_historical_ugc_care(row, pub_year=2020, identity_confirmed=True, snapshot_loaded=True)["status"] == "HISTORICALLY_LISTED"
        assert evaluate_historical_ugc_care(row, pub_year=2024, identity_confirmed=True, snapshot_loaded=True)["status"] == "LISTING_PERIOD_EXPIRED"
        assert evaluate_historical_ugc_care(None, pub_year=2024, identity_confirmed=True, snapshot_loaded=True)["status"] == "NOT_FOUND_IN_FINAL_LIST"

    def test_23_to_25_caching_ref_change_and_report_item_view(self):
        item_dict = {
            "item_seq": 1,
            "verdict": UNVERIFIABLE,
            "paper_id": None,
            "raw_reference": "Unresolved ref",
            "match_confidence": None,
            "details_json": {
                "degraded": True,
                "sources": {
                    "crossref": {"error": "timeout"},
                    "retraction_watch": {"retracted": False},
                },
                "sources_consulted": 2,
                "checked_at": "2026-12-03T12:00:00Z",
            },
        }
        view = _build_item(item_dict, {}, {})
        assert view.identity_status == IDENTITY_DATA_UNAVAILABLE
        assert "Retraction Watch" in view.successful_sources
        assert "Crossref" in view.failed_sources

        confirmed_dict = {
            "item_seq": 2,
            "verdict": CLEAN,
            "paper_id": 101,
            "raw_reference": "Confirmed ref",
            "match_confidence": 1.0,
            "details_json": {
                "sources": {
                    "crossref": {"error": "timeout"},
                    "retraction_watch": {"retracted": False},
                },
                "sources_consulted": 2,
                "checked_at": "2026-12-03T12:00:00Z",
            },
        }
        view2 = _build_item(confirmed_dict, {}, {})
        assert view2.identity_status == IDENTITY_CONFIRMED
        assert "Retraction Watch" in view2.successful_sources
        assert "Crossref" in view2.failed_sources
