"""Integration tests for the MongoDB raw-payload archive.

This is the graded SQL/NoSQL integration (docs/05 §1, docs/04 §6). The tests
exercise the three properties that justify Mongo over MySQL for this data:
variable schema, write-once idempotency, and reprocessing without re-spending
API credits.

Runs against a SEPARATE `ric_mongo_test` database so the real archive is never
touched. Skips cleanly when MongoDB is unreachable.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest

from app.repositories import mongo


@pytest.fixture(scope="module")
def mongo_db():
    """A throwaway Mongo database, dropped after the module finishes."""
    pytest.importorskip("pymongo")
    from pymongo import MongoClient

    uri = os.environ.get("MONGO_URI", "mongodb://localhost:27017")
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=3000)
        client.admin.command("ping")
    except Exception as exc:
        pytest.skip(
            f"MongoDB unreachable ({type(exc).__name__}) — "
            "is `docker compose up -d mongo` running?"
        )

    db = client["ric_mongo_test"]
    mongo.ensure_indexes(db)
    yield db
    client.drop_database("ric_mongo_test")
    client.close()


@pytest.fixture(autouse=True)
def clean_collection(mongo_db):
    """Empty the collection between tests without dropping its indexes."""
    mongo_db[mongo.RAW_RESPONSES].delete_many({})
    yield


# ===========================================================================
# Connectivity and setup
# ===========================================================================

class TestConnection:
    def test_connect_pings_rather_than_connecting_lazily(self):
        """pymongo connects lazily, so a bad URI produces no error until the
        first operation — surfacing as a mysterious failure deep inside a worker.
        connect() pings up front so a misconfiguration fails at the boundary."""
        with pytest.raises(mongo.MongoUnavailable, match="cannot reach MongoDB"):
            os.environ["MONGO_URI"] = "mongodb://127.0.0.1:1"  # nothing listening
            try:
                mongo.connect(timeout_ms=300)
            finally:
                os.environ.pop("MONGO_URI", None)

    def test_ensure_indexes_is_idempotent(self, mongo_db):
        first = mongo.ensure_indexes(mongo_db)
        second = mongo.ensure_indexes(mongo_db)
        assert first == second

    def test_all_three_indexes_exist(self, mongo_db):
        names = set(mongo_db[mongo.RAW_RESPONSES].index_information().keys())
        assert "uq_source_key" in names
        assert "idx_fetched_at" in names
        assert "ttl_fetched_at" in names

    def test_ttl_index_bounds_archive_growth(self, mongo_db):
        """A TTL index means MongoDB sweeps old documents itself — no cron job.
        These payloads hold only public bibliographic metadata, so the retention
        window is a storage decision rather than a DPDP one."""
        info = mongo_db[mongo.RAW_RESPONSES].index_information()
        ttl = info["ttl_fetched_at"]
        assert ttl["expireAfterSeconds"] == mongo.DEFAULT_RETENTION_DAYS * 86400


# ===========================================================================
# Variable schema — the first reason this is not in MySQL
# ===========================================================================

class TestVariableSchema:
    def test_stores_a_deeply_nested_payload_verbatim(self, mongo_db):
        """A single OpenAlex Work nests ids, primary_location.source,
        authorships[] and referenced_works[] to arbitrary depth. Forcing that
        into columns would mean a migration every time OpenAlex adds a field."""
        payload = {
            "id": "https://openalex.org/W1",
            "ids": {"doi": "https://doi.org/10.1234/abc", "pmid": "123"},
            "primary_location": {
                "source": {
                    "display_name": "Nature",
                    "issn": ["0028-0836"],
                    "host_organization_lineage": ["P1", "P2", "P3"],
                }
            },
            "authorships": [
                {"author": {"display_name": "A"},
                 "institutions": [{"display_name": "I", "country_code": "IN"}]},
            ],
            "referenced_works": [f"W{i}" for i in range(40)],
        }
        mongo.store_raw_response(mongo_db, "openalex", "W1", payload)
        stored = mongo.get_raw_response(mongo_db, "openalex", "W1")
        assert stored["payload"] == payload

    def test_two_payloads_with_different_shapes_coexist(self, mongo_db):
        """No schema migration between them — the point of a document store."""
        mongo.store_raw_response(mongo_db, "openalex", "a", {"only": "this"})
        mongo.store_raw_response(
            mongo_db, "crossref", "b",
            {"totally": {"different": ["shape", 1, None, {"nested": True}]}},
        )
        assert mongo.get_raw_response(mongo_db, "openalex", "a")["payload"] \
            == {"only": "this"}
        assert mongo.get_raw_response(mongo_db, "crossref", "b")["payload"][
            "totally"]["different"][0] == "shape"

    def test_the_same_key_can_exist_under_two_sources(self, mongo_db):
        """OpenAlex and Crossref both answer for the same DOI, and their answers
        must be archived separately — the waterfall's whole purpose is recording
        what EACH source said."""
        mongo.store_raw_response(mongo_db, "openalex", "doi:10.1234/abc",
                                 {"is_retracted": True})
        mongo.store_raw_response(mongo_db, "crossref", "doi:10.1234/abc",
                                 {"update-to": []})
        assert mongo.get_raw_response(
            mongo_db, "openalex", "doi:10.1234/abc")["payload"]["is_retracted"] \
            is True
        assert mongo.get_raw_response(
            mongo_db, "crossref", "doi:10.1234/abc")["payload"]["update-to"] == []


# ===========================================================================
# Write-once idempotency
# ===========================================================================

class TestIdempotency:
    def test_archiving_twice_keeps_one_document(self, mongo_db):
        """The unique index on (source, key) matters because the traversal
        legitimately re-encounters popular papers often — docs/03 §4.2 notes the
        same famous paper appears dozens of times in a 3-hop neighbourhood."""
        for _ in range(5):
            mongo.store_raw_response(mongo_db, "openalex", "W1", {"v": 1})
        assert mongo_db[mongo.RAW_RESPONSES].count_documents(
            {"source": "openalex", "key": "W1"}
        ) == 1

    def test_fetch_count_increments(self, mongo_db):
        for _ in range(3):
            mongo.store_raw_response(mongo_db, "openalex", "W1", {"v": 1})
        assert mongo.get_raw_response(mongo_db, "openalex", "W1")["fetch_count"] == 3

    def test_first_fetched_at_is_preserved_across_refetches(self, mongo_db):
        """$setOnInsert: the first-seen timestamp is an audit fact and must not be
        overwritten by a later fetch."""
        mongo.store_raw_response(mongo_db, "openalex", "W1", {"v": 1})
        first = mongo.get_raw_response(mongo_db, "openalex", "W1")["first_fetched_at"]
        mongo.store_raw_response(mongo_db, "openalex", "W1", {"v": 2})
        assert mongo.get_raw_response(
            mongo_db, "openalex", "W1")["first_fetched_at"] == first

    def test_reports_whether_the_payload_is_new(self, mongo_db):
        first = mongo.store_raw_response(mongo_db, "openalex", "W1", {"v": 1})
        second = mongo.store_raw_response(mongo_db, "openalex", "W1", {"v": 1})
        assert first["is_new"] is True
        assert second["is_new"] is False


class TestChangeDetection:
    def test_identical_payload_is_not_reported_as_changed(self, mongo_db):
        mongo.store_raw_response(mongo_db, "openalex", "W1", {"a": 1, "b": 2})
        result = mongo.store_raw_response(mongo_db, "openalex", "W1",
                                          {"b": 2, "a": 1})  # key order differs
        assert result["changed"] is False, (
            "the digest must be order-independent"
        )

    def test_changed_payload_is_detected(self, mongo_db):
        """Lets us tell 'upstream said the same thing again' from 'upstream
        changed its answer' — the question the waterfall needs when sources
        conflict, answered without diffing nested JSON by hand."""
        mongo.store_raw_response(mongo_db, "openalex", "W1",
                                 {"is_retracted": False})
        result = mongo.store_raw_response(mongo_db, "openalex", "W1",
                                          {"is_retracted": True})
        assert result["changed"] is True

    def test_digest_is_stable_for_equal_payloads(self):
        assert mongo.payload_digest({"a": 1, "b": [1, 2]}) \
            == mongo.payload_digest({"b": [1, 2], "a": 1})

    def test_digest_differs_for_different_payloads(self):
        assert mongo.payload_digest({"a": 1}) != mongo.payload_digest({"a": 2})

    def test_find_changed_responses_excludes_the_bulky_payload(self, mongo_db):
        """The admin page needs the metadata, not megabytes of JSON."""
        mongo.store_raw_response(mongo_db, "openalex", "W1", {"big": "x" * 1000})
        mongo.store_raw_response(mongo_db, "openalex", "W1", {"big": "y" * 1000})
        rows = mongo.find_changed_responses(mongo_db, "openalex")
        assert len(rows) == 1
        assert "payload" not in rows[0]
        assert rows[0]["fetch_count"] == 2

    def test_find_changed_ignores_once_fetched_documents(self, mongo_db):
        mongo.store_raw_response(mongo_db, "openalex", "W1", {"v": 1})
        assert mongo.find_changed_responses(mongo_db, "openalex") == []


# ===========================================================================
# Reprocessing — the strongest justification
# ===========================================================================

class TestReprocessing:
    def test_archived_payload_can_be_reparsed_without_refetching(self, mongo_db):
        """THE argument for this collection.

        parse_work keeps only a narrow projection. If the matching logic improves,
        or a field we currently ignore turns out to matter, the whole corpus can be
        re-derived offline at zero credit cost. Without this archive, improving
        the parser would mean paying OpenAlex again for data already fetched.
        """
        from app.clients.openalex import parse_work
        from tests.fakes import openalex_work

        raw = openalex_work(openalex_id="W42", doi="10.1234/reparse",
                            referenced=["W1", "W2", "W3"])
        mongo.store_raw_response(mongo_db, "openalex", "W42", raw)

        # Later: re-derive the projection from the archive, no network involved.
        archived = mongo.get_raw_response(mongo_db, "openalex", "W42")
        reparsed = parse_work(archived["payload"])

        assert reparsed.openalex_id == "W42"
        assert reparsed.doi == "10.1234/reparse"
        assert reparsed.referenced_works == ["W1", "W2", "W3"]

    def test_stats_report_counts_per_source(self, mongo_db):
        """Backs the admin health page (docs/04 §8)."""
        mongo.store_raw_response(mongo_db, "openalex", "a", {})
        mongo.store_raw_response(mongo_db, "openalex", "b", {})
        mongo.store_raw_response(mongo_db, "crossref", "c", {})
        stats = mongo.collection_stats(mongo_db)
        assert stats["total"] == 3
        assert stats["by_source"] == {"openalex": 2, "crossref": 1}
        assert isinstance(stats["newest_fetched_at"], datetime)

    def test_stats_on_an_empty_collection(self, mongo_db):
        stats = mongo.collection_stats(mongo_db)
        assert stats["total"] == 0
        assert stats["by_source"] == {}
        assert stats["newest_fetched_at"] is None


# ===========================================================================
# The raw_store callables the clients consume
# ===========================================================================

class TestRawStoreFactory:
    def test_make_raw_store_writes_through(self, mongo_db):
        """The indirection keeps clients/ from importing repositories/, which
        would violate the layering rule in docs/04 §3."""
        store = mongo.make_raw_store(mongo_db)
        store("openalex", "W9", {"hello": "world"})
        assert mongo.get_raw_response(mongo_db, "openalex", "W9")["payload"] \
            == {"hello": "world"}

    def test_safe_store_is_a_noop_when_mongo_is_unreachable(self):
        """Archiving exists for later audit. Losing it must never fail a user's
        submission, so this degrades to silence rather than raising."""
        def broken_factory():
            raise mongo.MongoUnavailable("down")

        store = mongo.make_safe_raw_store(broken_factory)
        store("openalex", "W1", {"v": 1})   # must not raise
        store("openalex", "W2", {"v": 2})   # and must stay quiet afterwards

    def test_safe_store_writes_when_mongo_is_available(self, mongo_db):
        store = mongo.make_safe_raw_store(lambda: mongo_db)
        store("openalex", "W10", {"ok": True})
        assert mongo.get_raw_response(mongo_db, "openalex", "W10") is not None

    def test_client_archives_through_the_real_store(self, mongo_db):
        """End to end: an OpenAlex client wired to the real Mongo store."""
        from app.clients.openalex import OpenAlexClient
        from tests.fakes import FakeResponse, FakeSession, openalex_work

        client = OpenAlexClient(
            "test-key", mailto="t@example.test",
            session=FakeSession(FakeResponse(200, openalex_work(doi="10.1234/e2e"))),
            raw_store=mongo.make_raw_store(mongo_db),
        )
        client.get_work_by_doi("10.1234/e2e")

        stored = mongo.get_raw_response(mongo_db, "openalex", "doi:10.1234/e2e")
        assert stored is not None
        assert stored["payload"]["is_retracted"] is False


# ===========================================================================
# The split rule itself
# ===========================================================================

class TestSqlNoSqlSplitRule:
    def test_this_collection_is_never_on_the_user_facing_path(self, mongo_db):
        """The split rule (docs/04 §6): if the user-facing report depends on it,
        it is in MySQL; if it exists so we can reprocess or audit later, it is in
        MongoDB.

        Asserted structurally: nothing in app/web/ or app/services/ may import
        the Mongo repository, because no report rendering reads this collection.
        """
        from pathlib import Path

        project_root = Path(__file__).resolve().parent.parent
        offenders: list[str] = []
        for layer in ("web", "services"):
            for path in (project_root / "app" / layer).rglob("*.py"):
                text = path.read_text(encoding="utf-8")
                if "repositories.mongo" in text or "import mongo" in text:
                    offenders.append(str(path.relative_to(project_root)))

        assert not offenders, (
            f"the user-facing path must not read the raw archive: {offenders}"
        )
