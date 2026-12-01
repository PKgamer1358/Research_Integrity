"""Tests for the upstream API clients.

No network access: every test injects a FakeSession.

THE MOST IMPORTANT TESTS IN THIS FILE are in TestBatchingCreditCost. docs/16 §1
rule 8 warns that a regression from batched to singleton fetching is "invisible
functionally and catastrophic to our budget" — the works come back either way, so
no assertion about the RESULT would catch it. Only the credit counter and the
request log can, which is exactly what those tests assert on.
"""

from __future__ import annotations

import pytest

from app.clients.base import (
    GUARD_PAUSE_INTAKE_PCT,
    CreditCounter,
    CreditsExhausted,
    HttpClient,
    RedisRateLimiter,
    RedisSemaphore,
    UpstreamAuthError,
    UpstreamError,
    UpstreamNotFound,
    UpstreamUnavailable,
)
from app.clients.crossref import CrossrefClient, parse_work as parse_crossref
from app.clients.openalex import (
    CREDITS_LIST_QUERY,
    CREDITS_SINGLETON,
    MAX_IDS_PER_BATCH,
    OpenAlexClient,
    parse_work,
    short_id,
)
from tests.fakes import (
    BrokenRedis,
    ExplodingSession,
    FakeRedis,
    FakeResponse,
    FakeSession,
    crossref_list,
    crossref_single,
    crossref_work,
    no_sleep,
    openalex_batch,
    openalex_work,
)


def make_openalex(session, redis_client=None, **kwargs) -> OpenAlexClient:
    return OpenAlexClient(
        "test-key", mailto="t@example.test",
        redis_client=redis_client or FakeRedis(),
        session=session, **kwargs,
    )


# ===========================================================================
# THE budget-critical behaviour
# ===========================================================================

class TestBatchingCreditCost:
    def test_fifty_works_cost_ten_credits_not_fifty(self):
        """docs/03 §1.1: a list query of up to 50 works costs 10 credits; a
        singleton costs 1. So batching is 5x cheaper PER WORK."""
        ids = [f"W{i}" for i in range(50)]
        works = [openalex_work(openalex_id=i) for i in ids]
        session = FakeSession(FakeResponse(200, openalex_batch(works)))
        client = make_openalex(session)

        result = client.get_works_batch(ids)

        assert len(result) == 50
        assert client.credit_status().consumed == CREDITS_LIST_QUERY == 10
        assert session.call_count == 1

    def test_batching_is_five_times_cheaper_per_work_than_singletons(self):
        """The arithmetic, asserted rather than asserted-about."""
        singleton_cost = 50 * CREDITS_SINGLETON
        batched_cost = CREDITS_LIST_QUERY
        assert singleton_cost / batched_cost == 5.0

    def test_one_hundred_ids_use_two_requests_and_twenty_credits(self):
        """Chunking happens inside the client, so no caller can be tempted into a
        singleton loop by the 50-id ceiling."""
        ids = [f"W{i}" for i in range(100)]
        first = openalex_batch([openalex_work(openalex_id=i) for i in ids[:50]])
        second = openalex_batch([openalex_work(openalex_id=i) for i in ids[50:]])
        session = FakeSession([FakeResponse(200, first), FakeResponse(200, second)])
        client = make_openalex(session)

        result = client.get_works_batch(ids)

        assert len(result) == 100
        assert session.call_count == 2
        assert client.credit_status().consumed == 2 * CREDITS_LIST_QUERY == 20

    def test_never_sends_more_than_fifty_ids_per_request(self):
        """Exceeding the upstream ceiling silently truncates the response."""
        ids = [f"W{i}" for i in range(137)]
        session = FakeSession(FakeResponse(200, openalex_batch([])))
        make_openalex(session).get_works_batch(ids)

        for sent in session.filters_sent():
            count = len(sent.removeprefix("openalex_id:").split("|"))
            assert count <= MAX_IDS_PER_BATCH

    def test_duplicate_ids_are_deduplicated_before_spending_credits(self):
        """docs/03 §4.2 rule 2: the same famous paper appears dozens of times in
        a 3-hop neighbourhood. Paying for it repeatedly is pure waste."""
        ids = ["W1"] * 200
        session = FakeSession(
            FakeResponse(200, openalex_batch([openalex_work(openalex_id="W1")]))
        )
        client = make_openalex(session)

        client.get_works_batch(ids)

        assert session.call_count == 1
        assert client.credit_status().consumed == CREDITS_LIST_QUERY

    def test_empty_input_spends_nothing(self):
        session = FakeSession(FakeResponse(200, openalex_batch([])))
        client = make_openalex(session)
        assert client.get_works_batch([]) == []
        assert session.call_count == 0
        assert client.credit_status().consumed == 0

    def test_singleton_fetch_costs_exactly_one_credit(self):
        session = FakeSession(FakeResponse(200, openalex_work()))
        client = make_openalex(session)
        client.get_work_by_doi("10.1234/abc")
        assert client.credit_status().consumed == CREDITS_SINGLETON == 1

    def test_credits_are_counted_even_when_the_call_fails(self):
        """A request that times out still consumed budget upstream. Counting only
        successes would walk us into a 409 believing we had headroom."""
        session = ExplodingSession()
        client = make_openalex(session)
        with pytest.raises(UpstreamUnavailable):
            client.get_work_by_doi("10.1234/abc")
        assert client.credit_status().consumed == CREDITS_SINGLETON


