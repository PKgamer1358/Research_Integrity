"""Regression tests for identity-gated verdicts, DOI/title mismatches, and source display."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from flask import g

from app import create_app
from app.integrity.scoring import CLEAN, RETRACTED, UNVERIFIABLE, gate_verdict_on_match
from app.matching import matcher as m
from app.services import report_service as rs
from app.services.auth_service import CurrentUser


@pytest.fixture
def auth_client():
    app = create_app()
    app.config["TESTING"] = True

    def _inject_user():
        g.current_user = CurrentUser(
            user_id=1,
            public_id="U_TEST_ID",
            email="verifier@university.edu",
            display_name="Verifier",
            role="user",
            is_email_verified=True,
            session_id=1,
            session_created_at=datetime.now(timezone.utc),
        )

    app.before_request_funcs[None].insert(2, _inject_user)
    with app.test_client() as c:
        yield c


class _FakePaperRepo:
    def __init__(self, by_doi=None, by_title=None):
        self.by_doi = by_doi or {}
        self.by_title = by_title or []

    def find_by_doi(self, conn, doi):
        return self.by_doi.get((doi or "").lower())

    def search_by_title(self, conn, text):
        return self.by_title

    def authors_for_papers(self, conn, ids):
        return {}


def _make_item_row(
    *,
    verdict: str,
    raw_reference: str,
    paper_id: int | None = 101,
    title: str | None = None,
    doi: str | None = None,
    pub_year: int | None = 2021,
    match_confidence: float | None = 1.0,
    match_method: str = "doi_exact",
    sources: dict | None = None,
    disagreement: bool = False,
) -> dict:
    return {
        "item_seq": 1,
        "verdict": verdict,
        "raw_reference": raw_reference,
        "paper_id": paper_id,
        "title": title,
        "doi": doi,
        "pub_year": pub_year,
        "venue_name": "International Journal of Communication Systems",
        "venue_publisher": "Wiley",
        "reference_type": "journal_article",
        "match_confidence": match_confidence,
        "match_method": match_method,
        "risk_score": 100.0 if verdict == RETRACTED else 35.0,
        "details_json": json.dumps({
            "sources": sources or {},
            "disagreement": disagreement,
            "degraded": False,
            "notes": [],
        }),
        "chain_retracted_d1": 0,
        "chain_total_d1": 0,
        "chain_retracted_d2": 0,
        "chain_total_d2": 0,
        "chain_retracted_d3": 0,
        "chain_total_d3": 0,
        "refs_data_available": False,
    }


class TestIdentityAndVerdictGating:
    def test_1_exact_doi_match_with_confirmed_retraction(self, monkeypatch):
        """Exact DOI + matching title (10.1002/dac.4759) resolves at 100% and yields RETRACTED."""
        repo = _FakePaperRepo(by_doi={
            "10.1002/dac.4759": {
                "paper_id": 4759,
                "doi": "10.1002/dac.4759",
                "title": "Retracted: Synchrophasor data transfer tool IEEE C37.118.2—Implementation and study of measurement standard for a futuristic substation automation",
                "pub_year": 2021,
            }
        })
        monkeypatch.setattr("app.repositories.paper_repo.find_by_doi", repo.find_by_doi)

        res = m.ReferenceMatcher(conn=None).match(
            "Sasikala R, Meenakumari R. Synchrophasor data transfer tool IEEE C37.118.2—"
            "Implementation and study of measurement standard for a futuristic substation automation. "
            "International Journal of Communication Systems. 2021. doi:10.1002/dac.4759"
        )
        assert res.paper_id == 4759
        assert res.confidence == 1.00
        assert res.method == m.MatchMethod.DOI_EXACT
        assert gate_verdict_on_match(RETRACTED, res.confidence) == RETRACTED

        item = rs._build_item(
            _make_item_row(
                verdict=RETRACTED,
                raw_reference="Synchrophasor data transfer tool IEEE C37.118.2... 10.1002/dac.4759",
                paper_id=4759,
                title=repo.by_doi["10.1002/dac.4759"]["title"],
                doi="10.1002/dac.4759",
                match_confidence=1.00,
                sources={
                    "crossref": {"found": True, "retracted": True},
                    "retraction_watch": {"found": True, "retracted": True},
                    "openalex": {"found": True, "retracted": True},
                },
            ),
            notices={4759: [{"nature": "Retraction", "retraction_date": None, "reasons": "Data manipulation", "notice_doi": "10.1002/dac.4759"}]},
            listings={},
        )
        assert item.is_identity_confirmed is True
        assert all(s.state == "retracted" and s.css_class == "positive" for s in item.sources)
        assert item.candidate_sources == []

    def test_2_exact_doi_match_with_positive_clean_evidence(self):
        assert gate_verdict_on_match(CLEAN, 1.0) == CLEAN
        item = rs._build_item(
            _make_item_row(
                verdict=CLEAN,
                raw_reference="Vaswani et al. Attention Is All You Need. 2017. doi:10.48550/arxiv.1706.03762",
                title="Attention Is All You Need",
                doi="10.48550/arxiv.1706.03762",
                pub_year=2017,
                match_confidence=1.0,
                sources={"crossref": {"found": True, "retracted": False}},
            ),
            notices={},
            listings={},
        )
        assert item.is_identity_confirmed is True
        assert item.sources[0].state == "no notice recorded"

    def test_3_doi_belonging_to_different_paper_flags_mismatch(self, monkeypatch):
        """A submitted DOI that resolves to an unrelated paper must not be 100% DOI_EXACT."""
        repo = _FakePaperRepo(by_doi={
            "10.1002/dac.4759": {
                "paper_id": 4759,
                "doi": "10.1002/dac.4759",
                "title": "Retracted: Synchrophasor data transfer tool IEEE C37.118.2—Implementation and study of measurement standard for a futuristic substation automation",
                "pub_year": 2021,
            }
        })
        monkeypatch.setattr("app.repositories.paper_repo.find_by_doi", repo.find_by_doi)

        res = m.ReferenceMatcher(conn=None).match(
            "Smith J. Quantum key distribution over optical satellite links. "
            "Journal of Lightwave Technology. 2018. doi:10.1002/dac.4759"
        )
        assert res.confidence is not None and res.confidence < 0.820
        assert res.score_parts.get("doi_mismatch") == 1.0
        assert gate_verdict_on_match(RETRACTED, res.confidence) == UNVERIFIABLE

    def test_4_high_title_similarity_but_incorrect_doi(self):
        item = rs._build_item(
            _make_item_row(
                verdict=UNVERIFIABLE,
                raw_reference="Sasikala R. Synchrophasor data transfer tool IEEE C37.118.2. 2021. doi:10.9999/wrong.doi",
                title="Retracted: Synchrophasor data transfer tool IEEE C37.118.2",
                doi="10.1002/dac.4759",
                match_confidence=0.73,
                match_method="fuzzy_title",
                sources={"crossref": {"found": True, "retracted": True}},
            ),
            notices={101: [{"nature": "Retraction"}]},
            listings={},
        )
        assert item.is_doi_mismatch is True
        assert item.is_identity_confirmed is False
        assert item.notices == []
        assert item.has_unconfirmed_retraction_candidate is True

    def test_5_and_10_low_confidence_26pct_candidate_retracted_stays_unverifiable(self, auth_client, monkeypatch):
        """Critical test: 26% confidence candidate marked RETRACTED must stay UNVERIFIABLE and hide red RETRACTED badges."""
        assert gate_verdict_on_match(RETRACTED, 0.26) == UNVERIFIABLE

        item = rs._build_item(
            _make_item_row(
                verdict=UNVERIFIABLE,
                raw_reference="Synchrophasor data transfer tool IEEE C37.118.2—Implementation and study of measurement standard for a futuristic substation automation, International Journal of Communication Systems, 2021, 10.1002/dac.4759",
                paper_id=4759,
                title="Retracted: Synchrophasor data transfer tool IEEE C37.118.2—Implementation and study of measurement standard for a futuristic substation automation",
                doi="10.1002/dac.4759",
                pub_year=2021,
                match_confidence=0.26,
                match_method="fuzzy_title",
                sources={
                    "crossref": {"found": True, "retracted": True},
                    "openaire": {"found": True, "retracted": True},
                    "openalex": {"found": True, "retracted": True},
                    "retraction_watch": {"found": True, "retracted": True},
                    "semantic_scholar": {"found": True, "retracted": True},
                    "pubmed": {"found": False},
                    "europe_pmc": {"found": False},
                },
            ),
            notices={4759: [{"nature": "Retraction", "reasons": "Paper mill"}]},
            listings={},
        )
        assert item.is_identity_confirmed is False
        assert item.has_unconfirmed_retraction_candidate is True
        assert item.notices == []
        assert all(s.css_class != "positive" for s in item.sources)
        assert len(item.candidate_sources) == 5
        assert all("unconfirmed" in s.state and s.css_class == "unknown" for s in item.candidate_sources)

        fake_report = rs.ReportView(
            report_id=1,
            public_id="RTEST26PCT0000000000001",
            score=35,
            band="MODERATE",
            band_css="moderate",
            created_at=datetime(2026, 12, 2, 12, 0),
            max_depth_used=2,
            nodes_visited=1,
            method_version="v1",
            is_partial=False,
            needs_recompute=False,
            reference_count=1,
            counts={UNVERIFIABLE: 1, RETRACTED: 0, CLEAN: 0, "CONCERN": 0, "VENUE_FLAG": 0, "CHAIN_RISK": 0, "NOT_APPLICABLE": 0},
            items=[item],
        )

        class _Conn:
            def close(self): pass

        monkeypatch.setattr("app.repositories.db.connect", lambda **kw: _Conn())
        monkeypatch.setattr(rs, "load_report", lambda conn, pid, **kw: fake_report)

        resp = auth_client.get(f"/report/{fake_report.public_id}")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "Candidate records indicate possible retraction information, but the publication identity could not be confirmed." in html
        assert "candidate: retracted (unconfirmed)" in html
        assert "source--positive" not in html

    def test_6_multiple_sources_retracted_for_confirmed_paper(self):
        item = rs._build_item(
            _make_item_row(
                verdict=RETRACTED,
                raw_reference="Confirmed paper 10.1000/ret",
                title="Confirmed Retracted Paper",
                doi="10.1000/ret",
                match_confidence=1.0,
                sources={
                    "crossref": {"found": True, "retracted": True},
                    "openalex": {"found": True, "retracted": True},
                    "retraction_watch": {"found": True, "retracted": True},
                },
            ),
            notices={},
            listings={},
        )
        assert len(item.sources) == 3
        assert all(s.state == "retracted" for s in item.sources)

    def test_7_conflicting_source_responses_on_confirmed_paper(self):
        item = rs._build_item(
            _make_item_row(
                verdict=RETRACTED,
                raw_reference="Confirmed paper 10.1000/ret",
                title="Confirmed Paper",
                doi="10.1000/ret",
                match_confidence=1.0,
                disagreement=True,
                sources={
                    "retraction_watch": {"found": True, "retracted": True},
                    "crossref": {"found": True, "retracted": False},
                },
            ),
            notices={},
            listings={},
        )
        assert item.disagreement is True
        states = {s.label: s.state for s in item.sources}
        assert states["Retraction Watch"] == "retracted"
        assert states["Crossref"] == "no notice recorded"

    def test_8_missing_doi_low_confidence_unverifiable(self):
        assert gate_verdict_on_match(CLEAN, None) == UNVERIFIABLE
        assert gate_verdict_on_match(RETRACTED, 0.45) == UNVERIFIABLE

    def test_9_api_failure_not_treated_as_clean(self):
        rows, cand_rows, has_ret = rs._partition_source_rows(
            {"sources": {"crossref": {"error": "timeout"}, "pubmed": {"found": False}}},
            "10.1000/x",
            identity_confirmed=True,
        )
        assert cand_rows == []
        assert has_ret is False
        states = {r.label: r.state for r in rows}
        assert states["Crossref"] == "unavailable"
        assert states["PubMed"] == "no record of this paper"
