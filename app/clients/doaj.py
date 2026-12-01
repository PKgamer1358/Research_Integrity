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

import logging
from dataclasses import dataclass, field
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
    total_results: int = 0
    candidate_titles: list[str] = field(default_factory=list)
    source_url: str | None = None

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

    def lookup_journal(self, name: str, *,
                       venue_kind: str = "journal") -> DoajAnswer:
        """Ask DOAJ about one journal name.

        Returns UNKNOWN without making a request when DOAJ cannot
        meaningfully answer — a conference or a preprint server — so the
        decision not to ask is recorded as explicitly as an answer would be.
        """
        queried = (name or "").strip()
        if not queried:
            return DoajAnswer(status=STATUS_UNKNOWN, queried_name="",
                              error="no venue name")

        if venue_kind not in ANSWERABLE_KINDS:
            return DoajAnswer(
                status=STATUS_UNKNOWN, queried_name=queried,
                not_indexed=f"DOAJ does not index {venue_kind} venues",
            )

        # A quoted phrase against the title field. Unquoted, a multi-word
        # name is treated as separate terms and returns anything sharing a
        # word with it — which is a far larger haystack for the equality test
        # below to sift, for no gain.
        query = f'bibjson.title:"{self._escape(queried)}"'

        try:
            payload = self._http.get(f"/search/journals/{query}",
                                      params={"pageSize": 10})
        except UpstreamNotFound:
            # DOAJ returns results rather than 404 for an unmatched search,
            # so a 404 here means the endpoint moved, not that the journal is
            # absent. Reporting it as NOT_LISTED would flag every venue in
            # the corpus the day DOAJ changes its URL scheme.
            logger.warning("DOAJ returned 404 for a search; endpoint moved?")
            return DoajAnswer(status=STATUS_UNKNOWN, queried_name=queried,
                              error="search endpoint not found")
        except UpstreamError as exc:
            logger.warning("DOAJ lookup failed for %r: %s",
                           queried[:60], type(exc).__name__)
            return DoajAnswer(status=STATUS_UNKNOWN, queried_name=queried,
                              error=type(exc).__name__)

        return self._interpret(queried, payload)

    def _interpret(self, queried: str, payload: dict) -> DoajAnswer:
        results = payload.get("results") or []
        total = int(payload.get("total") or 0)

        candidates: list[str] = []
        for entry in results:
            bibjson = (entry or {}).get("bibjson") or {}
            for key in ("title", "alternate_title"):
                value = bibjson.get(key)
                if value:
                    candidates.append(str(value))

        for candidate in candidates:
            if titles_match(queried, candidate):
                return DoajAnswer(
                    status=STATUS_LISTED, queried_name=queried,
                    matched_title=candidate, total_results=total,
                    candidate_titles=candidates[:5],
                    source_url=self._journal_url(results, candidate),
                )

        # Asked and answered: DOAJ holds nothing equivalent to this name.
        return DoajAnswer(
            status=STATUS_NOT_LISTED, queried_name=queried,
            total_results=total, candidate_titles=candidates[:5],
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