# ===========================================================================
# Credit guard
# ===========================================================================

class TestCreditGuard:
    def test_refuses_calls_past_the_intake_pause_threshold(self):
        """DECISIONS.md L9: 98% pauses intake."""
        redis_client = FakeRedis()
        client = make_openalex(FakeSession(FakeResponse(200, openalex_work())),
                               redis_client=redis_client, daily_credit_cap=100)
        client.credits.consume(99)

        with pytest.raises(CreditsExhausted, match="credit guard"):
            client.get_work_by_doi("10.1234/abc")

    def test_allows_calls_below_the_threshold(self):
        client = make_openalex(FakeSession(FakeResponse(200, openalex_work())),
                               daily_credit_cap=100)
        client.credits.consume(50)
        assert client.get_work_by_doi("10.1234/abc") is not None

    def test_guard_can_be_disabled_for_backfill_tooling(self):
        client = make_openalex(FakeSession(FakeResponse(200, openalex_work())),
                               daily_credit_cap=10, enforce_guard=False)
        client.credits.consume(100)
        assert client.get_work_by_doi("10.1234/abc") is not None

    @pytest.mark.parametrize(
        "consumed,deep_scans,traversal,intake",
        [
            (0, True, True, True),
            (59, True, True, True),
            (60, True, True, True),     # warn only
            (80, False, True, True),    # no new deep scans
            (92, False, False, True),   # defer traversal
            (98, False, False, False),  # pause intake
            (100, False, False, False),
        ],
    )
    def test_threshold_ladder(self, consumed, deep_scans, traversal, intake):
        """DECISIONS.md L9: 60% warn, 80% no deep scans, 92% defer, 98% pause."""
        counter = CreditCounter(FakeRedis(), 100)
        counter.consume(consumed)
        status = counter.status()
        assert status.allow_new_deep_scans is deep_scans
        assert status.allow_traversal is traversal
        assert status.allow_intake is intake

    def test_warn_threshold(self):
        counter = CreditCounter(FakeRedis(), 100)
        counter.consume(59)
        assert counter.status().should_warn is False
        counter.consume(1)
        assert counter.status().should_warn is True

    def test_pause_threshold_matches_decisions_md(self):
        assert GUARD_PAUSE_INTAKE_PCT == 98

    def test_counter_degrades_to_local_when_redis_is_down(self):
        """A dead cache must not take the product down."""
        counter = CreditCounter(BrokenRedis(), 1000)
        counter.consume(10)
        counter.consume(5)
        assert counter.status().consumed == 15


# ===========================================================================
# HTTP error handling — docs/03 §6 failure matrix
# ===========================================================================

