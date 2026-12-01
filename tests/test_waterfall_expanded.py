"""Tests for the expanded multi-source Retraction Waterfall."""

from __future__ import annotations

import pytest

from app.clients.base import UpstreamUnavailable
from app.integrity.scoring import CLEAN, CONCERN, RETRACTED, UNVERIFIABLE
from app.integrity.waterfall import (
    RetractionWaterfall,
    SOURCE_CROSSREF,
    SOURCE_EUROPE_PMC,
    SOURCE_MIRROR,
    SOURCE_OPENALEX,
    SOURCE_PUBMED,
    SOURCE_SEMANTIC_SCHOLAR,
)


class MockEuropePmc:
    def __init__(self, *, retracted=False, concern=False, found=True, explode=False):
        self._retracted = retracted
        self._concern = concern
        self._found = found
        self._explode = explode

    def check_retraction(self, doi):
        if self._explode:
            raise UpstreamUnavailable("Europe PMC 503 error")
        return {
            "found": self._found,
            "retracted": self._retracted,
            "concern": self._concern,
            "pmid": "11111",
            "notices": [{"type": "Retraction in"}] if self._retracted else [],
        }


class MockPubMed:
    def __init__(self, *, retracted=False, concern=False, found=True, explode=False):
        self._retracted = retracted
        self._concern = concern
        self._found = found
        self._explode = explode

    def check_retraction(self, doi):
        if self._explode:
            raise UpstreamUnavailable("PubMed 500 error")
        return {
            "found": self._found,
            "retracted": self._retracted,
            "concern": self._concern,
            "pmid": "22222",
            "pub_types": ["Retracted Publication"] if self._retracted else ["Journal Article"],
        }


class MockSemanticScholar:
    def __init__(self, *, title="Normal Title", found=True):
        self._title = title
        self._found = found

    def get_paper_by_doi(self, doi):
        if not self._found:
            return None
        from app.clients.semantic_scholar import SemanticScholarPaper
        return SemanticScholarPaper(
            paper_id="s2_123",
            doi=doi,
            title=self._title,
            publication_year=2021,
            citation_count=10,
        )


def test_europe_pmc_positive_retraction_wins():
    waterfall = RetractionWaterfall(
        europe_pmc_client=MockEuropePmc(retracted=True),
        pubmed_client=MockPubMed(retracted=False),
    )
    res = waterfall.check("10.1234/test", mirror_notices=[])
    assert res.verdict == RETRACTED
    assert res.disagreement is True
    assert res.sources[SOURCE_EUROPE_PMC].says_retracted is True


def test_pubmed_expression_of_concern():
    waterfall = RetractionWaterfall(
        europe_pmc_client=MockEuropePmc(retracted=False, concern=False),
        pubmed_client=MockPubMed(retracted=False, concern=True),
    )
    res = waterfall.check("10.1234/test", mirror_notices=[])
    assert res.verdict == CONCERN
    assert res.sources[SOURCE_PUBMED].says_concern is True


def test_all_sources_clean_yields_clean():
    waterfall = RetractionWaterfall(
        europe_pmc_client=MockEuropePmc(retracted=False),
        pubmed_client=MockPubMed(retracted=False),
        semantic_scholar_client=MockSemanticScholar(title="Clean Paper"),
    )
    res = waterfall.check("10.1234/clean", mirror_notices=[])
    assert res.verdict == CLEAN
    assert res.disagreement is False


def test_metadata_presence_in_s2_alone_does_not_produce_clean():
    waterfall = RetractionWaterfall(
        europe_pmc_client=MockEuropePmc(found=False),
        pubmed_client=MockPubMed(found=False),
        semantic_scholar_client=MockSemanticScholar(found=True),
    )
    res = waterfall.check("10.1234/unknown", mirror_notices=[])
    assert res.verdict == UNVERIFIABLE
    assert res.sources[SOURCE_SEMANTIC_SCHOLAR].found is True
    assert res.sources[SOURCE_SEMANTIC_SCHOLAR].retracted is None


def test_upstream_failures_handled_gracefully():
    waterfall = RetractionWaterfall(
        europe_pmc_client=MockEuropePmc(explode=True),
        pubmed_client=MockPubMed(explode=True),
    )
    res = waterfall.check("10.1234/error", mirror_notices=[])
    assert res.verdict == UNVERIFIABLE
    assert res.sources[SOURCE_EUROPE_PMC].answered is False
    assert res.sources[SOURCE_PUBMED].answered is False
