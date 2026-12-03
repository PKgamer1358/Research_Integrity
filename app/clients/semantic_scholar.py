"""Semantic Scholar Academic Graph API client.

Retrieves publication metadata, author information, reference lists, citations,
and cross-database identifiers (DOI, PMID, PMCID, CorpusID) from Allen Institute for AI.
Supports optional API key authentication via x-api-key header.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from app.clients.base import HttpClient, RedisRateLimiter, UpstreamError, UpstreamNotFound
from app.matching.doi import normalise_doi

logger = logging.getLogger(__name__)

BASE_URL = "https://api.semanticscholar.org/graph/v1"
DEFAULT_RATE_WITHOUT_KEY = 1.0
DEFAULT_RATE_WITH_KEY = 1.0

STANDARD_FIELDS = (
    "paperId,externalIds,title,venue,year,authors,publicationTypes,"
    "referenceCount,citationCount,abstract"
)


@dataclass(frozen=True)
class SemanticScholarPaper:
    """The subset of a Semantic Scholar paper record relevant for RIC."""

    paper_id: str
    doi: str | None
    title: str | None
    publication_year: int | None
    venue: str | None = None
    authors: list[str] = field(default_factory=list)
    author_ids: list[str] = field(default_factory=list)
    publication_types: list[str] = field(default_factory=list)
    pmid: str | None = None
    pmcid: str | None = None
    reference_count: int = 0
    citation_count: int = 0
    abstract: str | None = None


def _parse_paper(raw: dict[str, Any]) -> SemanticScholarPaper:
    paper_id = str(raw.get("paperId") or "")
    ext_ids = raw.get("externalIds") or {}
    doi = normalise_doi(ext_ids.get("DOI"))
    pmid = ext_ids.get("PubMed")
    pmcid = ext_ids.get("PubMedCentral")

    title = (raw.get("title") or "").rstrip(".")
    pub_year = raw.get("year")
    if pub_year is not None:
        try:
            pub_year = int(pub_year)
        except (ValueError, TypeError):
            pub_year = None

    venue = raw.get("venue")
    authors: list[str] = []
    author_ids: list[str] = []
    for a in raw.get("authors") or []:
        if isinstance(a, dict):
            name = a.get("name")
            if name:
                authors.append(name)
            aid = a.get("authorId")
            if aid:
                author_ids.append(str(aid))

    pub_types_raw = raw.get("publicationTypes") or []
    if isinstance(pub_types_raw, str):
        pub_types_raw = [pub_types_raw]
    pub_types = [str(pt) for pt in pub_types_raw]

    ref_count = int(raw.get("referenceCount") or 0)
    cite_count = int(raw.get("citationCount") or 0)
    abstract = raw.get("abstract")

    return SemanticScholarPaper(
        paper_id=paper_id,
        doi=doi,
        title=title or None,
        publication_year=pub_year,
        venue=venue or None,
        authors=authors,
        author_ids=author_ids,
        publication_types=pub_types,
        pmid=str(pmid) if pmid else None,
        pmcid=str(pmcid) if pmcid else None,
        reference_count=ref_count,
        citation_count=cite_count,
        abstract=abstract,
    )


class SemanticScholarClient:
    """Semantic Scholar Academic Graph client with rate limiting, retries, and archiving."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        redis_client=None,
        raw_store: Callable[[str, str, Any], Any] | None = None,
        session=None,
    ):
        raw_key = api_key or os.environ.get("S2_API_KEY") or os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
        self._api_key = raw_key.strip() if isinstance(raw_key, str) and raw_key.strip() else None
        self._raw_store = raw_store

        rate = DEFAULT_RATE_WITH_KEY if self._api_key else DEFAULT_RATE_WITHOUT_KEY
        self._http = HttpClient(
            base_url=BASE_URL,
            user_agent="ResearchIntegrityChecker/1.0",
            limiter=RedisRateLimiter(redis_client, "semanticscholar", rate),
            session=session,
        )
        if self._api_key:
            self._http._session.headers.update({"x-api-key": self._api_key})

    def _archive(self, key: str, payload: Any) -> None:
        if self._raw_store is None:
            return
        try:
            self._raw_store("semantic_scholar", key, payload)
        except Exception as exc:
            logger.warning("failed to archive semantic_scholar payload %s: %s", key, exc)

    def get_paper_by_doi(self, doi: str, *, fields: str = STANDARD_FIELDS) -> SemanticScholarPaper | None:
        """Fetch paper metadata by DOI."""
        normalised = normalise_doi(doi)
        if normalised is None:
            return None

        try:
            payload = self._http.get(f"paper/DOI:{normalised}", params={"fields": fields})
        except UpstreamNotFound:
            return None

        self._archive(f"doi:{normalised}", payload)
        if not payload or not isinstance(payload, dict) or not payload.get("paperId"):
            return None

        return _parse_paper(payload)

    def get_paper_by_id(self, paper_id: str, *, fields: str = STANDARD_FIELDS) -> SemanticScholarPaper | None:
        """Fetch paper metadata by Semantic Scholar paperId or external prefix."""
        pid_clean = paper_id.strip()
        if not pid_clean:
            return None

        try:
            payload = self._http.get(f"paper/{pid_clean}", params={"fields": fields})
        except UpstreamNotFound:
            return None

        self._archive(f"id:{pid_clean}", payload)
        if not payload or not isinstance(payload, dict) or not payload.get("paperId"):
            return None

        return _parse_paper(payload)

    def search_by_title(self, title: str, limit: int = 5, *, fields: str = STANDARD_FIELDS) -> list[SemanticScholarPaper]:
        """Search papers by title query."""
        title_clean = title.strip().replace('"', '')
        if not title_clean:
            return []

        params = {
            "query": title_clean,
            "fields": fields,
            "limit": max(1, min(limit, 10)),
        }
        try:
            payload = self._http.get("paper/search", params=params)
        except UpstreamNotFound:
            return []

        self._archive(f"title:{hash(title_clean) & 0xFFFFFFFF:08x}", payload)
        data = payload.get("data") or []
        return [_parse_paper(item) for item in data if isinstance(item, dict) and item.get("paperId")]

    def get_references_paginated(
        self, paper_id: str, *, max_results: int = 100
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Retrieve references with pagination, distinguishing publisher elision from errors."""
        pid_clean = paper_id.strip()
        if not pid_clean or max_results < 1:
            return [], {"elided": False}

        results: list[dict[str, Any]] = []
        offset = 0
        elided = False
        disclaimer = None
        page_limit = min(100, max_results)

        while len(results) < max_results:
            params = {
                "fields": "citedPaper.paperId,citedPaper.externalIds,citedPaper.title,citedPaper.year,citedPaper.venue,citedPaper.authors",
                "limit": page_limit,
                "offset": offset,
            }
            try:
                payload = self._http.get(f"paper/{pid_clean}/references", params=params)
            except UpstreamNotFound:
                break

            self._archive(f"refs:{pid_clean}:off{offset}", payload)
            citing_info = payload.get("citingPaperInfo") or {}
            if isinstance(citing_info, dict):
                disc = (citing_info.get("openAccessPdf") or {}).get("disclaimer") or ""
                if "elided" in disc.lower() and payload.get("data") is None:
                    elided = True
                    disclaimer = disc
                    break

            data = payload.get("data")
            if not isinstance(data, list) or not data:
                break

            for item in data:
                if isinstance(item, dict) and isinstance(item.get("citedPaper"), dict):
                    cp = dict(item["citedPaper"])
                    ext = cp.get("externalIds") or {}
                    cp.setdefault("doi", normalise_doi(ext.get("DOI")) if isinstance(ext, dict) else None)
                    results.append(cp)
                    if len(results) >= max_results:
                        break

            next_offset = payload.get("next")
            if next_offset is None or int(next_offset) <= offset or len(data) < page_limit:
                break
            offset = int(next_offset)

        return results, {"elided": elided, "disclaimer": disclaimer}

    def get_citations_paginated(
        self, paper_id: str, *, max_results: int = 100
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Retrieve incoming citing papers with pagination, propagating UpstreamError."""
        pid_clean = paper_id.strip()
        if not pid_clean or max_results < 1:
            return [], {"elided": False}

        results: list[dict[str, Any]] = []
        offset = 0
        page_limit = min(100, max_results)

        while len(results) < max_results:
            params = {
                "fields": "citingPaper.paperId,citingPaper.externalIds,citingPaper.title,citingPaper.year,citingPaper.venue,citingPaper.authors",
                "limit": page_limit,
                "offset": offset,
            }
            try:
                payload = self._http.get(f"paper/{pid_clean}/citations", params=params)
            except UpstreamNotFound:
                break

            self._archive(f"cites:{pid_clean}:off{offset}", payload)
            data = payload.get("data")
            if not isinstance(data, list) or not data:
                break

            for item in data:
                if isinstance(item, dict) and isinstance(item.get("citingPaper"), dict):
                    cp = dict(item["citingPaper"])
                    ext = cp.get("externalIds") or {}
                    cp.setdefault("doi", normalise_doi(ext.get("DOI")) if isinstance(ext, dict) else None)
                    results.append(cp)
                    if len(results) >= max_results:
                        break

            next_offset = payload.get("next")
            if next_offset is None or int(next_offset) <= offset or len(data) < page_limit:
                break
            offset = int(next_offset)

        return results, {"elided": False}

    def get_references(self, paper_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Retrieve references cited by this paper."""
        pid_clean = paper_id.strip()
        if not pid_clean:
            return []

        params = {
            "fields": "citedPaper.paperId,citedPaper.externalIds,citedPaper.title,citedPaper.year",
            "limit": max(1, min(limit, 100)),
        }
        try:
            payload = self._http.get(f"paper/{pid_clean}/references", params=params)
        except UpstreamNotFound:
            return []
        except UpstreamError as exc:
            logger.warning("semantic scholar references error for %s: %s", pid_clean, exc)
            return []

        self._archive(f"refs:{pid_clean}", payload)
        data = payload.get("data") or []
        references: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, dict) and item.get("citedPaper"):
                cp = dict(item["citedPaper"])
                ext = cp.get("externalIds") or {}
                if isinstance(ext, dict) and not cp.get("doi"):
                    cp["doi"] = normalise_doi(ext.get("DOI"))
                references.append(cp)
        return references

    def get_citations(self, paper_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Retrieve papers that cite this paper."""
        pid_clean = paper_id.strip()
        if not pid_clean:
            return []

        params = {
            "fields": "citingPaper.paperId,citingPaper.externalIds,citingPaper.title,citingPaper.year",
            "limit": max(1, min(limit, 100)),
        }
        try:
            payload = self._http.get(f"paper/{pid_clean}/citations", params=params)
        except UpstreamNotFound:
            return []
        except UpstreamError as exc:
            logger.warning("semantic scholar citations error for %s: %s", pid_clean, exc)
            return []

        self._archive(f"cites:{pid_clean}", payload)
        data = payload.get("data") or []
        citations: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, dict) and item.get("citingPaper"):
                cp = dict(item["citingPaper"])
                ext = cp.get("externalIds") or {}
                if isinstance(ext, dict) and not cp.get("doi"):
                    cp["doi"] = normalise_doi(ext.get("DOI"))
                citations.append(cp)
        return citations