class TestErrorHandling:
    def _client(self, responses, **kwargs):
        return HttpClient(
            base_url="https://example.test", user_agent="test",
            session=FakeSession(responses), sleep=no_sleep, **kwargs,
        )

    def test_404_raises_not_found_and_is_never_retried(self):
        """docs/03 §6: a Crossref 404 is a legitimate result mapping to verdict
        UNVERIFIABLE. Retrying it wastes budget for the same answer."""
        session = FakeSession(FakeResponse(404))
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, sleep=no_sleep)
        with pytest.raises(UpstreamNotFound):
            client.get("/thing")
        assert session.call_count == 1

    def test_409_raises_credits_exhausted_and_is_never_retried(self):
        """OpenAlex signals credit exhaustion with 409. The answer will not change
        until the daily window rolls, so retrying is pointless."""
        session = FakeSession(FakeResponse(409))
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, sleep=no_sleep)
        with pytest.raises(CreditsExhausted):
            client.get("/thing")
        assert session.call_count == 1

    @pytest.mark.parametrize("status", [401, 403])
    def test_auth_errors_fail_loudly_and_do_not_degrade(self, status):
        """docs/03 §6: a revoked key must fail loudly to the admin, never silently
        degrade to the 100-credit anonymous pool."""
        session = FakeSession(FakeResponse(status))
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, sleep=no_sleep)
        with pytest.raises(UpstreamAuthError, match="do NOT fall back"):
            client.get("/thing")
        assert session.call_count == 1

    def test_429_is_retried(self):
        """The one 4xx that means 'ask again later'."""
        session = FakeSession([
            FakeResponse(429), FakeResponse(429),
            FakeResponse(200, {"ok": True}),
        ])
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, sleep=no_sleep)
        assert client.get("/thing") == {"ok": True}
        assert session.call_count == 3
        assert client.retry_count == 2

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    def test_5xx_is_retried_then_reported_unavailable(self, status):
        session = FakeSession(FakeResponse(status))
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, sleep=no_sleep, max_retries=3)
        with pytest.raises(UpstreamUnavailable):
            client.get("/thing")
        assert session.call_count == 4   # initial + 3 retries

    def test_400_is_not_retried(self):
        """A client-side mistake. Retrying repeats it."""
        session = FakeSession(FakeResponse(400))
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, sleep=no_sleep)
        with pytest.raises(UpstreamError):
            client.get("/thing")
        assert session.call_count == 1

    def test_network_failure_is_retried_then_reported_unavailable(self):
        session = ExplodingSession()
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, sleep=no_sleep, max_retries=2)
        with pytest.raises(UpstreamUnavailable):
            client.get("/thing")
        assert session.call_count == 3

    def test_200_with_unparseable_body_is_an_error(self):
        session = FakeSession(FakeResponse(200, raise_on_json=True))
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, sleep=no_sleep)
        with pytest.raises(UpstreamError, match="not JSON"):
            client.get("/thing")

    def test_timeout_is_passed_to_the_transport(self):
        """docs/03 §6: a hung upstream must never hold a worker."""
        session = FakeSession(FakeResponse(200, {}))
        client = HttpClient(base_url="https://example.test", user_agent="t",
                            session=session, timeout=10.0)
        client.get("/thing")
        assert session.requests[0]["timeout"] == 10.0

    def test_openalex_404_returns_none_rather_than_raising(self):
        """A reference whose DOI does not exist upstream is UNVERIFIABLE, which
        the caller handles — it is not an exceptional condition."""
        client = make_openalex(FakeSession(FakeResponse(404)))
        assert client.get_work_by_doi("10.1234/missing") is None


# ===========================================================================
# Rate limiter and semaphore
# ===========================================================================

