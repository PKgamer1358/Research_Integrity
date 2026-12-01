"""Europe PMC REST API client.

Authoritative biological and biomedical literature database from EMBL-EBI.
Provides publication metadata, abstracts, references, citations, and explicit
retraction/correction comment-correction relationships.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from app.clients.base import HttpClient, RedisRateLimiter, UpstreamError, UpstreamNotFound
from app.matching.doi import normalise_doi

logger = logging.getLogger(__name__)

BASE_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest"
DEFAULT_REQUESTS_PER_SECOND = 5.0

# Terms in pubTypeList that signal retraction or concern
RETRACTION_PUB_TYPES = frozenset({
    "retracted publication",
    "retraction of publication",
})

CONCERN_PUB_TYPES = frozenset({
    "expression of concern",
})

CORRECTION_PUB_TYPES = frozenset({
    "erratum",
    "published erratum",
    "corrected and republished article",
})


@dataclass(frozen=True)
class EuropePmcPublication:
    """The subset of a Europe PMC record relevant for integrity and matching."""

    id: str
    source: str
    doi: str | None
    pmid: str | None
    pmcid: str | None
    title: str | None
    publication_year: int | None
    venue_name: str | None = None
    venue_issn: str | None = None
    author_surnames: list[str] = field(default_factory=list)
    abstract_text: str | None = None
    pub_types: list[str] = field(default_factory=list)
    is_retracted: bool = False
    has_expression_of_concern: bool = False
    has_correction: bool = False
    correction_details: list[dict[str, Any]] = field(default_factory=list)
    cited_by_count: int = 0
    has_references: bool = False


def _parse_publication(raw: dict[str, Any]) -> EuropePmcPublication:
    """Parse a single Europe PMC JSON result item into a typed publication."""
    ext_id = str(raw.get("id") or "")
    src = str(raw.get("source") or "MED")
    doi = normalise_doi(raw.get("doi"))
    pmid = raw.get("pmid")
    pmcid = raw.get("pmcid")
    title = (raw.get("title") or "").rstrip(".")

    # Publication year
    pub_year_raw = raw.get("pubYear")
    pub_year = None
    if pub_year_raw:
        try:
            pub_year = int(pub_year_raw)
        except (ValueError, TypeError):
            pub_year = None

    # Venue & ISSN
    journal_info = raw.get("journalInfo") or {}
    journal = journal_info.get("journal") or {}
    venue_name = journal.get("title")
    venue_issn = journal.get("issn") or journal.get("essn")

    # Authors
    author_surnames: list[str] = []
    author_list = (raw.get("authorList") or {}).get("author") or []
    for a in author_list:
        if isinstance(a, dict):
            last_name = a.get("lastName")
            if last_name:
                author_surnames.append(last_name)
    if not author_surnames and raw.get("authorString"):
        for part in raw["authorString"].split(","):
            token = part.strip().split()
            if token:
                author_surnames.append(token[0])

    abstract_text = raw.get("abstractText")

    # Pub types
    pub_types_raw = (raw.get("pubTypeList") or {}).get("pubType") or []
    if isinstance(pub_types_raw, str):
        pub_types_raw = [pub_types_raw]
    pub_types_lower = [str(pt).lower().strip() for pt in pub_types_raw]

    # Comment & Corrections
    cc_list_raw = (raw.get("commentCorrectionList") or {}).get("commentCorrection") or []
    if isinstance(cc_list_raw, dict):
        cc_list_raw = [cc_list_raw]
    
    correction_details: list[dict[str, Any]] = []
    retraction_in_cc = False
    concern_in_cc = False
    correction_in_cc = False

    for cc in cc_list_raw:
        if not isinstance(cc, dict):
            continue
        cc_type = (cc.get("type") or "").strip()
        cc_type_lower = cc_type.lower()
        detail = {
            "type": cc_type,
            "id": cc.get("id"),
            "source": cc.get("source"),
            "reference": cc.get("reference"),
        }
        correction_details.append(detail)

        if "retraction in" in cc_type_lower or "retraction of" in cc_type_lower:
            retraction_in_cc = True
        elif "expression of concern" in cc_type_lower:
            concern_in_cc = True
        elif "erratum" in cc_type_lower or "correction" in cc_type_lower:
            correction_in_cc = True

    is_retracted = retraction_in_cc or any(pt in RETRACTION_PUB_TYPES for pt in pub_types_lower)
    has_concern = concern_in_cc or any(pt in CONCERN_PUB_TYPES for pt in pub_types_lower)
    has_correction = correction_in_cc or any(pt in CORRECTION_PUB_TYPES for pt in pub_types_lower)

    cited_by_count = int(raw.get("citedByCount") or 0)
    has_refs = raw.get("hasReferences") == "Y"

    return EuropePmcPublication(
        id=ext_id,
        source=src,
        doi=doi,
        pmid=str(pmid) if pmid else None,
        pmcid=str(pmcid) if pmcid else None,
        title=title or None,
        publication_year=pub_year,
        venue_name=venue_name,
        venue_issn=venue_issn,
        author_surnames=author_surnames,
        abstract_text=abstract_text,
        pub_types=pub_types_lower,
        is_retracted=is_retracted,
        has_expression_of_concern=has_concern,
        has_correction=has_correction,
        correction_details=correction_details,
        cited_by_count=cited_by_count,
        has_references=has_refs,
    )


class EuropePmcClient:
    """Europe PMC REST client with rate limiting, retry policy, and MongoDB archiving."""

    def __init__(
        self,
        *,
        redis_client=None,
        raw_store: Callable[[str, str, Any], Any] | None = None,
        requests_per_second: float = DEFAULT_REQUESTS_PER_SECOND,
        timeout: float = 3.5,
        session=None,
    ):
        self._raw_store = raw_store
        self._http = HttpClient(
            base_url=BASE_URL,
            user_agent="ResearchIntegrityChecker/1.0 (https://github.com/research-integrity-checker)",
            limiter=RedisRateLimiter(redis_client, "europepmc", requests_per_second),
            timeout=timeout,
            session=session,
        )

    def _archive(self, key: str, payload: Any) -> None:
        if self._raw_store is None:
            return
        try:
            self._raw_store("europe_pmc", key, payload)
        except Exception as exc:
            logger.warning("failed to archive europe_pmc payload %s: %s", key, exc)

    def search_by_doi(self, doi: str, *, raise_on_error: bool = False) -> EuropePmcPublication | None:
        """Fetch publication by DOI."""
        normalised = normalise_doi(doi)
        if normalised is None:
            return None

        params = {
            "query": f'DOI:"{normalised}"',
            "format": "json",
            "resultType": "core",
            "pageSize": 1,
        }
        try:
            payload = self._http.get("search", params=params)
        except UpstreamNotFound:
            return None
        except UpstreamError:
            if raise_on_error:
                raise
            return None

        self._archive(f"doi:{normalised}", payload)
        result_list = (payload.get("resultList") or {}).get("result") or []
        if not result_list:
            return None
        return _parse_publication(result_list[0])

    def search_by_pmid(self, pmid: str) -> EuropePmcPublication | None:
        """Fetch publication by PubMed ID (PMID)."""
        pmid_clean = str(pmid).strip()
        if not pmid_clean.isdigit():
            return None

        params = {
            "query": f'EXT_ID:"{pmid_clean}" AND SRC:MED',
            "format": "json",
            "resultType": "core",
            "pageSize": 1,
        }
        try:
            payload = self._http.get("search", params=params)
        except (UpstreamNotFound, UpstreamError):
            return None

        self._archive(f"pmid:{pmid_clean}", payload)
        result_list = (payload.get("resultList") or {}).get("result") or []
        if not result_list:
            return None
        return _parse_publication(result_list[0])

    def search_by_title(self, title: str, limit: int = 5) -> list[EuropePmcPublication]:
        """Bibliographic candidate search by title."""
        title_clean = title.strip().replace('"', '')
        if not title_clean:
            return []

        params = {
            "query": f'TITLE:"{title_clean}"',
            "format": "json",
            "resultType": "core",
            "pageSize": max(1, min(limit, 10)),
        }
        try:
            payload = self._http.get("search", params=params)
        except (UpstreamNotFound, UpstreamError):
            return []

        self._archive(f"title:{hash(title_clean) & 0xFFFFFFFF:08x}", payload)
        result_list = (payload.get("resultList") or {}).get("result") or []
        return [_parse_publication(item) for item in result_list]

    def check_retraction(self, doi: str) -> dict[str, Any]:
        """Check retraction status and notice details for a DOI."""
        pub = self.search_by_doi(doi)
        if pub is None:
            return {
                "found": False,
                "retracted": None,
                "concern": None,
                "notices": [],
                "pmid": None,
            }

        return {
            "found": True,
            "retracted": pub.is_retracted,
            "concern": pub.has_expression_of_concern,
            "notices": pub.correction_details,
            "pmid": pub.pmid,
            "title": pub.title,
            "pub_year": pub.publication_year,
            "pub_types": pub.pub_types,
        }

    def get_references(self, source: str, ext_id: str) -> list[dict[str, Any]]:
        """Retrieve reference list for a publication."""
        try:
            return self.get_references_paginated(source, ext_id, max_results=50)
        except UpstreamError as exc:
            logger.warning("europe_pmc references error for %s/%s: %s", source, ext_id, exc)
            return []

    def get_references_paginated(
        self, source: str, ext_id: str, *, max_results: int = 100
    ) -> list[dict[str, Any]]:
        """Retrieve paginated outgoing references, propagating UpstreamError on transport/5xx failure."""
        results: list[dict[str, Any]] = []
        page = 1
        page_size = min(50, max(1, max_results))
        while len(results) < max_results:
            try:
                payload = self._http.get(
                    f"{source}/{ext_id}/references",
                    params={"format": "json", "page": page, "pageSize": page_size},
                )
            except UpstreamNotFound:
                break
            self._archive(f"refs:{source}:{ext_id}:p{page}", payload)
            items = (payload.get("referenceList") or {}).get("reference") or []
            if not items:
                break
            results.extend(items[: max_results - len(results)])
            hit_count = int(payload.get("hitCount") or 0)
            if len(items) < page_size or page * page_size >= hit_count:
                break
            page += 1
        return results

    def get_citations(self, source: str, ext_id: str) -> list[dict[str, Any]]:
        """Retrieve citing papers for a publication."""
        try:
            return self.get_citations_paginated(source, ext_id, max_results=50)
        except UpstreamError as exc:
            logger.warning("europe_pmc citations error for %s/%s: %s", source, ext_id, exc)
            return []

    def get_citations_paginated(
        self, source: str, ext_id: str, *, max_results: int = 100
    ) -> list[dict[str, Any]]:
        """Retrieve paginated incoming citing papers, propagating UpstreamError on failure."""
        results: list[dict[str, Any]] = []
        page = 1
        page_size = min(50, max(1, max_results))
        while len(results) < max_results:
            try:
                payload = self._http.get(
                    f"{source}/{ext_id}/citations",
                    params={"format": "json", "page": page, "pageSize": page_size},
                )
            except UpstreamNotFound:
                break
            self._archive(f"cites:{source}:{ext_id}:p{page}", payload)
            items = (payload.get("citationList") or {}).get("citation") or []
            if not items:
                break
            results.extend(items[: max_results - len(results)])
            hit_count = int(payload.get("hitCount") or 0)
            if len(items) < page_size or page * page_size >= hit_count:
                break
            page += 1
        return results
