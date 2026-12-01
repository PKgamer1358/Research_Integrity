"""Crossref client — second opinion on retraction, and DOI resolution.

docs/03 §1.2. Two things shape this client:

1. CONCURRENCY IS THE BINDING CONSTRAINT, NOT THROUGHPUT.
   docs/03 §1.2 says so directly, and §6 adds that exceeding it "is your bug".
   The polite pool allows 3 concurrent requests, so a shared Redis semaphore of 3
   wraps every call. Throughput limits (10 req/s single, 3 req/s list) are
   separate and lower for list queries, so this client carries TWO limiters — a
   single shared one would either throttle single-record lookups needlessly or
   let list queries run three times too fast.

2. THE POLITE POOL IS FREE AND TRIPLES EVERY LIMIT.
   Adding `mailto=` costs nothing and moves us from 5/1/1 to 10/3/3. The client
   warns loudly if it is missing rather than silently running at a third of the
   available rate.

A 404 is a LEGITIMATE RESULT, not a failure: docs/03 §6 maps it to verdict
UNVERIFIABLE. These methods return None for it rather than raising.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.clients.base import (
    HttpClient,
    RedisRateLimiter,
    RedisSemaphore,
    UpstreamNotFound,
)
from app.matching.doi import normalise_doi

logger = logging.getLogger(__name__)

BASE_URL = "https://api.crossref.org"

# docs/03 §1.2, polite pool (limits changed 2025-12-01).
SINGLE_REQUESTS_PER_SECOND = 10.0
LIST_REQUESTS_PER_SECOND = 3.0
MAX_CONCURRENT = 3

# Public pool, used when no mailto is configured. A third of the polite rate.
PUBLIC_SINGLE_PER_SECOND = 5.0
PUBLIC_LIST_PER_SECOND = 1.0
PUBLIC_MAX_CONCURRENT = 1

# Crossref `update-to[].type` values that bear on integrity, mapped to our
# retraction.nature ENUM. Anything outside this map is recorded but not acted on,
# for the same reason the RW ingest reports unknown natures rather than coercing
# them: a new upstream value means our ENUM needs a migration, and we want to
# notice rather than silently misclassify.
UPDATE_TYPE_TO_NATURE = {
    "retraction": "Retraction",
    "withdrawal": "Retraction",
    "removal": "Retraction",
    "expression_of_concern": "Expression of concern",
    "expression of concern": "Expression of concern",
    "correction": "Correction",
    "corrigendum": "Correction",
    "erratum": "Correction",
    "reinstatement": "Reinstatement",
}


@dataclass(frozen=True)
class CrossrefUpdate:
    """One entry from a work's `update-to` array."""

    update_type: str
    nature: str | None
    notice_doi: str | None
    updated: str | None

    @property
    def is_retraction(self) -> bool:
        return self.nature == "Retraction"

    @property
    def is_concern(self) -> bool:
        return self.nature == "Expression of concern"


@dataclass(frozen=True)
class CrossrefWork:
    """The subset of a Crossref work this project uses."""

    doi: str | None
    title: str | None
    publication_year: int | None
    venue_name: str | None = None
    venue_issn: str | None = None
    publisher: str | None = None
    work_type: str | None = None
    author_surnames: list[str] = field(default_factory=list)
    updates: list[CrossrefUpdate] = field(default_factory=list)
    reference_dois: list[str] = field(default_factory=list)
    referenced_by_count: int = 0

    @property
    def is_retracted(self) -> bool:
        """True when any update-to entry marks this work retracted.

        Crossref is the THIRD stage of the waterfall (docs/06 §2) and is known to
        lag the Retraction Watch mirror, so a False here is weak evidence of
        cleanliness and must never on its own produce a CLEAN verdict.
        """
        return any(u.is_retraction for u in self.updates)

    @property
    def has_concern(self) -> bool:
        return any(u.is_concern for u in self.updates)

    @property
    def unknown_update_types(self) -> list[str]:
        """Update types we do not recognise — a signal the ENUM needs extending."""
        return [u.update_type for u in self.updates if u.nature is None]


def parse_update(payload: dict[str, Any]) -> CrossrefUpdate:
    raw_type = str(payload.get("type") or "").strip().lower()
    return CrossrefUpdate(
        update_type=raw_type,
        nature=UPDATE_TYPE_TO_NATURE.get(raw_type),
        notice_doi=normalise_doi(payload.get("DOI")),
        updated=(payload.get("updated") or {}).get("date-time")
        if isinstance(payload.get("updated"), dict) else payload.get("updated"),
    )