class TestRateLimiter:
    def test_allows_requests_up_to_the_limit_without_blocking(self):
        limiter = RedisRateLimiter(FakeRedis(), "test", per_second=5)
        for _ in range(5):
            limiter.acquire(max_wait=0.5)

    def test_is_shared_through_redis_not_per_process(self):
        """THE reason this is Redis-backed. Two limiter instances standing in for
        two worker processes must share one budget: with private limiters the real
        rate would be 10N req/s, and the ceiling would be breached by exactly the
        factor nobody notices until the key is throttled."""
        redis_client = FakeRedis()
        worker_a = RedisRateLimiter(redis_client, "shared", per_second=3)
        worker_b = RedisRateLimiter(redis_client, "shared", per_second=3)

        worker_a.acquire(max_wait=0.5)
        worker_a.acquire(max_wait=0.5)
        worker_b.acquire(max_wait=0.5)

        counters = [v for k, v in redis_client.strings.items() if "shared" in k]
        assert sum(counters) == 3, "the two limiters did not share a counter"

    def test_degrades_open_when_redis_is_down(self):
        """A dead cache must not take the product down; the upstream's own limiter
        is the real backstop."""
        limiter = RedisRateLimiter(BrokenRedis(), "test", per_second=1000)
        limiter.acquire(max_wait=0.5)

    def test_works_with_no_redis_at_all(self):
        limiter = RedisRateLimiter(None, "test", per_second=1000)
        limiter.acquire()


class TestSemaphore:
    def test_grants_up_to_capacity(self):
        """docs/03 §1.2: Crossref's polite pool allows 3 concurrent requests."""
        redis_client = FakeRedis()
        held = [RedisSemaphore(redis_client, "crossref", 3) for _ in range(3)]
        for sem in held:
            sem.acquire(max_wait=0.5)
        assert redis_client.zcard("ric:semaphore:crossref") == 3

    def test_refuses_beyond_capacity(self):
        redis_client = FakeRedis()
        for _ in range(3):
            RedisSemaphore(redis_client, "crossref", 3).acquire(max_wait=0.5)
        with pytest.raises(UpstreamUnavailable):
            RedisSemaphore(redis_client, "crossref", 3).acquire(max_wait=0.3)

    def test_release_frees_a_permit(self):
        redis_client = FakeRedis()
        sem = RedisSemaphore(redis_client, "crossref", 1)
        sem.acquire(max_wait=0.5)
        sem.release()
        assert redis_client.zcard("ric:semaphore:crossref") == 0
        RedisSemaphore(redis_client, "crossref", 1).acquire(max_wait=0.5)

    def test_stale_permits_are_reclaimed(self):
        """Free-tier hosting kills workers routinely. A crashed holder must not
        leak a permit forever."""
        redis_client = FakeRedis()
        redis_client.zadd("ric:semaphore:crossref", {"dead-worker": 0.0})
        sem = RedisSemaphore(redis_client, "crossref", 1, stale_after=1.0)
        sem.acquire(max_wait=0.5)

    def test_context_manager_releases_on_exception(self):
        redis_client = FakeRedis()
        with pytest.raises(RuntimeError):
            with RedisSemaphore(redis_client, "crossref", 1):
                raise RuntimeError("boom")
        assert redis_client.zcard("ric:semaphore:crossref") == 0

    def test_degrades_open_when_redis_is_down(self):
        RedisSemaphore(BrokenRedis(), "crossref", 3).acquire(max_wait=0.5)


# ===========================================================================
# OpenAlex payload parsing
# ===========================================================================

class TestShortId:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("https://openalex.org/W2741809807", "W2741809807"),
            ("W2741809807", "W2741809807"),
            ("w2741809807", "W2741809807"),
            ("https://openalex.org/W123/", "W123"),
            (None, None),
            ("", None),
        ],
    )
    def test_normalises_to_the_short_form(self, raw, expected):
        """OpenAlex returns URL-form ids but accepts short ones in filters, and
        paper.openalex_id is VARCHAR(32). Normalising at the boundary stops both
        forms reaching the database and creating duplicate paper rows — the same
        failure normalise_doi prevents for DOIs."""
        assert short_id(raw) == expected


