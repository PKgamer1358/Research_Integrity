"""Test doubles for the upstream clients.

No test in this suite touches the network. The clients take an injectable
`session`, so a fake transport serves canned payloads and records exactly what
was requested — which is what makes the batching assertions possible at all: the
RESULT of batched and singleton fetching is identical, so only the request log
and the credit counter can tell them apart.
"""

from __future__ import annotations

import time
from typing import Any, Callable


class FakeResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None,
                 raise_on_json: bool = False):
        self.status_code = status_code
        self._json = json_data
        self._raise_on_json = raise_on_json

    def json(self) -> Any:
        if self._raise_on_json:
            raise ValueError("not valid JSON")
        return self._json


class FakeSession:
    """Records every request and replies from a script.

    `responses` may be:
      * a single FakeResponse            — returned for every call
      * a list of FakeResponse           — consumed in order, last one repeats
      * a callable (url, params) -> resp — full control
    """

    def __init__(self, responses: Any):
        self.headers: dict[str, str] = {}
        self._responses = responses
        self._index = 0
        self.requests: list[dict] = []

    def get(self, url: str, params: dict | None = None,
            timeout: float | None = None) -> FakeResponse:
        self.requests.append({
            "url": url, "params": dict(params or {}), "timeout": timeout,
        })

        if callable(self._responses):
            return self._responses(url, params or {})
        if isinstance(self._responses, list):
            if not self._responses:
                raise AssertionError("FakeSession ran out of scripted responses")
            index = min(self._index, len(self._responses) - 1)
            self._index += 1
            return self._responses[index]
        return self._responses

    # -- assertions used by the tests ---------------------------------------

    @property
    def call_count(self) -> int:
        return len(self.requests)

    def filters_sent(self) -> list[str]:
        return [r["params"].get("filter", "") for r in self.requests]

    def network_exception_session(self, exc: Exception) -> None:  # pragma: no cover
        raise NotImplementedError


class ExplodingSession:
    """A transport that always raises, for testing network-level failure."""

    def __init__(self, exc: Exception | None = None):
        self.headers: dict[str, str] = {}
        self._exc = exc or ConnectionError("connection reset")
        self.call_count = 0

    def get(self, url: str, params: dict | None = None,
            timeout: float | None = None):
        self.call_count += 1
        raise self._exc


class FakeRedis:
    """Minimal in-memory Redis supporting only what base.py uses.

    Deliberately not a full fake: it implements INCR/INCRBY/EXPIRE/GET and the
    four sorted-set commands the semaphore needs, and nothing else. A test that
    reaches for anything beyond that should be using the real Redis container.
    """

    def __init__(self):
        self.strings: dict[str, int] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.expiries: dict[str, int] = {}

    # strings
    def incr(self, key: str) -> int:
        self.strings[key] = self.strings.get(key, 0) + 1
        return self.strings[key]

    def incrby(self, key: str, amount: int) -> int:
        self.strings[key] = self.strings.get(key, 0) + amount
        return self.strings[key]

    def get(self, key: str):
        value = self.strings.get(key)
        return str(value).encode() if value is not None else None

    def expire(self, key: str, seconds: int) -> bool:
        self.expiries[key] = seconds
        return True

    # sorted sets
    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    def zrem(self, key: str, member: str) -> int:
        return 1 if self.zsets.get(key, {}).pop(member, None) is not None else 0

    def zremrangebyscore(self, key: str, low: float, high: float) -> int:
        bucket = self.zsets.get(key, {})
        doomed = [m for m, score in bucket.items() if low <= score <= high]
        for member in doomed:
            del bucket[member]
        return len(doomed)


class BrokenRedis:
    """A Redis that always raises, for testing degrade-open behaviour."""

    def __getattr__(self, _name: str) -> Callable:
        def explode(*_args, **_kwargs):
            raise ConnectionError("redis is down")
        return explode


def no_sleep(_seconds: float) -> None:
    """Injected in place of time.sleep so retry tests run instantly."""
    return None


def openalex_work(
    *, openalex_id: str = "W100", doi: str | None = "10.1234/abc",
    title: str = "A paper", year: int = 2024, is_retracted: bool = False,
    referenced: list[str] | None = None, venue: str | None = "Journal of Tests",
    issn: str | None = "1234-5678", pmid: str | None = None,
) -> dict:
    """Build an OpenAlex-shaped Work payload, including the URL-form ids that
    the real API returns and that `short_id` has to normalise."""
    return {
        "id": f"https://openalex.org/{openalex_id}",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "ids": {
            "openalex": f"https://openalex.org/{openalex_id}",
            "doi": f"https://doi.org/{doi}" if doi else None,
            **({"pmid": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}"} if pmid else {}),
        },
        "title": title,
        "display_name": title,
        "publication_year": year,
        "is_retracted": is_retracted,
        "referenced_works": [
            f"https://openalex.org/{r}" for r in (referenced or [])
        ],
        "primary_location": {
            "source": {
                "display_name": venue,
                "issn_l": issn,
                "issn": [issn] if issn else [],
                "host_organization_name": "Test Publisher",
            }
        } if venue else {},
        "cited_by_count": 7,
        "type": "article",
    }


def openalex_batch(works: list[dict]) -> dict:
    return {"meta": {"count": len(works)}, "results": works}


def crossref_work(
    *, doi: str = "10.1234/abc", title: str = "A paper",
    year: int = 2024, updates: list[dict] | None = None,
    container: str | None = "Journal of Tests", issn: str | None = "1234-5678",
    authors: list[str] | None = None,
) -> dict:
    return {
        "DOI": doi,
        "title": [title],
        "container-title": [container] if container else [],
        "ISSN": [issn] if issn else [],
        "publisher": "Test Publisher",
        "type": "journal-article",
        "author": [{"family": a} for a in (authors or ["Kumar", "Rao"])],
        "issued": {"date-parts": [[year, 3, 15]]},
        "update-to": updates or [],
    }


def crossref_single(work: dict) -> dict:
    return {"status": "ok", "message": work}


def crossref_list(works: list[dict]) -> dict:
    return {"status": "ok",
            "message": {"total-results": len(works), "items": works}}
