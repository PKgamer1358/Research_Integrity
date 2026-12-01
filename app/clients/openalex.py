"""OpenAlex client — retraction flags and the citation graph.

docs/03 §1.1. The one thing to get right here is BATCHING.

OpenAlex bills in CREDITS, not calls:

    singleton  /works/W123                  ->   1 credit  for 1 work
    list query /works?filter=openalex_id:.. ->  10 credits for up to 50 works

So fetching 50 works costs 10 credits batched versus 50 singly — **5x cheaper per
work, and 50x fewer HTTP requests**. docs/16 §1 rule 8 names a regression here as
"invisible functionally and catastrophic to our budget", which is exactly right:
the data comes back either way, so no test of the RESULT would catch it. That is
why `tests/test_clients.py` asserts the credit COST and the request COUNT, not
just the returned works.

Measured against the live API (docs/design/data-inspection.md §10.5): 50 IDs
requested in one call, 50 works returned, 10 credits instead of 50.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

from app.clients.base import (
    CreditCounter,
    HttpClient,
    RedisRateLimiter,
    UpstreamNotFound,
)
from app.matching.doi import normalise_doi

logger = logging.getLogger(__name__)

BASE_URL = "https://api.openalex.org"

# docs/03 §1.1: the docs quote up to 100 req/s in places; treat 10 as the ceiling.
REQUESTS_PER_SECOND = 10.0

# docs/03 §1.1 credit costs.
CREDITS_SINGLETON = 1
CREDITS_LIST_QUERY = 10
CREDITS_CONTENT = 100

# Hard upstream maximum per list query.
MAX_IDS_PER_BATCH = 50

# Only the fields docs/03 §1.1 names. Narrowing the payload keeps responses small
# and makes the Mongo documents cheaper to store without changing credit cost.
WORK_FIELDS = (
    "id,doi,ids,title,display_name,publication_year,is_retracted,"
    "referenced_works,primary_location,cited_by_count,type,authorships"
)

_OPENALEX_ID_RE = re.compile(r"^[WwAaIiSsCcPpFfTt]\d+$")


def short_id(value: str | None) -> str | None:
    """Reduce an OpenAlex identifier to its short form.

    OpenAlex returns ids as full URLs (`https://openalex.org/W2741809807`) but
    accepts the short form (`W2741809807`) in filters, and the short form is what
    `paper.openalex_id VARCHAR(32)` is sized for. Normalising at the boundary
    stops both forms reaching the database and creating duplicate paper rows —
    the same failure mode `normalise_doi` exists to prevent for DOIs.
    """
    if not value:
        return None
    candidate = value.rstrip("/").rsplit("/", 1)[-1].strip()
    if not candidate:
        return None
    return candidate.upper() if _OPENALEX_ID_RE.match(candidate) else candidate


@dataclass(frozen=True)
class Work:
    """The subset of an OpenAlex Work this project uses."""

    openalex_id: str | None
    doi: str | None
    title: str | None
    publication_year: int | None
    is_retracted: bool
    referenced_works: list[str] = field(default_factory=list)
    venue_name: str | None = None
    venue_issn_l: str | None = None
    venue_publisher: str | None = None
    work_type: str | None = None
    cited_by_count: int = 0
    pubmed_id: str | None = None
    author_surnames: list[str] = field(default_factory=list)
    author_names: list[str] = field(default_factory=list)

    @property
    def title_signals_retraction(self) -> bool:
        """OpenAlex prefixes retracted works' titles with 'RETRACTED: '.

        Discovered while sampling the live API (data-inspection.md §10.4). Useful
        as a tie-breaker when `is_retracted` and our own mirror disagree, but
        deliberately NOT a primary signal: it is a display convention rather than
        a data field and could change without notice.
        """
        return bool(self.title and self.title.upper().startswith("RETRACTED"))

    @property
    def has_reference_data(self) -> bool:
        """Whether OpenAlex holds any outgoing references for this work.

        41% of sampled works have none (data-inspection.md §10.1), so an empty
        list is far more often a coverage gap than evidence of a clean
        bibliography. Callers must not treat the two the same way.
        """
        return bool(self.referenced_works)


def parse_work(payload: dict[str, Any]) -> Work:
    """Map a raw OpenAlex Work payload into our model. Tolerant of missing keys.

    Upstream payloads change shape without notice (docs/04 §6), which is why the
    complete raw JSON goes to MongoDB and only this narrow projection reaches
    MySQL. A new OpenAlex field costs us nothing; a removed one yields None here
    rather than a KeyError in a worker.
    """
    ids = payload.get("ids") or {}
    location = payload.get("primary_location") or {}
    source = location.get("source") or {}

    issn_l = source.get("issn_l")
    if not issn_l:
        issn_list = source.get("issn") or []
        issn_l = issn_list[0] if issn_list else None

    pubmed = ids.get("pmid")
    if pubmed:
        pubmed = str(pubmed).rstrip("/").rsplit("/", 1)[-1] or None

    author_surnames: list[str] = []
    author_names: list[str] = []
    for a in payload.get("authorships") or []:
        if isinstance(a, dict):
            disp = (a.get("author") or {}).get("display_name")
            if disp:
                author_names.append(disp.strip())
                token = disp.strip().split()
                if token:
                    author_surnames.append(token[-1])

    return Work(
        openalex_id=short_id(payload.get("id")),
        doi=normalise_doi(payload.get("doi") or ids.get("doi")),
        title=payload.get("title") or payload.get("display_name"),
        publication_year=payload.get("publication_year"),
        is_retracted=bool(payload.get("is_retracted")),
        referenced_works=[
            s for s in (short_id(r) for r in payload.get("referenced_works") or [])
            if s
        ],
        venue_name=source.get("display_name"),
        venue_issn_l=issn_l,
        venue_publisher=source.get("host_organization_name"),
        work_type=payload.get("type"),
        cited_by_count=payload.get("cited_by_count") or 0,
        pubmed_id=pubmed,
        author_surnames=author_surnames,
        author_names=author_names,
    )


def chunked(items: list[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


class OpenAlexClient:
    """Rate-limited, credit-accounted OpenAlex client.

    `raw_store` is an optional callable `(source, key, payload) -> None`. When
    supplied, every raw response is handed to it for archiving in MongoDB. The
    client does not import the Mongo repository itself: that would make
    `clients/` depend on storage and break the layering rule in docs/04 §3.
    """

    def __init__(
        self,
        api_key: str,
        *,
        mailto: str | None = None,
        redis_client=None,
        daily_credit_cap: int = 100_000,
        session: Any | None = None,
        raw_store=None,
        enforce_guard: bool = True,
    ):
        if not api_key:
            # docs/03 §1.1: without a key you get 100 credits/day then HTTP 409.
            # Starting up in that state would look like it worked and fail in
            # production, so refuse instead.
            raise ValueError(
                "OPENALEX_API_KEY is required (mandatory since 2026-02-13). "
                "Without one the quota is 100 credits/day and then HTTP 409."
            )
        self._api_key = api_key
        self._mailto = mailto
        self._raw_store = raw_store
        self._enforce_guard = enforce_guard

        self.credits = CreditCounter(redis_client, daily_credit_cap,
                                     source="openalex")
        self._http = HttpClient(
            base_url=BASE_URL,
            user_agent=f"ResearchIntegrityChecker/1.0 ({mailto or 'no-contact'})",
            limiter=RedisRateLimiter(redis_client, "openalex", REQUESTS_PER_SECOND),
            session=session,
        )

    # -- internals ---------------------------------------------------------

    @property
    def request_count(self) -> int:
        """HTTP requests issued. Asserted on by the batching tests."""
        return self._http.request_count

    def _params(self, extra: dict | None = None) -> dict:
        params = {"api_key": self._api_key}
        if self._mailto:
            params["mailto"] = self._mailto
        if extra:
            params.update(extra)
        return params

    def _spend(self, credits: int) -> None:
        if self._enforce_guard:
            self.credits.require_headroom(credits)
        # Counted BEFORE the call: a request that times out still consumed the
        # budget upstream, and counting only successes under-reports consumption.
        self.credits.consume(credits)

    def _archive(self, key: str, payload: dict) -> None:
        if self._raw_store is None:
            return
        try:
            self._raw_store("openalex", key, payload)
        except Exception as exc:
            # Archiving is for later audit and reprocessing (docs/04 §6). Failing
            # to archive must never fail a user's submission.
            logger.warning("failed to archive openalex payload %s: %s", key, exc)

    # -- public API --------------------------------------------------------

    def get_work_by_doi(self, doi: str) -> Work | None:
        """Fetch one work by DOI. Costs 1 credit.

        Returns None when the DOI is unknown upstream — a legitimate answer that
        maps to verdict UNVERIFIABLE (docs/03 §6), not an error.

        Prefer `get_works_by_dois` whenever more than one DOI is needed: this
        method costs 1 credit for 1 work, where a batch costs 10 for up to 50.
        """
        normalised = normalise_doi(doi)
        if normalised is None:
            return None

        self._spend(CREDITS_SINGLETON)
        try:
            payload = self._http.get(
                f"/works/doi:{normalised}", self._params({"select": WORK_FIELDS})
            )
        except UpstreamNotFound:
            return None

        self._archive(f"doi:{normalised}", payload)
        return parse_work(payload)

    def get_works_batch(self, openalex_ids: Iterable[str]) -> list[Work]:
        """Fetch many works by OpenAlex id. Costs 10 credits per 50 ids.

        THE budget-critical method. Chunks automatically, so callers never need to
        think about the 50-id ceiling and are never tempted into a singleton loop.
        """
        ids = [s for s in (short_id(i) for i in openalex_ids) if s]
        unique = list(dict.fromkeys(ids))   # dedupe, preserve order
        if not unique:
            return []

        works: list[Work] = []
        for batch in chunked(unique, MAX_IDS_PER_BATCH):
            self._spend(CREDITS_LIST_QUERY)
            payload = self._http.get("/works", self._params({
                "filter": f"openalex_id:{'|'.join(batch)}",
                "per-page": str(MAX_IDS_PER_BATCH),
                "select": WORK_FIELDS,
            }))
            self._archive(f"batch:{batch[0]}+{len(batch) - 1}", payload)
            works.extend(parse_work(item) for item in payload.get("results") or [])
        return works

    def get_works_by_dois(self, dois: Iterable[str]) -> list[Work]:
        """Fetch many works by DOI. Costs 10 credits per 50 DOIs."""
        normalised = [d for d in (normalise_doi(d) for d in dois) if d]
        unique = list(dict.fromkeys(normalised))
        if not unique:
            return []

        works: list[Work] = []
        for batch in chunked(unique, MAX_IDS_PER_BATCH):
            self._spend(CREDITS_LIST_QUERY)
            payload = self._http.get("/works", self._params({
                "filter": f"doi:{'|'.join(batch)}",
                "per-page": str(MAX_IDS_PER_BATCH),
                "select": WORK_FIELDS,
            }))
            self._archive(f"batch-doi:{batch[0]}+{len(batch) - 1}", payload)
            works.extend(parse_work(item) for item in payload.get("results") or [])
        return works

    def search_works(self, query: str, limit: int = 5) -> list[Work]:
        """Search works by title or reference query. Costs 10 credits."""
        clean = (query or "").strip().replace('"', '')
        if not clean:
            return []

        self._spend(CREDITS_LIST_QUERY)
        try:
            payload = self._http.get("/works", self._params({
                "search": clean,
                "per-page": str(max(1, min(limit, 10))),
                "select": f"{WORK_FIELDS},authorships",
            }))
        except UpstreamNotFound:
            return []

        self._archive(f"search:{hash(clean) & 0xFFFFFFFF:08x}", payload)
        return [parse_work(item) for item in payload.get("results") or []]

    def expand_references(
        self, openalex_ids: Iterable[str]
    ) -> dict[str, list[str]]:
        """Return {work_id: referenced_work_ids} — one traversal hop.

        This is the citation-graph edge source. A work present in the result with
        an EMPTY list is meaningfully different from a work absent from the result
        entirely: the first means OpenAlex holds no references for it (41% of
        works, per data-inspection.md §10.1), the second means we never got an
        answer. The caller writes `paper.refs_fetched_at` only for the former,
        which is what keeps a coverage gap from masquerading as a clean result.
        """
        works = self.get_works_batch(openalex_ids)
        return {w.openalex_id: w.referenced_works for w in works if w.openalex_id}

    def get_citing_works(
        self, openalex_id: str, *, max_results: int = 50
    ) -> list[Work]:
        """Fetch works that cite `openalex_id` (`filter=cites:<id>`) with pagination."""
        sid = short_id(openalex_id)
        if not sid or max_results < 1:
            return []

        per_page = min(25, max_results)
        results: list[Work] = []
        seen: set[str] = set()
        page = 1

        while len(results) < max_results:
            self._spend(CREDITS_LIST_QUERY)
            try:
                payload = self._http.get("/works", self._params({
                    "filter": f"cites:{sid}",
                    "per-page": str(per_page),
                    "page": str(page),
                    "select": WORK_FIELDS,
                }))
            except UpstreamNotFound:
                break

            self._archive(f"cites:{sid}:p{page}", payload)
            page_items = payload.get("results") or []
            if not page_items:
                break

            for raw in page_items:
                w = parse_work(raw)
                key = w.openalex_id or w.doi
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                results.append(w)
                if len(results) >= max_results:
                    break

            total = int((payload.get("meta") or {}).get("count") or 0)
            if len(page_items) < per_page or page * per_page >= total:
                break
            page += 1

        return results

    def credit_status(self):
        return self.credits.status()