class TestParseWork:
    def test_extracts_the_fields_docs_03_names(self):
        work = parse_work(openalex_work(
            openalex_id="W500", doi="10.1234/XYZ", title="Deep Learning",
            year=2023, is_retracted=True, referenced=["W1", "W2"],
        ))
        assert work.openalex_id == "W500"
        assert work.doi == "10.1234/xyz"          # normalised
        assert work.title == "Deep Learning"
        assert work.publication_year == 2023
        assert work.is_retracted is True
        assert work.referenced_works == ["W1", "W2"]
        assert work.venue_name == "Journal of Tests"
        assert work.venue_issn_l == "1234-5678"

    def test_doi_is_normalised(self):
        work = parse_work(openalex_work(doi="10.1002/JSC.2630"))
        assert work.doi == "10.1002/jsc.2630"

    def test_referenced_works_are_reduced_to_short_ids(self):
        work = parse_work(openalex_work(referenced=["W10", "W20", "W30"]))
        assert work.referenced_works == ["W10", "W20", "W30"]

    def test_tolerates_a_completely_empty_payload(self):
        """Upstream payloads change shape without notice (docs/04 §6). A missing
        field must yield None here, not a KeyError inside a worker."""
        work = parse_work({})
        assert work.openalex_id is None
        assert work.doi is None
        assert work.is_retracted is False
        assert work.referenced_works == []

    def test_tolerates_missing_venue(self):
        work = parse_work(openalex_work(venue=None))
        assert work.venue_name is None

    def test_pubmed_id_is_reduced_from_its_url_form(self):
        work = parse_work(openalex_work(pmid="34567890"))
        assert work.pubmed_id == "34567890"

    def test_title_retraction_prefix_is_detected(self):
        """OpenAlex prefixes retracted titles with 'RETRACTED: '
        (data-inspection.md §10.4). A useful tie-breaker, deliberately not a
        primary signal — it is a display convention, not a data field."""
        work = parse_work(openalex_work(title="RETRACTED: On malware detection"))
        assert work.title_signals_retraction is True
        assert parse_work(openalex_work(title="A normal paper")) \
            .title_signals_retraction is False

    def test_has_reference_data_distinguishes_empty_from_absent(self):
        """41% of real works have zero referenced_works
        (data-inspection.md §10.1), so an empty list is far more often a coverage
        gap than evidence of a clean bibliography."""
        assert parse_work(openalex_work(referenced=["W1"])).has_reference_data
        assert not parse_work(openalex_work(referenced=[])).has_reference_data


class TestExpandReferences:
    def test_returns_an_edge_map(self):
        works = [
            openalex_work(openalex_id="W1", referenced=["W10", "W11"]),
            openalex_work(openalex_id="W2", referenced=["W20"]),
        ]
        client = make_openalex(FakeSession(FakeResponse(200, openalex_batch(works))))
        assert client.expand_references(["W1", "W2"]) == {
            "W1": ["W10", "W11"],
            "W2": ["W20"],
        }

    def test_present_with_empty_list_differs_from_absent(self):
        """A work present with no references means OpenAlex holds none; a work
        absent means we never got an answer. The caller writes refs_fetched_at
        only for the former, which is what keeps a coverage gap from
        masquerading as a clean result."""
        works = [openalex_work(openalex_id="W1", referenced=[])]
        client = make_openalex(FakeSession(FakeResponse(200, openalex_batch(works))))
        edges = client.expand_references(["W1", "W2"])
        assert edges == {"W1": []}
        assert "W1" in edges and "W2" not in edges


class TestOpenAlexConstruction:
    def test_requires_an_api_key(self):
        """docs/03 §1.1: without a key the quota is 100 credits/day then 409.
        Starting in that state would look fine and fail in production."""
        with pytest.raises(ValueError, match="OPENALEX_API_KEY is required"):
            OpenAlexClient("", session=FakeSession(FakeResponse(200, {})))

    def test_sends_the_api_key_and_mailto(self):
        session = FakeSession(FakeResponse(200, openalex_work()))
        make_openalex(session).get_work_by_doi("10.1234/abc")
        params = session.requests[0]["params"]
        assert params["api_key"] == "test-key"
        assert params["mailto"] == "t@example.test"

    def test_invalid_doi_short_circuits_without_spending_credits(self):
        session = FakeSession(FakeResponse(200, openalex_work()))
        client = make_openalex(session)
        assert client.get_work_by_doi("not-a-doi") is None
        assert session.call_count == 0
        assert client.credit_status().consumed == 0


