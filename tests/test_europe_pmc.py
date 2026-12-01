"""Unit tests for the Europe PMC client."""

from __future__ import annotations

import pytest

from app.clients.base import UpstreamError, UpstreamNotFound, UpstreamUnavailable
from app.clients.europe_pmc import EuropePmcClient, EuropePmcPublication, _parse_publication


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


def test_parse_clean_publication():
    raw = {
        "id": "30921363",
        "source": "MED",
        "pmid": "30921363",
        "doi": "10.1371/journal.pone.0211234",
        "title": "A clean statistical paper",
        "pubYear": "2019",
        "journalInfo": {"journal": {"title": "PLOS ONE", "issn": "1932-6203"}},
        "authorList": {"author": [{"lastName": "Bland"}, {"lastName": "Altman"}]},
        "abstractText": "This is a clean abstract.",
        "pubTypeList": {"pubType": ["research-article", "Journal Article"]},
        "citedByCount": 42,
        "hasReferences": "Y",
    }
    pub = _parse_publication(raw)
    assert pub.doi == "10.1371/journal.pone.0211234"
    assert pub.pmid == "30921363"
    assert pub.title == "A clean statistical paper"
    assert pub.publication_year == 2019
    assert pub.venue_name == "PLOS ONE"
    assert pub.venue_issn == "1932-6203"
    assert pub.author_surnames == ["Bland", "Altman"]
    assert pub.is_retracted is False
    assert pub.has_expression_of_concern is False
    assert pub.cited_by_count == 42
    assert pub.has_references is True


def test_parse_retracted_publication_via_pubtype_and_comment_correction():
    raw = {
        "id": "22508774",
        "source": "MED",
        "pmid": "22508774",
        "doi": "10.1001/archdermatol.2012.418",
        "title": "Subungual melanoma: A review",
        "pubYear": "2012",
        "journalInfo": {"journal": {"title": "Arch Dermatol"}},
        "pubTypeList": {"pubType": ["Retracted Publication", "Journal Article"]},
        "commentCorrectionList": {
            "commentCorrection": [
                {
                    "source": "MED",
                    "id": "22556314",
                    "reference": "Arch Dermatol. 2012 Jun;148(6):773",
                    "type": "Retraction in",
                }
            ]
        },
    }
    pub = _parse_publication(raw)
    assert pub.is_retracted is True
    assert len(pub.correction_details) == 1
    assert pub.correction_details[0]["type"] == "Retraction in"


def test_search_by_doi_success():
    archived = []

    def fake_handler(url, params):
        assert "DOI:" in params["query"]
        return FakeResponse(200, {
            "hitCount": 1,
            "resultList": {
                "result": [{
                    "id": "123",
                    "source": "MED",
                    "doi": "10.1234/test.doi",
                    "title": "Test Title",
                    "pubYear": "2021",
                }]
            }
        })

    client = EuropePmcClient(
        raw_store=lambda src, k, p: archived.append((src, k)),
        session=FakeSession(fake_handler),
    )
    pub = client.search_by_doi("10.1234/test.doi")
    assert pub is not None
    assert pub.doi == "10.1234/test.doi"
    assert len(archived) == 1
    assert archived[0] == ("europe_pmc", "doi:10.1234/test.doi")


def test_search_by_doi_not_found():
    def fake_handler(url, params):
        return FakeResponse(200, {"hitCount": 0, "resultList": {"result": []}})

    client = EuropePmcClient(session=FakeSession(fake_handler))
    pub = client.search_by_doi("10.9999/not.found")
    assert pub is None


def test_search_by_pmid():
    def fake_handler(url, params):
        assert "EXT_ID:\"12345678\"" in params["query"]
        return FakeResponse(200, {
            "hitCount": 1,
            "resultList": {
                "result": [{
                    "id": "12345678",
                    "source": "MED",
                    "pmid": "12345678",
                    "title": "PMID Paper",
                }]
            }
        })

    client = EuropePmcClient(session=FakeSession(fake_handler))
    pub = client.search_by_pmid("12345678")
    assert pub is not None
    assert pub.pmid == "12345678"


def test_search_by_title():
    def fake_handler(url, params):
        assert "TITLE:" in params["query"]
        return FakeResponse(200, {
            "hitCount": 2,
            "resultList": {
                "result": [
                    {"id": "1", "title": "Paper 1"},
                    {"id": "2", "title": "Paper 2"},
                ]
            }
        })

    client = EuropePmcClient(session=FakeSession(fake_handler))
    results = client.search_by_title("Statistical methods", limit=2)
    assert len(results) == 2
    assert results[0].title == "Paper 1"


def test_check_retraction_returns_proper_dict():
    def fake_handler(url, params):
        return FakeResponse(200, {
            "hitCount": 1,
            "resultList": {
                "result": [{
                    "id": "1",
                    "doi": "10.1001/retracted",
                    "pubTypeList": {"pubType": ["Retracted Publication"]},
                }]
            }
        })

    client = EuropePmcClient(session=FakeSession(fake_handler))
    res = client.check_retraction("10.1001/retracted")
    assert res["found"] is True
    assert res["retracted"] is True