def _first_year(payload: dict[str, Any]) -> int | None:
    """Pull a year out of Crossref's nested date-parts structure.

    Shape is {"date-parts": [[2024, 3, 15]]} — a list of lists, because a work can
    carry several dates. Tolerant of every level being absent or malformed, which
    does happen.
    """
    for key in ("published-print", "published-online", "published", "issued",
                "created"):
        node = payload.get(key)
        if not isinstance(node, dict):
            continue
        parts = node.get("date-parts")
        if isinstance(parts, list) and parts and isinstance(parts[0], list):
            if parts[0] and isinstance(parts[0][0], int):
                return parts[0][0]

    # Check event start / end date-parts or event name for proceedings
    event = payload.get("event") or {}
    if isinstance(event, dict):
        for ekey in ("start", "end"):
            node = event.get(ekey)
            if isinstance(node, dict):
                parts = node.get("date-parts")
                if isinstance(parts, list) and parts and isinstance(parts[0], list):
                    if parts[0] and isinstance(parts[0][0], int):
                        return parts[0][0]
        ename = event.get("name")
        if ename and isinstance(ename, str):
            ym = re.search(r"\b(19[5-9]\d|20[0-4]\d)\b", ename)
            if ym:
                return int(ym.group(1))

    return None


def parse_work(payload: dict[str, Any]) -> CrossrefWork:
    titles = payload.get("title") or []
    containers = payload.get("container-title") or []
    issns = payload.get("ISSN") or []

    authors: list[str] = []
    for author in payload.get("author") or []:
        if isinstance(author, dict):
            surname = author.get("family") or author.get("name")
            if surname:
                authors.append(str(surname))

    ref_dois: list[str] = []
    seen_refs: set[str] = set()
    for ref in payload.get("reference") or []:
        if isinstance(ref, dict):
            rdoi = normalise_doi(ref.get("DOI"))
            if rdoi and rdoi not in seen_refs:
                seen_refs.add(rdoi)
                ref_dois.append(rdoi)

    return CrossrefWork(
        doi=normalise_doi(payload.get("DOI")),
        title=titles[0] if titles else None,
        publication_year=_first_year(payload),
        venue_name=containers[0] if containers else None,
        venue_issn=issns[0] if issns else None,
        publisher=payload.get("publisher"),
        work_type=payload.get("type"),
        author_surnames=authors,
        updates=[
            parse_update(u) for u in payload.get("update-to") or []
            if isinstance(u, dict)
        ],
        reference_dois=ref_dois,
        referenced_by_count=int(payload.get("is-referenced-by-count") or 0),
    )