# ===========================================================================
# Crossref
# ===========================================================================

class TestCrossrefRetractionCheck:
    def _client(self, payload, **kwargs):
        return CrossrefClient(
            mailto="t@example.test", redis_client=FakeRedis(),
            session=FakeSession(FakeResponse(200, payload)), **kwargs,
        )

    def test_detects_a_retraction_from_update_to(self):
        client = self._client(crossref_single(crossref_work(
            updates=[{"type": "retraction", "DOI": "10.1234/notice"}]
        )))
        result = client.check_retraction("10.1234/abc")
        assert result["found"] is True
        assert result["retracted"] is True
        assert result["notices"][0]["nature"] == "Retraction"

    def test_detects_an_expression_of_concern_as_concern_not_retraction(self):
        client = self._client(crossref_single(crossref_work(
            updates=[{"type": "expression_of_concern", "DOI": "10.1234/eoc"}]
        )))
        result = client.check_retraction("10.1234/abc")
        assert result["retracted"] is False
        assert result["concern"] is True

    def test_a_correction_is_neither_retraction_nor_concern(self):
        client = self._client(crossref_single(crossref_work(
            updates=[{"type": "correction", "DOI": "10.1234/corr"}]
        )))
        result = client.check_retraction("10.1234/abc")
        assert result["retracted"] is False
        assert result["concern"] is False

    def test_clean_work_reports_found_but_not_retracted(self):
        """Crucially different from not found. The waterfall must record WHAT EACH
        SOURCE SAID, and 'Crossref has this work and reports no retraction' is a
        different fact from 'Crossref has never heard of it'."""
        client = self._client(crossref_single(crossref_work(updates=[])))
        result = client.check_retraction("10.1234/abc")
        assert result["found"] is True
        assert result["retracted"] is False

    def test_unknown_doi_reports_not_found_with_null_verdict(self):
        client = CrossrefClient(
            mailto="t@example.test", redis_client=FakeRedis(),
            session=FakeSession(FakeResponse(404)),
        )
        result = client.check_retraction("10.1234/missing")
        assert result["found"] is False
        assert result["retracted"] is None, (
            "an absent record must not be reported as 'not retracted'"
        )

    def test_unrecognised_update_type_is_surfaced_not_coerced(self):
        """A new upstream value means retraction.nature needs a migration.
        Silently misclassifying it would hide that."""
        work = parse_crossref(crossref_work(
            updates=[{"type": "some_new_notice_type", "DOI": "10.1234/x"}]
        ))
        assert work.unknown_update_types == ["some_new_notice_type"]
        assert work.is_retracted is False


class TestCrossrefParsing:
    def test_extracts_metadata(self):
        work = parse_crossref(crossref_work(
            doi="10.1234/ABC", title="A Study", year=2021,
            container="Nature", issn="0028-0836", authors=["Kumar", "Rao"],
        ))
        assert work.doi == "10.1234/abc"
        assert work.title == "A Study"
        assert work.publication_year == 2021
        assert work.venue_name == "Nature"
        assert work.author_surnames == ["Kumar", "Rao"]

    @pytest.mark.parametrize(
        "payload,expected",
        [
            ({"issued": {"date-parts": [[2020, 1, 1]]}}, 2020),
            ({"published-print": {"date-parts": [[2019]]}}, 2019),
            ({"issued": {"date-parts": [[]]}}, None),
            ({"issued": {}}, None),
            ({}, None),
            ({"issued": {"date-parts": "malformed"}}, None),
        ],
    )
    def test_year_extraction_tolerates_crossrefs_nested_shape(self, payload,
                                                              expected):
        """Crossref dates are {"date-parts": [[2024, 3, 15]]} — a list of lists,
        because a work can carry several dates. Every level is optional in
        practice."""
        assert parse_crossref(payload).publication_year == expected

    def test_tolerates_an_empty_payload(self):
        work = parse_crossref({})
        assert work.doi is None
        assert work.is_retracted is False
        assert work.updates == []


