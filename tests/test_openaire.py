"""Unit tests for the OpenAIRE client."""

from __future__ import annotations

import pytest

from app.clients.openaire import OpenAireClient, OpenAirePublication, _parse_openaire_result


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


def test_parse_openaire_result():
    raw = {
        "metadata": {
            "oaf:entity": {
                "oaf:result": {
                    "originalId": "oai:12345",
                    "pid": [{"@classid": "doi", "$": "10.1371/journal.pone.0211234"}],
                    "title": [{"@classid": "main title", "$": "A study on visualizations"}],
                    "dateofacceptance": {"$": "2019-03-27"},
                    "journal": {"$": "PLOS ONE", "@eissn": "1932-6203"},
                    "bestaccessright": {"@classid": "OPEN"},
                    "openaccesscolor": {"$": "gold"},
                    "isindiamondjournal": {"$": "false"},
                    "context": [{"@label": "European Commission | Horizon 2020"}],
                }
            }
        }
    }
    pub = _parse_openaire_result(raw)
    assert pub is not None
    assert pub.openaire_id == "oai:12345"
    assert pub.doi == "10.1371/journal.pone.0211234"
    assert pub.title == "A study on visualizations"
    assert pub.publication_year == 2019
    assert pub.venue_name == "PLOS ONE"
    assert pub.venue_issn == "1932-6203"
    assert pub.access_mode == "OPEN"
    assert pub.open_access_color == "gold"
    assert "European Commission | Horizon 2020" in pub.project_grants
    assert pub.title_signals_retraction is False


def test_parse_openaire_retracted_title():
    raw = {
        "metadata": {
            "oaf:entity": {
                "oaf:result": {
                    "originalId": "oai:9999",
                    "title": [{"@classid": "main title", "$": "RETRACTED: Burn analysis"}],
                }
            }
        }
    }
    pub = _parse_openaire_result(raw)
    assert pub is not None
    assert pub.title_signals_retraction is True


def test_search_by_doi_success():
    archived = []

    def fake_handler(url, params):
        assert params["doi"] == "10.1234/test.doi"
        return FakeResponse(200, {
            "response": {
                "results": {
                    "result": [
                        {
                            "metadata": {
                                "oaf:entity": {
                                    "oaf:result": {
                                        "originalId": "openaire_123",
                                        "pid": [{"@classid": "doi", "$": "10.1234/test.doi"}],
                                        "title": [{"@classid": "main title", "$": "Test Paper"}],
                                    }
                                }
                            }
                        }
                    ]
                }
            }
        })

    client = OpenAireClient(
        raw_store=lambda src, k, p: archived.append((src, k)),
        session=FakeSession(fake_handler),
    )
    pub = client.search_by_doi("10.1234/test.doi")
    assert pub is not None
    assert pub.openaire_id == "openaire_123"
    assert pub.doi == "10.1234/test.doi"
    assert ("openaire", "doi:10.1234/test.doi") in archived


def test_search_by_doi_not_found():
    def fake_handler(url, params):
        return FakeResponse(200, {
            "response": {"results": {"result": []}}
        })

    client = OpenAireClient(session=FakeSession(fake_handler))
    pub = client.search_by_doi("10.9999/not.found")
    assert pub is None