class CrossrefClient:
    """Rate-limited, concurrency-capped Crossref client.

    `raw_store` is an optional `(source, key, payload) -> None` callable used to
    archive raw responses in MongoDB. The client does not import the Mongo
    repository, which would make `clients/` depend on storage and violate the
    layering rule in docs/04 §3.
    """

    def __init__(
        self,
        *,
        mailto: str | None = None,
        redis_client=None,
        session: Any | None = None,
        raw_store=None,
    ):
        self._mailto = mailto
        self._raw_store = raw_store

        if mailto:
            single_rate, list_rate, concurrency = (
                SINGLE_REQUESTS_PER_SECOND, LIST_REQUESTS_PER_SECOND, MAX_CONCURRENT
            )
        else:
            # Not fatal — Crossref needs no auth — but it costs us two thirds of
            # the available rate for the price of one config line, so say so.
            logger.warning(
                "CROSSREF_MAILTO is not set: using the PUBLIC pool "
                "(%s/s single, %s/s list, %s concurrent) instead of the polite "
                "pool (%s/%s/%s). Set it — it is free.",
                PUBLIC_SINGLE_PER_SECOND, PUBLIC_LIST_PER_SECOND,
                PUBLIC_MAX_CONCURRENT, SINGLE_REQUESTS_PER_SECOND,
                LIST_REQUESTS_PER_SECOND, MAX_CONCURRENT,
            )
            single_rate, list_rate, concurrency = (
                PUBLIC_SINGLE_PER_SECOND, PUBLIC_LIST_PER_SECOND,
                PUBLIC_MAX_CONCURRENT
            )

        user_agent = (
            f"ResearchIntegrityChecker/1.0 (mailto:{mailto})" if mailto
            else "ResearchIntegrityChecker/1.0"
        )
        # One shared semaphore across both limiters: the concurrency ceiling
        # applies to the connection, not to a query shape.
        semaphore = RedisSemaphore(redis_client, "crossref", concurrency)

        self._single = HttpClient(
            base_url=BASE_URL, user_agent=user_agent,
            limiter=RedisRateLimiter(redis_client, "crossref:single", single_rate),
            semaphore=semaphore, session=session,
        )
        self._list = HttpClient(
            base_url=BASE_URL, user_agent=user_agent,
            limiter=RedisRateLimiter(redis_client, "crossref:list", list_rate),
            semaphore=semaphore, session=session,
        )

    @property
    def request_count(self) -> int:
        return self._single.request_count + self._list.request_count

    def _params(self, extra: dict | None = None) -> dict:
        params: dict[str, str] = {}
        if self._mailto:
            params["mailto"] = self._mailto
        if extra:
            params.update(extra)
        return params

    def _archive(self, key: str, payload: dict) -> None:
        if self._raw_store is None:
            return
        try:
            self._raw_store("crossref", key, payload)
        except Exception as exc:
            logger.warning("failed to archive crossref payload %s: %s", key, exc)

    # -- public API --------------------------------------------------------

    def get_work(self, doi: str) -> CrossrefWork | None:
        """Fetch one work by DOI, including its `update-to` array.

        Returns None when the DOI is unknown. docs/03 §6: a 404 here is a
        legitimate result mapping to verdict UNVERIFIABLE, not an error.
        """
        normalised = normalise_doi(doi)
        if normalised is None:
            return None

        try:
            payload = self._single.get(f"/works/{normalised}", self._params())
        except UpstreamNotFound:
            return None

        message = payload.get("message") or {}
        self._archive(f"doi:{normalised}", payload)
        work = parse_work(message)

        if work.unknown_update_types:
            # Recorded, not coerced — a new upstream value means retraction.nature
            # needs a migration, and silently misclassifying it would hide that.
            logger.warning(
                "crossref %s carries unrecognised update-to type(s) %s — "
                "retraction.nature may need extending",
                normalised, work.unknown_update_types,
            )
        return work

    def query_bibliographic(self, raw_reference: str,
                            rows: int = 3) -> list[CrossrefWork]:
        """Resolve a raw reference string to candidate works.

        A LIST QUERY, so it runs on the slower limiter (3/s polite, 1/s public).
        This is the matching cascade's second stage, used when no DOI could be
        extracted from the reference text (docs/06 §3.1).

        Returns candidates in Crossref's relevance order. The caller is
        responsible for scoring them against the reference and rejecting anything
        below the M1 threshold of 0.82 — this method deliberately does NOT decide
        what counts as a match, because that threshold is a product decision
        recorded in DECISIONS.md, not a property of the search.
        """
        query = (raw_reference or "").strip()
        if not query:
            return []

        payload = self._list.get("/works", self._params({
            "query.bibliographic": query,
            "rows": str(max(1, min(rows, 20))),
            "select": "DOI,title,container-title,ISSN,publisher,type,author,"
                      "issued,published-print,published-online,update-to,event",
        }))

        message = payload.get("message") or {}
        self._archive(f"biblio:{hash(query) & 0xFFFFFFFF:08x}", payload)
        return [
            parse_work(item) for item in message.get("items") or []
            if isinstance(item, dict)
        ]

    def query_title(self, title: str, rows: int = 3) -> list[CrossrefWork]:
        """Resolve works by title query using Crossref's query.title index."""
        query = (title or "").strip()
        if not query:
            return []

        payload = self._list.get("/works", self._params({
            "query.title": query,
            "rows": str(max(1, min(rows, 20))),
            "select": "DOI,title,container-title,ISSN,publisher,type,author,"
                      "issued,published-print,published-online,update-to,event",
        }))

        message = payload.get("message") or {}
        self._archive(f"title:{hash(query) & 0xFFFFFFFF:08x}", payload)
        return [
            parse_work(item) for item in message.get("items") or []
            if isinstance(item, dict)
        ]

    def check_retraction(self, doi: str) -> dict:
        """Crossref's answer for the waterfall's third stage (docs/06 §2).

        Returns a per-source verdict record rather than a bare boolean, because
        the waterfall must store WHAT EACH SOURCE SAID and whether they disagreed
        — not just a resolved answer. `found=False` means Crossref had no record
        at all, which is different from `found=True, retracted=False`.
        """
        work = self.get_work(doi)
        if work is None:
            return {
                "source": "crossref",
                "found": False,
                "retracted": None,
                "concern": None,
                "notices": [],
            }
        return {
            "source": "crossref",
            "found": True,
            "retracted": work.is_retracted,
            "concern": work.has_concern,
            "notices": [
                {"type": u.update_type, "nature": u.nature,
                 "notice_doi": u.notice_doi, "updated": u.updated}
                for u in work.updates
            ],
        }