class TestCrossrefBibliographicQuery:
    def test_returns_candidates_without_deciding_the_match(self):
        """The M1 threshold of 0.82 is a product decision in DECISIONS.md, not a
        property of the search, so this method deliberately does not apply it."""
        # Registrant codes are 4-9 digits, so "10.1/a" is not a valid DOI and
        # normalise_doi correctly rejects it. Fixtures must use well-formed DOIs
        # or they test the validator rather than the client.
        payload = crossref_list([
            crossref_work(doi="10.1234/a", title="First candidate"),
            crossref_work(doi="10.5678/b", title="Second candidate"),
        ])
        client = CrossrefClient(
            mailto="t@example.test", redis_client=FakeRedis(),
            session=FakeSession(FakeResponse(200, payload)),
        )
        candidates = client.query_bibliographic("Kumar R. Something. 2019.")
        assert [c.doi for c in candidates] == ["10.1234/a", "10.5678/b"]

    def test_blank_query_makes_no_request(self):
        session = FakeSession(FakeResponse(200, crossref_list([])))
        client = CrossrefClient(mailto="t@example.test",
                                redis_client=FakeRedis(), session=session)
        assert client.query_bibliographic("   ") == []
        assert session.call_count == 0

    def test_rows_is_clamped_to_a_sane_range(self):
        session = FakeSession(FakeResponse(200, crossref_list([])))
        client = CrossrefClient(mailto="t@example.test",
                                redis_client=FakeRedis(), session=session)
        client.query_bibliographic("something", rows=9999)
        assert int(session.requests[0]["params"]["rows"]) <= 20

    def test_sends_mailto_for_the_polite_pool(self):
        """Free, and triples every limit (docs/03 §1.2)."""
        session = FakeSession(FakeResponse(200, crossref_list([])))
        client = CrossrefClient(mailto="t@example.test",
                                redis_client=FakeRedis(), session=session)
        client.query_bibliographic("something")
        assert session.requests[0]["params"]["mailto"] == "t@example.test"


class TestCrossrefPoolSelection:
    def test_without_mailto_it_warns_and_uses_the_public_pool(self, caplog):
        import logging

        with caplog.at_level(logging.WARNING):
            CrossrefClient(redis_client=FakeRedis(),
                           session=FakeSession(FakeResponse(200, {})))
        assert any("PUBLIC pool" in r.message for r in caplog.records)


# ===========================================================================
# Raw payload archiving — the hook into MongoDB
# ===========================================================================

class TestRawArchiving:
    def test_openalex_payloads_are_handed_to_the_store(self):
        archived: list[tuple] = []
        client = make_openalex(
            FakeSession(FakeResponse(200, openalex_work())),
            raw_store=lambda source, key, payload: archived.append(
                (source, key, payload)
            ),
        )
        client.get_work_by_doi("10.1234/abc")
        assert len(archived) == 1
        assert archived[0][0] == "openalex"
        assert archived[0][1] == "doi:10.1234/abc"

    def test_a_failing_store_does_not_fail_the_fetch(self):
        """Archiving exists for later audit and reprocessing (docs/04 §6).
        Failing to archive must never fail a user's submission."""
        def broken_store(*_args):
            raise RuntimeError("mongo is down")

        client = make_openalex(FakeSession(FakeResponse(200, openalex_work())),
                               raw_store=broken_store)
        assert client.get_work_by_doi("10.1234/abc") is not None

    def test_crossref_payloads_are_archived(self):
        archived: list[tuple] = []
        client = CrossrefClient(
            mailto="t@example.test", redis_client=FakeRedis(),
            session=FakeSession(FakeResponse(200, crossref_single(crossref_work()))),
            raw_store=lambda source, key, payload: archived.append(
                (source, key, payload)
            ),
        )
        client.get_work("10.1234/abc")
        assert archived and archived[0][0] == "crossref"

    def test_no_store_means_no_archiving_and_no_error(self):
        client = make_openalex(FakeSession(FakeResponse(200, openalex_work())))
        assert client.get_work_by_doi("10.1234/abc") is not None
