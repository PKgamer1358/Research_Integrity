"""MongoDB repository — raw upstream API payloads.

THE GRADED SQL/NoSQL JUSTIFICATION (docs/05 §1, docs/04 §6). The split rule, in
one sentence, is the thing to be able to say in a viva:

    If the user-facing report depends on it, it lives in MySQL.
    If it exists so we can reprocess or audit later, it lives in MongoDB.

That is a principled division, not "we used both because the rubric asked for
two". Applied here:

  MySQL holds `paper`, `citation`, `retraction`, `report_item` — fixed schemas,
  foreign keys, relational queries, and a recursive CTE over a self-referencing
  table. Referential integrity matters: a report item must point at a real paper.

  MongoDB holds `raw_api_responses` — the COMPLETE JSON exactly as OpenAlex and
  Crossref returned it. Three properties make it the wrong fit for MySQL:

    1. VARIABLE SCHEMA. Upstream payloads change shape without notice. A single
       OpenAlex Work nests `ids`, `primary_location.source`, `authorships[]` and
       `referenced_works[]` to arbitrary depth. Forcing that into columns means a
       migration every time OpenAlex adds a field — and they do, without telling
       anyone.
    2. WRITE-ONCE, NEVER JOINED. Nothing joins these documents to anything. They
       are keyed, fetched whole, and never filtered relationally, so the entire
       value proposition of a relational engine is unused.
    3. NOT ON THE USER-FACING PATH. No report rendering reads this collection.
       It exists for audit ("what exactly did OpenAlex say on 3 October?"),
       debugging, and reprocessing after a parser fix — without re-spending API
       credits to re-fetch data we already paid for.

THE REPROCESSING ARGUMENT IS THE STRONGEST ONE. `parse_work` deliberately keeps
only a narrow projection. If the matching logic improves, or a field we currently
ignore turns out to matter, this archive lets the whole corpus be re-derived
offline at zero credit cost. Without it, improving the parser would mean paying
OpenAlex again for data already fetched.
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

RAW_RESPONSES = "raw_api_responses"

# Raw payloads are an audit and reprocessing archive, not a cache, so they are
# kept well beyond the 12-month report retention in DECISIONS.md A11. They hold
# no personal data — only public bibliographic metadata — so retention here is a
# storage question, not a privacy one. Unlike uploads (24h) and reports
# (12 months), there is no DPDP clock on it.
DEFAULT_RETENTION_DAYS = 400


class MongoUnavailable(RuntimeError):
    """Raised when MongoDB cannot be reached and the caller requires it."""


_ENV_LOADED = False


def _mongo_settings() -> tuple[str, str]:
    global _ENV_LOADED
    if not _ENV_LOADED:
        load_dotenv(PROJECT_ROOT / ".env", override=False)
        _ENV_LOADED = True
    uri = os.environ.get("MONGO_URI", "mongodb://localhost:27017")
    database = os.environ.get("MONGO_DB", "ric")
    return uri, database


def connect(*, timeout_ms: int = 3000):
    """Open a MongoDB connection, verifying it actually responds.

    pymongo connects lazily, so a bad URI produces no error until the first
    operation — which would surface as a mysterious failure deep inside a worker.
    This pings up front so a misconfiguration fails at the boundary.
    """
    try:
        from pymongo import MongoClient
    except ImportError as exc:
        raise MongoUnavailable("pymongo is not installed") from exc

    uri, database = _mongo_settings()
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
        client.admin.command("ping")
    except Exception as exc:
        raise MongoUnavailable(
            f"cannot reach MongoDB at {uri}: {type(exc).__name__}. "
            "Is `docker compose up -d mongo` running?"
        ) from exc
    return client[database]


def ensure_indexes(db) -> list[str]:
    """Create the collection's indexes. Idempotent.

    Three indexes, each earning its place:

      uq_source_key   unique on (source, key) — makes archiving IDEMPOTENT. The
                      same work fetched twice updates one document instead of
                      accumulating duplicates, which matters because the
                      traversal legitimately re-encounters popular papers often.
      idx_fetched_at  supports "what did we fetch in this window", the audit
                      query this collection exists for.
      ttl_fetched_at  a TTL index that expires documents after the retention
                      window, so the archive cannot grow without bound. MongoDB
                      sweeps it; no cron job needed.
    """
    collection = db[RAW_RESPONSES]
    created = [
        collection.create_index(
            [("source", 1), ("key", 1)], unique=True, name="uq_source_key"
        ),
        collection.create_index([("fetched_at", -1)], name="idx_fetched_at"),
        collection.create_index(
            [("fetched_at", 1)],
            name="ttl_fetched_at",
            expireAfterSeconds=DEFAULT_RETENTION_DAYS * 24 * 60 * 60,
        ),
    ]
    return created


def payload_digest(payload: Any) -> str:
    """SHA256 over a stable rendering of the payload.

    Lets a caller tell "upstream returned the same thing again" from "upstream
    changed its answer" without diffing nested JSON by hand — which is precisely
    the question the waterfall's disagreement handling needs when sources
    conflict.
    """
    import json

    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def store_raw_response(db, source: str, key: str, payload: Any) -> dict:
    """Archive one raw upstream response. Idempotent on (source, key).

    Returns a small record describing what happened, including whether the
    payload actually CHANGED since the last fetch.
    """
    collection = db[RAW_RESPONSES]
    now = datetime.now(timezone.utc)
    digest = payload_digest(payload)

    previous = collection.find_one(
        {"source": source, "key": key}, {"digest": 1, "fetch_count": 1}
    )
    changed = previous is not None and previous.get("digest") != digest

    collection.update_one(
        {"source": source, "key": key},
        {
            "$set": {
                "source": source,
                "key": key,
                "payload": payload,
                "digest": digest,
                "fetched_at": now,
            },
            "$setOnInsert": {"first_fetched_at": now},
            "$inc": {"fetch_count": 1},
        },
        upsert=True,
    )

    return {
        "source": source,
        "key": key,
        "digest": digest,
        "is_new": previous is None,
        "changed": changed,
        "fetch_count": (previous or {}).get("fetch_count", 0) + 1,
    }


def get_raw_response(db, source: str, key: str) -> dict | None:
    """Retrieve one archived payload, or None."""
    return db[RAW_RESPONSES].find_one({"source": source, "key": key})


def find_changed_responses(db, source: str | None = None,
                           limit: int = 50) -> list[dict]:
    """Payloads fetched more than once — candidates for upstream having changed.

    Useful for the admin page: a work whose OpenAlex payload changed is a work
    whose cached verdict may now be wrong.
    """
    query: dict[str, Any] = {"fetch_count": {"$gt": 1}}
    if source:
        query["source"] = source
    return list(
        db[RAW_RESPONSES]
        .find(query, {"payload": 0})       # exclude the bulky payload
        .sort("fetched_at", -1)
        .limit(limit)
    )


def collection_stats(db) -> dict:
    """Counts and size, for the admin health page (docs/04 §8)."""
    collection = db[RAW_RESPONSES]
    by_source: dict[str, int] = {}
    for row in collection.aggregate([
        {"$group": {"_id": "$source", "n": {"$sum": 1}}}
    ]):
        by_source[row["_id"] or "(unknown)"] = row["n"]

    newest = collection.find_one({}, {"fetched_at": 1}, sort=[("fetched_at", -1)])
    oldest = collection.find_one({}, {"fetched_at": 1}, sort=[("fetched_at", 1)])

    return {
        "total": collection.count_documents({}),
        "by_source": by_source,
        "newest_fetched_at": (newest or {}).get("fetched_at"),
        "oldest_fetched_at": (oldest or {}).get("fetched_at"),
        "indexes": sorted(collection.index_information().keys()),
    }


def make_raw_store(db) -> Callable[[str, str, Any], None]:
    """Build the `(source, key, payload) -> None` callable the clients expect.

    This indirection is what keeps the layering rule in docs/04 §3 intact: the
    clients archive their payloads without importing a storage module, so
    `clients/` never depends on `repositories/`. The wiring happens here, at the
    storage end, and a client constructed without a `raw_store` simply does not
    archive.
    """
    def store(source: str, key: str, payload: Any) -> None:
        store_raw_response(db, source, key, payload)

    return store


def make_safe_raw_store(db_factory=connect) -> Callable[[str, str, Any], None]:
    """A raw_store that degrades to a no-op when MongoDB is unreachable.

    Archiving exists for later audit and reprocessing. Losing it must never fail a
    user's submission, so this logs once and then stays quiet rather than raising
    into a worker. The clients also guard their own archive calls, so this is
    belt-and-braces on a deliberately non-critical path.
    """
    state: dict[str, Any] = {"db": None, "failed": False}

    def store(source: str, key: str, payload: Any) -> None:
        if state["failed"]:
            return
        if state["db"] is None:
            try:
                state["db"] = db_factory()
            except Exception as exc:
                logger.warning(
                    "MongoDB unavailable (%s); raw payload archiving is DISABLED "
                    "for this process. Reports are unaffected.", exc,
                )
                state["failed"] = True
                return
        try:
            store_raw_response(state["db"], source, key, payload)
        except Exception as exc:
            logger.warning("failed to archive %s/%s: %s", source, key, exc)

    return store
