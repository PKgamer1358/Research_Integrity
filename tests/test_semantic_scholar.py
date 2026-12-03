"""Unit tests for the Semantic Scholar client."""

from __future__ import annotations

import pytest

from app.clients.semantic_scholar import (
    SemanticScholarClient,
    SemanticScholarPaper,
    _parse_paper,
)


class FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        return self._handler(url, params)


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def test_parse_semantic_scholar_paper():
    raw = {
        "paperId": "abc1234567890",
        "externalIds": {
            "DOI": "10.1371/journal.pone.0211234",
            "PubMed": "30921363",
            "PubMedCentral": "6438608",
        },
        "title": "A statistical analysis study.",
        "venue": "PLoS ONE",
        "year": 2019,
        "authors": [
            {"authorId": "101", "name": "Bland JM"},
            {"authorId": "102", "name": "Altman DG"},
        ],
        "publicationTypes": ["JournalArticle"],
        "referenceCount": 17,
        "citationCount": 42,
        "abstract": "Sample abstract text.",
    }
    paper = _parse_paper(raw)
    assert paper.paper_id == "abc1234567890"
    assert paper.doi == "10.1371/journal.pone.0211234"
    assert paper.pmid == "30921363"
    assert paper.pmcid == "6438608"
    assert paper.title == "A statistical analysis study"
    assert paper.publication_year == 2019
    assert paper.venue == "PLoS ONE"
    assert paper.authors == ["Bland JM", "Altman DG"]
    assert paper.author_ids == ["101", "102"]
    assert paper.reference_count == 17
    assert paper.citation_count == 42


def test_get_paper_by_doi():
    archived = []

    def fake_handler(url, params):
        assert "paper/DOI:10.1234/test.doi" in url
        return FakeResponse(200, {
            "paperId": "s2_id_123",
            "externalIds": {"DOI": "10.1234/test.doi"},
            "title": "Test Title",
            "year": 2021,
        })

    client = SemanticScholarClient(
        api_key="test_s2_key",
        raw_store=lambda src, k, p: archived.append((src, k)),
        session=FakeSession(fake_handler),
    )
    paper = client.get_paper_by_doi("10.1234/test.doi")
    assert paper is not None
    assert paper.paper_id == "s2_id_123"
    assert paper.doi == "10.1234/test.doi"
    assert ("semantic_scholar", "doi:10.1234/test.doi") in archived


def test_get_paper_by_doi_not_found():
    def fake_handler(url, params):
        return FakeResponse(404, {"message": "Paper not found"})

    client = SemanticScholarClient(session=FakeSession(fake_handler))
    paper = client.get_paper_by_doi("10.9999/not.found")
    assert paper is None


def test_search_by_title():
    def fake_handler(url, params):
        assert params["query"] == "Quantum Computing"
        return FakeResponse(200, {
            "total": 1,
            "data": [
                {
                    "paperId": "s2_qc",
                    "title": "Quantum Computing",
                    "year": 2022,
                }
            ],
        })

    client = SemanticScholarClient(session=FakeSession(fake_handler))
    results = client.search_by_title("Quantum Computing")
    assert len(results) == 1
    assert results[0].paper_id == "s2_qc"


def test_get_references_and_citations():
    def fake_handler(url, params):
        if "references" in url:
            return FakeResponse(200, {
                "data": [
                    {"citedPaper": {"paperId": "ref1", "title": "Ref Paper 1"}}
                ]
            })
        elif "citations" in url:
            return FakeResponse(200, {
                "data": [
                    {"citingPaper": {"paperId": "cite1", "title": "Citing Paper 1"}}
                ]
            })
        return FakeResponse(404)

    client = SemanticScholarClient(session=FakeSession(fake_handler))
    refs = client.get_references("my_paper")
    assert len(refs) == 1
    assert refs[0]["paperId"] == "ref1"

    cites = client.get_citations("my_paper")
    assert len(cites) == 1
    assert cites[0]["paperId"] == "cite1"


def test_api_key_header_injection():
    session = FakeSession(lambda u, p: FakeResponse(200, {}))
    client = SemanticScholarClient(api_key="secret_test_key", session=session)
    assert session.headers.get("x-api-key") == "secret_test_key"


def test_env_var_fallback_and_unauthenticated_mode(monkeypatch):
    monkeypatch.delenv("S2_API_KEY", raising=False)
    monkeypatch.delenv("SEMANTIC_SCHOLAR_API_KEY", raising=False)
    s_none = FakeSession(lambda u, p: FakeResponse(200, {}))
    c_none = SemanticScholarClient(session=s_none)
    assert "x-api-key" not in s_none.headers
    assert c_none._api_key is None

    monkeypatch.setenv("S2_API_KEY", "from_s2_env")
    s_env = FakeSession(lambda u, p: FakeResponse(200, {}))
    SemanticScholarClient(session=s_env)
    assert s_env.headers.get("x-api-key") == "from_s2_env"


def test_429_respects_retry_after_and_recovers():
    calls = {"n": 0}
    sleeps = []

    class Resp429(FakeResponse):
        def __init__(self):
            super().__init__(429, {"message": "Too Many Requests"})
            self.headers = {"Retry-After": "2"}

    def handler(url, params):
        calls["n"] += 1
        if calls["n"] == 1:
            return Resp429()
        return FakeResponse(200, {"paperId": "ok123", "title": "Recovered Paper", "externalIds": {"DOI": "10.1000/ok"}})

    client = SemanticScholarClient(session=FakeSession(handler))
    client._http._sleep = lambda d: sleeps.append(d)
    paper = client.get_paper_by_doi("10.1000/ok")
    assert paper is not None
    assert paper.paper_id == "ok123"
    assert sleeps and sleeps[0] >= 2.0


def test_timeout_raises_upstream_unavailable():
    import requests
    from app.clients.base import UpstreamUnavailable

    def timeout_handler(url, params):
        raise requests.exceptions.Timeout("timed out")

    client = SemanticScholarClient(session=FakeSession(timeout_handler))
    with pytest.raises(UpstreamUnavailable):
        client.get_paper_by_doi("10.1000/timeout")


def test_s2_metadata_alone_never_produces_clean_verdict():
    from app.integrity.scoring import UNVERIFIABLE
    from app.integrity.waterfall import RetractionWaterfall
    from app.services.report_service import _partition_source_rows

    class S2OnlyClient:
        def get_paper_by_doi(self, doi):
            from app.clients.semantic_scholar import SemanticScholarPaper
            return SemanticScholarPaper(paper_id="s2_only", doi=doi, title="Normal Paper", publication_year=2022)

    wf = RetractionWaterfall(semantic_scholar_client=S2OnlyClient())
    res = wf.check("10.1000/s2only")
    assert res.verdict == UNVERIFIABLE

    rows, _, _ = _partition_source_rows(res.to_details_json(), "10.1000/s2only", identity_confirmed=True)
    by_label = {r.label: r.state for r in rows}
    assert by_label["Semantic Scholar"] == "indexed (no retraction flag)"
