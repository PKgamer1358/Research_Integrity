"""NCBI PubMed E-utilities client.

Authoritative biomedical literature database maintained by NCBI/NLM.
Provides PMID-DOI relationships, publication types (including explicit Retracted
Publication markers), corrections, and bibliographic metadata.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from app.clients.base import HttpClient, RedisRateLimiter, UpstreamError, UpstreamNotFound
from app.matching.doi import normalise_doi

logger = logging.getLogger(__name__)

BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
DEFAULT_RATE_WITHOUT_KEY = 3.0
DEFAULT_RATE_WITH_KEY = 10.0

RETRACTED_PUBTYPES = frozenset({
    "retracted publication",
    "retraction of publication",
})

CONCERN_PUBTYPES = frozenset({
    "expression of concern",
})

CORRECTION_PUBTYPES = frozenset({
    "published erratum",
    "corrected and republished article",
})


@dataclass(frozen=True)
class PubMedArticle:
    """The subset of a PubMed E-utilities record relevant for integrity and matching."""

    pmid: str
    doi: str | None
    title: str | None
    publication_year: int | None
    journal: str | None = None
    issn: str | None = None
    authors: list[str] = field(default_factory=list)
    pub_types: list[str] = field(default_factory=list)
    is_retracted: bool = False
    has_expression_of_concern: bool = False
    has_correction: bool = False


def _extract_doi(article_ids: list[dict[str, Any]]) -> str | None:
    for item in article_ids:
        if isinstance(item, dict) and item.get("idtype") == "doi":
            return normalise_doi(item.get("value"))
    return None


def _parse_esummary_item(pmid: str, raw: dict[str, Any]) -> PubMedArticle:
    title = (raw.get("title") or "").rstrip(".")
    
    # Year extraction from pubdate or sortpubdate
    pub_year = None
    pubdate = raw.get("pubdate") or raw.get("sortpubdate") or ""
    year_match = re.search(r"\b(19\d\d|20\d\d)\b", str(pubdate))
    if year_match:
        try:
            pub_year = int(year_match.group(1))
        except ValueError:
            pub_year = None

    journal = raw.get("source") or raw.get("fulljournalname")
    issn = raw.get("issn") or raw.get("essn")

    authors: list[str] = []
    for a in raw.get("authors") or []:
        if isinstance(a, dict) and a.get("name"):
            authors.append(a["name"])

    article_ids = raw.get("articleids") or []
    doi = _extract_doi(article_ids)

    pub_types_raw = raw.get("pubtype") or []
    if isinstance(pub_types_raw, str):
        pub_types_raw = [pub_types_raw]
    pub_types_lower = [str(pt).lower().strip() for pt in pub_types_raw]

    is_retracted = any(pt in RETRACTED_PUBTYPES for pt in pub_types_lower)
    has_concern = any(pt in CONCERN_PUBTYPES for pt in pub_types_lower)
    has_correction = any(pt in CORRECTION_PUBTYPES for pt in pub_types_lower)

    return PubMedArticle(
        pmid=str(pmid),
        doi=doi,
        title=title or None,
        publication_year=pub_year,
        journal=journal,
        issn=issn,
        authors=authors,
        pub_types=pub_types_lower,
        is_retracted=is_retracted,
        has_expression_of_concern=has_concern,
        has_correction=has_correction,
    )


class PubMedClient:
    """NCBI E-utilities client with rate limiting, retries, and raw archiving."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        email: str | None = None,
        redis_client=None,
        raw_store: Callable[[str, str, Any], Any] | None = None,
        session=None,
    ):
        self._api_key = api_key
        self._email = email
        self._raw_store = raw_store

        rate = DEFAULT_RATE_WITH_KEY if api_key else DEFAULT_RATE_WITHOUT_KEY
        self._http = HttpClient(
            base_url=BASE_URL,
            user_agent=f"ResearchIntegrityChecker/1.0 ({email or 'no-contact'})",
            limiter=RedisRateLimiter(redis_client, "pubmed", rate),
            session=session,
        )

    def _params(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"retmode": "json"}
        if self._api_key:
            params["api_key"] = self._api_key
        if self._email:
            params["email"] = self._email
        if extra:
            params.update(extra)
        return params

    def _archive(self, key: str, payload: Any) -> None:
        if self._raw_store is None:
            return
        try:
            self._raw_store("pubmed", key, payload)
        except Exception as exc:
            logger.warning("failed to archive pubmed payload %s: %s", key, exc)

    def search_by_doi(self, doi: str) -> PubMedArticle | None:
        """Search PubMed by DOI via esearch and retrieve summary."""
        normalised = normalise_doi(doi)
        if normalised is None:
            return None

        search_params = self._params({
            "db": "pubmed",
            "term": f"{normalised}[DOI]",
            "retmax": 1,
        })
        try:
            search_payload = self._http.get("esearch.fcgi", params=search_params)
        except UpstreamNotFound:
            return None

        id_list = (search_payload.get("esearchresult") or {}).get("idlist") or []
        if not id_list:
            return None

        pmid = str(id_list[0])
        return self.get_by_pmid(pmid)

    def get_by_pmid(self, pmid: str) -> PubMedArticle | None:
        """Fetch article summary by PMID."""
        pmid_clean = str(pmid).strip()
        if not pmid_clean.isdigit():
            return None

        summary_params = self._params({
            "db": "pubmed",
            "id": pmid_clean,
        })
        try:
            summary_payload = self._http.get("esummary.fcgi", params=summary_params)
        except UpstreamNotFound:
            return None

        self._archive(f"pmid:{pmid_clean}", summary_payload)
        result = (summary_payload.get("result") or {}).get(pmid_clean)
        if not result or not isinstance(result, dict):
            return None

        return _parse_esummary_item(pmid_clean, result)

    def search_by_title(self, title: str, limit: int = 5) -> list[PubMedArticle]:
        """Search PubMed by title term."""
        title_clean = title.strip().replace('"', '')
        if not title_clean:
            return []

        search_params = self._params({
            "db": "pubmed",
            "term": f"{title_clean}[Title]",
            "retmax": max(1, min(limit, 10)),
        })
        try:
            search_payload = self._http.get("esearch.fcgi", params=search_params)
        except UpstreamNotFound:
            return []

        id_list = (search_payload.get("esearchresult") or {}).get("idlist") or []
        if not id_list:
            return []

        # Batch fetch summaries using comma-separated PMIDs
        summary_params = self._params({
            "db": "pubmed",
            "id": ",".join(id_list),
        })
        try:
            summary_payload = self._http.get("esummary.fcgi", params=summary_params)
        except UpstreamNotFound:
            return []

        self._archive(f"title:{hash(title_clean) & 0xFFFFFFFF:08x}", summary_payload)
        res_dict = summary_payload.get("result") or {}
        articles: list[PubMedArticle] = []
        for pmid in id_list:
            raw = res_dict.get(pmid)
            if raw and isinstance(raw, dict):
                articles.append(_parse_esummary_item(pmid, raw))
        return articles

    def check_retraction(self, doi: str) -> dict[str, Any]:
        """Check retraction status and publication types for a DOI."""
        article = self.search_by_doi(doi)
        if article is None:
            return {
                "found": False,
                "retracted": None,
                "concern": None,
                "pmid": None,
                "pub_types": [],
            }

        return {
            "found": True,
            "retracted": article.is_retracted,
            "concern": article.has_expression_of_concern,
            "pmid": article.pmid,
            "title": article.title,
            "pub_year": article.publication_year,
            "pub_types": article.pub_types,
        }
