"""DOAJ client — open-access journal legitimacy signal (docs/03 §1.4).

No API key. DOAJ's search endpoints are open, and the metadata is CC0, so
this is the one upstream in the project with no credential to manage and no
budget to guard.

WHAT A DOAJ ANSWER MEANS, AND WHAT IT DOES NOT. Presence in DOAJ is a
positive legitimacy signal; docs/03 §1.4 is explicit that it is "not proof".
Absence is much weaker still, and conflating the two ways of being absent is
how a venue check turns into a defamation engine:

    LISTED      DOAJ holds this journal
    NOT_LISTED  DOAJ was asked and does not hold it — which may simply mean
                the journal is subscription-based. The Lancet is not in DOAJ.
    UNKNOWN     DOAJ has no opinion, because it was unreachable or because it
                does not index this kind of venue at all

DOAJ indexes open-access JOURNALS. It does not index conference proceedings
or preprint servers, and 7.2% of the venues in this corpus are conferences.
Asking about one and recording the inevitable "absent" would manufacture a
flag that says nothing. The caller is responsible for not asking; this client
refuses to answer for a non-journal rather than trusting it to remember.

COUNTING RESULTS IS NOT MATCHING. A title search is fuzzy, so the result
count answers a different question from the one being asked. Measured
against the live API:

    "PLoS One"   -> 1 result,  titled "PLoS ONE"                -> LISTED
    "The Lancet" -> 12 results, none of them The Lancet; they are
                    "The Lancet Regional Health. Western Pacific",
                    "The Lancet Primary Care", and so on            -> NOT listed

So `total > 0` would mark The Lancet as open-access-listed, and an exact
string comparison would mark PLoS One as absent over a capitalisation. This
client therefore requires one returned title to be EQUIVALENT to the queried
name after normalisation, reusing the same comparison the reference matcher
uses on paper titles rather than inventing a second one.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.clients.base import (
    HttpClient,
    RedisRateLimiter,
    UpstreamError,
    UpstreamNotFound,
)
from app.matching.matcher import normalise_for_compare

logger = logging.getLogger(__name__)

BASE_URL = "https://doaj.org/api/v2"

# No published rate limit, so this is self-imposed restraint rather than a
# documented ceiling. DOAJ is a small charity-funded service and the whole
# refresh is 8,110 journals run once a quarter; there is nothing to gain by
# going faster and a real cost to them if everyone does.
REQUESTS_PER_SECOND = 2.0

# Which venue kinds DOAJ can meaningfully answer about. Everything else gets
# UNKNOWN without a request being made.
ANSWERABLE_KINDS = frozenset({"journal", "unknown"})

LIST_NAME = "DOAJ"

STATUS_LISTED = "LISTED"
STATUS_NOT_LISTED = "NOT_LISTED"
STATUS_UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class DoajAnswer:
    """What DOAJ said about one venue."""

    status: str
    queried_name: str
    matched_title: str | None = None
    matched_issn: str | None = None
    publisher: str | None = None
    total_results: int = 0
    candidate_titles: list[str] = field(default_factory=list)
    source_url: str | None = None
    checked_at: str | None = None

    # Strictly a FAILURE: DOAJ was asked and something went wrong.
    error: str | None = None

    # DOAJ has no opinion on this kind of venue, so it was never asked. Kept
    # apart from `error` because "we chose not to ask" and "we asked and it
    # broke" are different facts, and reporting the first as the second
    # overstates how degraded the answer is. Both yield UNKNOWN, but only one
    # of them means anything is wrong.
    not_indexed: str | None = None

    @property
    def is_listed(self) -> bool:
        return self.status == STATUS_LISTED

    @property
    def answered(self) -> bool:
        """Whether DOAJ expressed an opinion at all."""
        return self.status in (STATUS_LISTED, STATUS_NOT_LISTED)

    @property
    def explanation(self) -> str:
        """Why this status, in words a report can show a user."""
        if self.status == STATUS_LISTED:
            return (f"Listed in DOAJ as {self.matched_title!r}."
                    if self.matched_title != self.queried_name
                    else "Listed in DOAJ.")
        if self.status == STATUS_NOT_LISTED:
            if self.total_results:
                return (
                    f"Not in DOAJ. The search returned {self.total_results} "
                    f"similarly-named journal(s), none of them this one."
                )
            return "Not in DOAJ."
        if self.not_indexed:
            return f"Not applicable: {self.not_indexed}."
        if self.error:
            return f"DOAJ could not be consulted ({self.error})."
        return "DOAJ has no opinion on this venue."


_ISSN_RE = re.compile(r"^(\d{4})-?(\d{3}[\dX])$", re.IGNORECASE)


def normalise_issn(raw: str | None) -> str | None:
    """Return canonical 'XXXX-XXXX' ISSN (uppercase X), or None if invalid."""
    if not raw:
        return None
    cleaned = raw.strip().upper()
    m = _ISSN_RE.match(cleaned)
    if not m:
        return None
    return f"{m.group(1)}-{m.group(2)}"


def titles_match(queried: str, candidate: str) -> bool:
    """Whether a DOAJ result is the journal that was asked about.

    Uses the matcher's own normalisation — lower-cased, accent-folded,
    punctuation stripped — so "PLoS One" matches "PLoS ONE" while
    "The Lancet" does not match "The Lancet Primary Care".

    Deliberately an EQUALITY test on the normalised forms rather than a
    similarity score. A fuzzy threshold here would let "Journal of Cancer
    Research" match "Journal of Cancer Research and Therapeutics", which are
    different journals with different standards — and the output of this
    check is shown to a user as a flag against their reference.
    """
    left = normalise_for_compare(queried)
    right = normalise_for_compare(candidate)
    return bool(left) and left == right


class DoajClient:
    """Journal lookups against DOAJ.

    `redis_client` is optional; without it the rate limiter degrades to
    per-process, which for a once-a-quarter single-process refresh is
    adequate.
    """

    def __init__(self, *, redis_client=None, timeout: float = 20.0):
        limiter = (RedisRateLimiter(redis_client, "doaj", REQUESTS_PER_SECOND)
                   if redis_client is not None else None)
        self._redis = redis_client
        self._cache: dict[str, DoajAnswer] = {}
        self._http = HttpClient(
            base_url=BASE_URL,
            # DOAJ asks for identification in its API guidance, and a
            # contactable agent is what gets a project unblocked rather than
            # silently throttled.
            user_agent="ResearchIntegrityChecker/1.0 (student project)",
            limiter=limiter,
        )

    @property
    def request_count(self) -> int:
        return self._http.request_count

    def _cache_get(self, key: str) -> DoajAnswer | None:
        if key in self._cache:
            return self._cache[key]
        if self._redis is not None:
            try:
                raw = self._redis.get(f"ric:cache:doaj:{key}")
                if raw:
                    data = json.loads(raw)
                    ans = DoajAnswer(**data)
                    self._cache[key] = ans
                    return ans
            except Exception:
                pass
        return None

    def _cache_set(self, key: str, ans: DoajAnswer) -> None:
        if ans.status == STATUS_UNKNOWN and ans.error:
            return  # do not cache transient upstream failures
        self._cache[key] = ans
        if self._redis is not None:
            try:
                self._redis.setex(
                    f"ric:cache:doaj:{key}",
                    86400,
                    json.dumps({
                        "status": ans.status,
                        "queried_name": ans.queried_name,
                        "matched_title": ans.matched_title,
                        "matched_issn": ans.matched_issn,
                        "publisher": ans.publisher,
                        "total_results": ans.total_results,
                        "candidate_titles": ans.candidate_titles,
                        "source_url": ans.source_url,
                        "checked_at": ans.checked_at,
                        "error": ans.error,
                        "not_indexed": ans.not_indexed,
                    }),
                )
            except Exception:
                pass

    def lookup_journal(
        self,
        name: str,
        *,
        issn: str | None = None,
        print_issn: str | None = None,
        electronic_issn: str | None = None,
        venue_kind: str = "journal",
    ) -> DoajAnswer:
        """Ask DOAJ about one journal by exact ISSN(s) first, then exact normalized title.

        Returns UNKNOWN without making a request when DOAJ cannot
        meaningfully answer — a conference or a preprint server — so the
        decision not to ask is recorded as explicitly as an answer would be.
        """
        queried = (name or "").strip()
        issns: list[str] = []
        for raw_issn in (issn, print_issn, electronic_issn):
            norm = normalise_issn(raw_issn)
            if norm and norm not in issns:
                issns.append(norm)

        if not queried and not issns:
            return DoajAnswer(status=STATUS_UNKNOWN, queried_name="",
                              error="no venue name or issn")

        if venue_kind not in ANSWERABLE_KINDS:
            return DoajAnswer(
                status=STATUS_UNKNOWN, queried_name=queried or (issns[0] if issns else ""),
                not_indexed=f"DOAJ does not index {venue_kind} venues",
            )

        cache_key = f"{'|'.join(issns)}::{normalise_for_compare(queried)}"
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1. Exact ISSN lookup (authoritative when available)
        for cand_issn in issns:
            issn_query = f'issn:"{cand_issn}"'
            try:
                payload = self._http.get(
                    f"/search/journals/{issn_query}",
                    params={"pageSize": 5},
                )
                ans = self._interpret_issn(queried or cand_issn, cand_issn, payload, now_iso)
                if ans.status == STATUS_LISTED:
                    self._cache_set(cache_key, ans)
                    return ans
            except UpstreamNotFound:
                logger.warning("DOAJ returned 404 for ISSN search; endpoint moved?")
                return DoajAnswer(
                    status=STATUS_UNKNOWN, queried_name=queried or cand_issn,
                    error="search endpoint not found", checked_at=now_iso,
                )
            except UpstreamError as exc:
                logger.warning("DOAJ ISSN lookup failed for %s: %s", cand_issn, type(exc).__name__)
                return DoajAnswer(
                    status=STATUS_UNKNOWN, queried_name=queried or cand_issn,
                    error=type(exc).__name__, checked_at=now_iso,
                )

        if not queried:
            ans = DoajAnswer(
                status=STATUS_NOT_LISTED, queried_name=issns[0],
                checked_at=now_iso,
            )
            self._cache_set(cache_key, ans)
            return ans

        # 2. Exact normalized title lookup
        query = f'bibjson.title:"{self._escape(queried)}"'

        try:
            payload = self._http.get(f"/search/journals/{query}",
                                      params={"pageSize": 10})
        except UpstreamNotFound:
            logger.warning("DOAJ returned 404 for a search; endpoint moved?")
            return DoajAnswer(status=STATUS_UNKNOWN, queried_name=queried,
                              error="search endpoint not found", checked_at=now_iso)
        except UpstreamError as exc:
            logger.warning("DOAJ lookup failed for %r: %s",
                           queried[:60], type(exc).__name__)
            return DoajAnswer(status=STATUS_UNKNOWN, queried_name=queried,
                              error=type(exc).__name__, checked_at=now_iso)

        ans = self._interpret(queried, payload, now_iso)
        self._cache_set(cache_key, ans)
        return ans

    def _interpret_issn(
        self,
        queried_name: str,
        queried_issn: str,
        payload: dict,
        checked_at: str,
    ) -> DoajAnswer:
        results = payload.get("results") or []
        total = int(payload.get("total") or 0)
        for entry in results:
            bibjson = (entry or {}).get("bibjson") or {}
            entry_issns = {
                normalise_issn(bibjson.get("pissn")),
                normalise_issn(bibjson.get("eissn")),
            }
            if queried_issn in entry_issns:
                title = str(bibjson.get("title") or queried_name)
                publisher = ((bibjson.get("publisher") or {}).get("name")
                             if isinstance(bibjson.get("publisher"), dict)
                             else bibjson.get("publisher"))
                url = f"https://doaj.org/toc/{entry['id']}" if entry.get("id") else None
                return DoajAnswer(
                    status=STATUS_LISTED,
                    queried_name=queried_name,
                    matched_title=title,
                    matched_issn=queried_issn,
                    publisher=str(publisher) if publisher else None,
                    total_results=total,
                    candidate_titles=[title],
                    source_url=url,
                    checked_at=checked_at,
                )
        return DoajAnswer(
            status=STATUS_NOT_LISTED,
            queried_name=queried_name,
            total_results=total,
            checked_at=checked_at,
        )

    def _interpret(self, queried: str, payload: dict, checked_at: str | None = None) -> DoajAnswer:
        results = payload.get("results") or []
        total = int(payload.get("total") or 0)

        candidates: list[str] = []
        for entry in results:
            bibjson = (entry or {}).get("bibjson") or {}
            for key in ("title", "alternate_title"):
                value = bibjson.get(key)
                if value:
                    candidates.append(str(value))

        for entry in results:
            bibjson = (entry or {}).get("bibjson") or {}
            for key in ("title", "alternate_title"):
                candidate = bibjson.get(key)
                if candidate and titles_match(queried, str(candidate)):
                    matched_issn = (
                        normalise_issn(bibjson.get("pissn"))
                        or normalise_issn(bibjson.get("eissn"))
                    )
                    publisher = ((bibjson.get("publisher") or {}).get("name")
                                 if isinstance(bibjson.get("publisher"), dict)
                                 else bibjson.get("publisher"))
                    url = f"https://doaj.org/toc/{entry['id']}" if entry.get("id") else None
                    return DoajAnswer(
                        status=STATUS_LISTED,
                        queried_name=queried,
                        matched_title=str(candidate),
                        matched_issn=matched_issn,
                        publisher=str(publisher) if publisher else None,
                        total_results=total,
                        candidate_titles=candidates[:5],
                        source_url=url,
                        checked_at=checked_at,
                    )

        # Asked and answered: DOAJ holds nothing equivalent to this name.
        return DoajAnswer(
            status=STATUS_NOT_LISTED, queried_name=queried,
            total_results=total, candidate_titles=candidates[:5],
            checked_at=checked_at,
        )

    @staticmethod
    def _journal_url(results: list, matched_title: str) -> str | None:
        """A link to the DOAJ record, so a flag can be checked by a human.

        docs/06 §1 wants every claim traceable to its source; a venue flag
        the user cannot verify is an assertion rather than evidence.
        """
        for entry in results:
            bibjson = (entry or {}).get("bibjson") or {}
            titles = {bibjson.get("title"), bibjson.get("alternate_title")}
            if matched_title in titles and entry.get("id"):
                return f"https://doaj.org/toc/{entry['id']}"
        return None

    @staticmethod
    def _escape(name: str) -> str:
        r"""Escape a name for an Elasticsearch query string.

        DOAJ's search is Elasticsearch-backed, so a name containing a double
        quote would terminate the quoted phrase early and the rest would be
        parsed as query syntax. A backslash is escaped first, or escaping the
        quote would itself be escaped away.
        """
        return name.replace("\\", "\\\\").replace('"', '\\"')
