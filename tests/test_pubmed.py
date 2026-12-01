"""Unit tests for the PubMed / NCBI E-utilities client."""

from __future__ import annotations

import pytest

from app.clients.pubmed import PubMedArticle, PubMedClient, _parse_esummary_item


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


def test_parse_clean_pubmed_article():
    raw = {
        "title": "A clean biomedical study.",
        "pubdate": "2020 Jan 15",
        "source": "J Biol Chem",
        "issn": "0021-9258",
        "authors": [{"name": "Smith J"}, {"name": "Doe A"}],
        "articleids": [
            {"idtype": "pubmed", "value": "12345678"},
            {"idtype": "doi", "value": "10.1074/jbc.M123.456"},
        ],
        "pubtype": ["Journal Article"],
    }
    art = _parse_esummary_item("12345678", raw)
    assert art.pmid == "12345678"
    assert art.doi == "10.1074/jbc.m123.456"
    assert art.title == "A clean biomedical study"
    assert art.publication_year == 2020
    assert art.journal == "J Biol Chem"
    assert art.issn == "0021-9258"
    assert art.authors == ["Smith J", "Doe A"]
    assert art.is_retracted is False
    assert art.has_expression_of_concern is False


def test_parse_retracted_pubmed_article():
    raw = {
        "title": "Retracted paper title",
        "pubdate": "2018",
        "pubtype": ["Journal Article", "Retracted Publication"],
        "articleids": [{"idtype": "doi", "value": "10.1001/retracted.2018"}],
    }
    art = _parse_esummary_item("99999999", raw)
    assert art.is_retracted is True
    assert "retracted publication" in art.pub_types


def test_search_by_doi_success():
    archived = []

    def fake_handler(url, params):
        if "esearch.fcgi" in url:
            assert "10.1234/test.doi[DOI]" in params["term"]
            return FakeResponse(200, {
                "esearchresult": {"idlist": ["55555"]}
            })
        elif "esummary.fcgi" in url:
            assert params["id"] == "55555"
            return FakeResponse(200, {
                "result": {
                    "55555": {
                        "title": "Paper 55555",
                        "pubdate": "2021",
                        "articleids": [{"idtype": "doi", "value": "10.1234/test.doi"}],
                        "pubtype": ["Journal Article"],
                    }
                }
            })
        return FakeResponse(404)

    client = PubMedClient(
        raw_store=lambda src, k, p: archived.append((src, k)),
        session=FakeSession(fake_handler),
    )
    art = client.search_by_doi("10.1234/test.doi")
    assert art is not None
    assert art.pmid == "55555"
    assert art.doi == "10.1234/test.doi"
    assert ("pubmed", "pmid:55555") in archived


def test_search_by_doi_not_found():
    def fake_handler(url, params):
        return FakeResponse(200, {"esearchresult": {"idlist": []}})

    client = PubMedClient(session=FakeSession(fake_handler))
    art = client.search_by_doi("10.9999/not.in.pubmed")
    assert art is None


def test_get_by_pmid():
    def fake_handler(url, params):
        return FakeResponse(200, {
            "result": {
                "1234": {
                    "title": "Direct PMID lookup",
                    "pubdate": "2019",
                    "pubtype": ["Journal Article"],
                }
            }
        })

    client = PubMedClient(session=FakeSession(fake_handler))
    art = client.get_by_pmid("1234")
    assert art is not None
    assert art.title == "Direct PMID lookup"


def test_check_retraction():
    def fake_handler(url, params):
        if "esearch" in url:
            return FakeResponse(200, {"esearchresult": {"idlist": ["777"]}})
        return FakeResponse(200, {
            "result": {
                "777": {
                    "title": "Retracted work",
                    "pubtype": ["Retracted Publication"],
                }
            }
        })

    client = PubMedClient(session=FakeSession(fake_handler))
    check = client.check_retraction("10.1234/retracted")
    assert check["found"] is True
    assert check["retracted"] is True
    assert check["pmid"] == "777"
