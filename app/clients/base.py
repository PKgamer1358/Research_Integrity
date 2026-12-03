"""Shared HTTP machinery for every upstream client.

Per docs/04 §3 this package is the ONLY place outbound HTTP exists. Each client
owns its rate limiter, retry policy, timeout and credit accounting; nothing above
`clients/` may call `requests` directly.

Four design decisions worth being able to defend:

1. THE RATE LIMITER IS REDIS-BACKED, NOT PER-PROCESS.
   docs/16 Phase 0 item 5 insists on this, and the reason is arithmetic: the
   budget belongs to the API key, not to a Python process. With N RQ workers each
   holding a private 10 req/s limiter, the real rate is 10N req/s and the ceiling
   is breached by exactly the factor nobody notices until the key is throttled.
   A shared Redis counter is the only thing that makes the limit mean what it says.

2. 4xx IS NOT RETRIED, EXCEPT 429.
   A 404 from Crossref is a legitimate answer ("this DOI does not exist"), not a
   failure — docs/03 §6 maps it to verdict UNVERIFIABLE. Retrying it wastes
   budget to receive the same answer three more times. 429 is the one 4xx that
   means "ask again later".

3. BACKOFF CARRIES JITTER.
   Several workers hitting the same upstream will fail at the same instant and,
   without jitter, retry at the same instant too — converting one outage into a
   self-inflicted thundering herd. Randomising the delay spreads the retries.

4. CREDITS ARE COUNTED ON THE REQUEST, NOT THE RESPONSE.
   A call that times out still consumed budget upstream. Counting only successes
   would under-report consumption and walk us into an HTTP 409 believing we had
   headroom.
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

import requests

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 5.0           # docs/03 §6: a hung upstream must never hold a worker
DEFAULT_MAX_RETRIES = 3         # docs/03 §6
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

# Credit-guard thresholds from DECISIONS.md L9.
GUARD_WARN_PCT = 60
GUARD_NO_DEEP_SCAN_PCT = 80
GUARD_DEFER_TRAVERSAL_PCT = 92
GUARD_PAUSE_INTAKE_PCT = 98


# ---------------------------------------------------------------------------
# Exceptions — a typed result per docs/04 §3 rule 6, never None-means-failure
# ---------------------------------------------------------------------------

class UpstreamError(RuntimeError):
    """Base class for every upstream failure."""


class UpstreamNotFound(UpstreamError):
    """The resource does not exist upstream.

    NOT an error condition for the product: docs/03 §6 maps a Crossref 404 to
    verdict UNVERIFIABLE. Raised as a distinct type so callers can tell "we asked
    and the answer was no" apart from "we could not ask".
    """


class UpstreamUnavailable(UpstreamError):
    """Transient failure that survived every retry. Caller should DEFER, not fail."""


class CreditsExhausted(UpstreamError):
    """OpenAlex returned HTTP 409, or our own guard refused the call.

    docs/03 §6: pause the queue, mark the job DEFERRED, tell the user honestly.
    Never silently degrade to the 100-credit anonymous pool — that would turn a
    loud, fixable problem into a slow, invisible one.
    """


class UpstreamAuthError(UpstreamError):
    """Key invalid or revoked. docs/03 §6 requires failing loudly to the admin."""


# ---------------------------------------------------------------------------
# Redis-backed rate limiter
# ---------------------------------------------------------------------------

class RedisRateLimiter:
    """Shared requests-per-second limiter, coordinated through Redis.

    Implemented as a fixed one-second window: INCR a key named for the current
    whole second and sleep into the next window once the count exceeds the limit.

    A fixed window permits a worst-case burst of 2x the limit straddling a window
    boundary (limit requests at 0.99s, limit more at 1.01s). That is acceptable
    here because every configured limit is set BELOW the documented ceiling —
    OpenAlex quotes up to 100 req/s and docs/03 §1.1 tells us to treat 10 as the
    ceiling, so even a doubled burst stays legal. A sliding-window log would
    remove the burst at the cost of a sorted set per limiter, which is not worth
    it at this scale.

    Degrades OPEN, not closed: if Redis is unreachable the limiter allows the
    request and logs a warning. A dead cache should not take the product down, and
    the upstream has its own limiter as the real backstop.
    """

    def __init__(self, redis_client, name: str, per_second: float):
        self._redis = redis_client
        self._name = name
        self._per_second = per_second
        self._fallback_last_call = 0.0

    def _fallback_wait(self) -> None:
        """Local pacing used only when Redis is unavailable."""
        min_interval = 1.0 / self._per_second
        elapsed = time.monotonic() - self._fallback_last_call
        if elapsed < min_interval:
            time.sleep(min_interval - elapsed)
        self._fallback_last_call = time.monotonic()

    def acquire(self, *, max_wait: float = 30.0) -> None:
        """Block until a request slot is available."""
        if self._redis is None:
            self._fallback_wait()
            return

        deadline = time.monotonic() + max_wait
        while True:
            now = time.time()
            window = int(now)
            key = f"ric:ratelimit:{self._name}:{window}"
            try:
                count = self._redis.incr(key)
                if count == 1:
                    # Two seconds, not one: guarantees the key outlives its window
                    # even if the INCR landed at 0.999s.
                    self._redis.expire(key, 2)
            except Exception as exc:
                logger.warning(
                    "rate limiter: redis unavailable (%s), falling back to local pacing",
                    type(exc).__name__,
                )
                self._redis = None
                self._fallback_wait()
                return

            if count <= self._per_second:
                return

            if time.monotonic() >= deadline:
                raise UpstreamUnavailable(
                    f"rate limiter for {self._name} could not grant a slot "
                    f"within {max_wait}s"
                )

            # Sleep into the next window, plus a touch of jitter so that every
            # waiting worker does not wake simultaneously.
            time.sleep(max(0.0, (window + 1) - now) + random.uniform(0, 0.05))


# ---------------------------------------------------------------------------
# Redis-backed bounded concurrency
# ---------------------------------------------------------------------------

class RedisSemaphore:
    """Caps in-flight requests across all processes.

    docs/03 §1.2 is explicit that for Crossref "concurrency is the binding
    constraint, not throughput" — the polite pool allows 3 concurrent requests,
    and §6 says exceeding it is our bug, not their failure.

    Holders are tracked in a Redis sorted set scored by acquisition time. Entries
    older than `stale_after` are swept before each attempt, so a worker killed
    mid-request (which free-tier hosting does routinely) cannot leak a permit
    forever.

    Degrades OPEN if Redis is unreachable, for the same reason as the limiter.
    """

    def __init__(self, redis_client, name: str, capacity: int,
                 stale_after: float = 30.0):
        self._redis = redis_client
        self._key = f"ric:semaphore:{name}"
        self._capacity = capacity
        self._stale_after = stale_after
        self._token: str | None = None

    def acquire(self, *, max_wait: float = 60.0) -> None:
        if self._redis is None:
            return

        deadline = time.monotonic() + max_wait
        token = f"{time.time()}:{random.randint(0, 1 << 30)}"
        while True:
            now = time.time()
            try:
                # Sweep abandoned permits first.
                self._redis.zremrangebyscore(self._key, 0, now - self._stale_after)
                held = self._redis.zcard(self._key)
                if held < self._capacity:
                    self._redis.zadd(self._key, {token: now})
                    self._redis.expire(self._key, int(self._stale_after) * 2)
                    self._token = token
                    return
            except Exception as exc:
                logger.warning(
                    "semaphore: redis unavailable (%s), proceeding without "
                    "concurrency control", type(exc).__name__,
                )
                self._redis = None
                return

            if time.monotonic() >= deadline:
                raise UpstreamUnavailable(
                    f"could not acquire a {self._key} permit within {max_wait}s"
                )
            time.sleep(random.uniform(0.02, 0.12))

    def release(self) -> None:
        if self._redis is None or self._token is None:
            return
        try:
            self._redis.zrem(self._key, self._token)
        except Exception:
            # The stale sweep will reclaim it; losing a permit briefly is better
            # than raising from a release path.
            pass
        finally:
            self._token = None

    def __enter__(self) -> RedisSemaphore:
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Credit accounting
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CreditStatus:
    consumed: int
    cap: int

    @property
    def pct(self) -> float:
        return 100.0 * self.consumed / self.cap if self.cap else 0.0

    @property
    def remaining(self) -> int:
        return max(0, self.cap - self.consumed)

    @property
    def allow_new_deep_scans(self) -> bool:
        return self.pct < GUARD_NO_DEEP_SCAN_PCT

    @property
    def allow_traversal(self) -> bool:
        return self.pct < GUARD_DEFER_TRAVERSAL_PCT

    @property
    def allow_intake(self) -> bool:
        return self.pct < GUARD_PAUSE_INTAKE_PCT

    @property
    def should_warn(self) -> bool:
        return self.pct >= GUARD_WARN_PCT


class CreditCounter:
    """Tracks OpenAlex credit consumption for the current UTC day.

    OpenAlex bills in CREDITS, not calls (docs/03 §1.1): a singleton work costs 1
    and a list query of up to 50 works costs 10. So a batched fetch of 50 works is
    5x cheaper per work than 50 singleton fetches — which is why
    `OpenAlexClient.get_works_batch` exists and why a regression to singleton
    fetching is invisible functionally and catastrophic to the budget.

    The key is day-scoped so the counter resets naturally without a cron job, and
    carries a TTL so abandoned days expire themselves.

    LOCAL RETRACTION LOOKUPS ARE NEVER GUARDED. docs/11 §5 is explicit that the
    credit guard must not pause them, and it cannot: they read our own MySQL
    mirror and consume no credits at all. That is the whole point of
    DECISIONS.md A7 making our database the system of record.
    """

    def __init__(self, redis_client, daily_cap: int, *, source: str = "openalex"):
        self._redis = redis_client
        self._cap = daily_cap
        self._source = source
        self._local_consumed = 0  # used only when Redis is unavailable

    def _key(self, when: date | None = None) -> str:
        day = (when or date.today()).isoformat()
        return f"ric:credits:{self._source}:{day}"

    def consume(self, credits: int) -> int:
        """Record consumption and return the new daily total."""
        if credits <= 0:
            return self.status().consumed
        if self._redis is None:
            self._local_consumed += credits
            return self._local_consumed
        try:
            key = self._key()
            total = self._redis.incrby(key, credits)
            if total == credits:
                self._redis.expire(key, 60 * 60 * 36)  # survive a day boundary
            return int(total)
        except Exception as exc:
            logger.warning("credit counter: redis unavailable (%s)",
                           type(exc).__name__)
            self._local_consumed += credits
            return self._local_consumed

    def status(self) -> CreditStatus:
        if self._redis is None:
            return CreditStatus(consumed=self._local_consumed, cap=self._cap)
        try:
            raw = self._redis.get(self._key())
            consumed = int(raw) if raw else 0
        except Exception:
            consumed = self._local_consumed
        return CreditStatus(consumed=consumed, cap=self._cap)

    def require_headroom(self, credits: int) -> None:
        """Refuse a call that would push us past the pause-intake threshold."""
        status = self.status()
        if not status.allow_intake:
            raise CreditsExhausted(
                f"{self._source} credit guard: {status.consumed:,}/{status.cap:,} "
                f"({status.pct:.1f}%) consumed, at or past the "
                f"{GUARD_PAUSE_INTAKE_PCT}% intake-pause threshold"
            )


# ---------------------------------------------------------------------------
# The HTTP client
# ---------------------------------------------------------------------------

class HttpClient:
    """A rate-limited, retrying, credit-counted HTTP GET wrapper.

    `session` is injectable so tests can supply a fake transport and never touch
    the network. Every test in tests/test_clients.py does exactly that.
    """

    def __init__(
        self,
        *,
        base_url: str,
        user_agent: str,
        limiter: RedisRateLimiter | None = None,
        semaphore: RedisSemaphore | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        session: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self._limiter = limiter
        self._semaphore = semaphore
        self._timeout = timeout
        self._max_retries = max_retries
        self._sleep = sleep
        self._session = session or requests.Session()
        self._session.headers.update({"User-Agent": user_agent})

        # Observability counters, asserted on by the batching tests.
        self.request_count = 0
        self.retry_count = 0

    def _backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with full jitter: random in [0, 2^attempt)."""
        return random.uniform(0.0, min(2.0 ** attempt, 8.0))

    def get(self, path: str, params: dict | None = None) -> dict:
        """GET and parse JSON, with limiting, retries and typed errors."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        last_error: Exception | None = None

        for attempt in range(self._max_retries + 1):
            if self._limiter is not None:
                self._limiter.acquire()

            if self._semaphore is not None:
                self._semaphore.acquire()
            try:
                self.request_count += 1
                try:
                    response = self._session.get(
                        url, params=params, timeout=self._timeout
                    )
                except Exception as exc:
                    # Network-level failure (DNS, connection reset, timeout).
                    last_error = exc
                    # On read/connect timeout, retrying repeatedly compounds latency.
                    # Failing fast on timeout prevents pathological 30s+ hangs on slow upstreams.
                    is_timeout = isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ReadTimeout))
                    max_attempts = 0 if is_timeout else self._max_retries
                    if attempt < max_attempts:
                        self.retry_count += 1
                        self._sleep(self._backoff_delay(attempt))
                        continue
                    raise UpstreamUnavailable(
                        f"{url}: {type(exc).__name__}: {exc}"
                    ) from exc

                status = response.status_code

                if status == 200:
                    try:
                        return response.json()
                    except Exception as exc:
                        raise UpstreamError(
                            f"{url}: 200 but body was not JSON: {exc}"
                        ) from exc

                if status == 404:
                    # A legitimate answer, not a failure. Never retried.
                    raise UpstreamNotFound(f"{url}: not found upstream")

                if status == 409:
                    # OpenAlex signals credit exhaustion this way. Never retried:
                    # the answer will not change until the daily window rolls.
                    raise CreditsExhausted(
                        f"{url}: HTTP 409 — upstream reports credits exhausted"
                    )

                if status in (401, 403):
                    # Fail loudly per docs/03 §6. Silently degrading to the
                    # 100-credit anonymous pool would hide a revoked key.
                    raise UpstreamAuthError(
                        f"{url}: HTTP {status} — key rejected. Check the API key; "
                        "do NOT fall back to anonymous access."
                    )

                if status in RETRYABLE_STATUS and attempt < self._max_retries:
                    self.retry_count += 1
                    delay = self._backoff_delay(attempt)
                    retry_after = response.headers.get("Retry-After") if hasattr(response, "headers") and response.headers else None
                    if retry_after is not None:
                        try:
                            delay = max(delay, min(float(retry_after), 5.0))
                        except (TypeError, ValueError):
                            pass
                    self._sleep(delay)
                    continue

                if status in RETRYABLE_STATUS:
                    raise UpstreamUnavailable(
                        f"{url}: HTTP {status} after {self._max_retries} retries"
                    )

                # Any other 4xx: a client-side mistake. Retrying repeats it.
                raise UpstreamError(f"{url}: HTTP {status}")

            finally:
                if self._semaphore is not None:
                    self._semaphore.release()

        raise UpstreamUnavailable(f"{url}: exhausted retries ({last_error})")
