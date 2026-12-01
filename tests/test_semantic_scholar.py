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
