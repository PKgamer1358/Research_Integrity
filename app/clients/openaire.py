"""OpenAIRE Graph API client.

Retrieves publication metadata, European Research Council / Horizon project grants,
Open Access color classification (Gold, Green, Hybrid, Bronze), and repository links.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from app.clients.base import HttpClient, RedisRateLimiter, UpstreamError, UpstreamNotFound
from app.matching.doi import normalise_doi

logger = logging.getLogger(__name__)

BASE_URL = "https://api.openaire.eu/search"
DEFAULT_RATE = 2.0


@dataclass(frozen=True)
class OpenAirePublication:
    """The subset of an OpenAIRE response relevant for provenance and open access."""

    openaire_id: str
    doi: str | None
    title: str | None
    publication_year: int | None
    venue_name: str | None = None
    venue_issn: str | None = None
    publisher: str | None = None
    access_mode: str | None = None       # e.g. "OPEN", "CLOSED", "RESTRICTED"
    open_access_color: str | None = None # e.g. "gold", "green", "hybrid"
    is_diamond_journal: bool = False
    project_grants: list[str] = field(default_factory=list)
    title_signals_retraction: bool = False


def _parse_openaire_result(raw: dict[str, Any]) -> OpenAirePublication | None:
    metadata = raw.get("metadata") or {}
    entity = metadata.get("oaf:entity") or {}
    result = entity.get("oaf:result") or {}
    if not result:
        return None

    openaire_id = str(result.get("originalId") or "")
    
    # PID / DOI extraction
    doi = None
    pids = result.get("pid") or []
    if isinstance(pids, dict):
        pids = [pids]
    for p in pids:
        if isinstance(p, dict) and p.get("@classid") == "doi":
            doi = normalise_doi(p.get("$"))
            break

    # Titles
    titles = result.get("title") or []
    if isinstance(titles, dict):
        titles = [titles]
    title_text = None
    title_signals_retraction = False
    for t in titles:
        if isinstance(t, dict):
            val = t.get("$") or ""
            if val.upper().startswith("RETRACTED"):
                title_signals_retraction = True
            if not title_text and t.get("@classid") == "main title":
                title_text = val
    if not title_text and titles and isinstance(titles[0], dict):
        title_text = titles[0].get("$")

    # Year
    pub_year = None
    date_acc = result.get("dateofacceptance") or {}
    date_str = date_acc.get("$") if isinstance(date_acc, dict) else str(date_acc)
    if date_str and len(date_str) >= 4 and date_str[:4].isdigit():
        pub_year = int(date_str[:4])

    # Journal / Venue
    journal = result.get("journal") or {}
    venue_name = journal.get("$") if isinstance(journal, dict) else None
    venue_issn = journal.get("@eissn") or journal.get("@issn") if isinstance(journal, dict) else None

    # Publisher
    publisher = None
    pub_field = result.get("publisher") or {}
    if isinstance(pub_field, dict):
        publisher = pub_field.get("$")

    # Access modes
    access_mode = None
    access_right = result.get("bestaccessright") or {}
    if isinstance(access_right, dict):
        access_mode = access_right.get("@classid")

    oa_color = None
    color_field = result.get("openaccesscolor") or {}
    if isinstance(color_field, dict):
        oa_color = color_field.get("$")

    is_diamond = False
    diamond_field = result.get("isindiamondjournal") or {}
    if isinstance(diamond_field, dict):
        is_diamond = str(diamond_field.get("$")).lower() == "true"

    # Context / Grants
    grants: list[str] = []
    contexts = result.get("context") or []
    if isinstance(contexts, dict):
        contexts = [contexts]
    for ctx in contexts:
        if isinstance(ctx, dict) and ctx.get("@label"):
            grants.append(str(ctx["@label"]))

    return OpenAirePublication(
        openaire_id=openaire_id,
        doi=doi,
        title=title_text,
        publication_year=pub_year,
        venue_name=venue_name,
        venue_issn=venue_issn,
        publisher=publisher,
        access_mode=access_mode,
        open_access_color=oa_color,
        is_diamond_journal=is_diamond,
        project_grants=grants,
        title_signals_retraction=title_signals_retraction,
    )


class OpenAireClient:
    """OpenAIRE Graph search client with rate limiting and raw archiving."""

    def __init__(
        self,
        *,
        redis_client=None,
        raw_store: Callable[[str, str, Any], Any] | None = None,
        session=None,
    ):
        self._raw_store = raw_store
        self._http = HttpClient(
            base_url=BASE_URL,
            user_agent="ResearchIntegrityChecker/1.0",
            limiter=RedisRateLimiter(redis_client, "openaire", DEFAULT_RATE),
            session=session,
        )

    def _archive(self, key: str, payload: Any) -> None:
        if self._raw_store is None:
            return
        try:
            self._raw_store("openaire", key, payload)
        except Exception as exc:
            logger.warning("failed to archive openaire payload %s: %s", key, exc)

    def search_by_doi(self, doi: str) -> OpenAirePublication | None:
        """Search OpenAIRE publication by DOI."""
        normalised = normalise_doi(doi)
        if normalised is None:
            return None

        params = {
            "doi": normalised,
            "format": "json",
            "size": 1,
        }
        try:
            payload = self._http.get("publications", params=params)
        except UpstreamNotFound:
            return None

        self._archive(f"doi:{normalised}", payload)
        response_obj = payload.get("response") or {}
        results_obj = response_obj.get("results") or {}
        result_list = results_obj.get("result") or []
        if not result_list:
            return None

        return _parse_openaire_result(result_list[0])
