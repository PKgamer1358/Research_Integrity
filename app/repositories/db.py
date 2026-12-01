"""Database connection factory.

The application connects as the user named in MYSQL_USER (ric_web), never as
root. Migrations use root because ric_web deliberately has no DDL rights
(docs/05 §11) — separating those two credentials is the point.

Note for Phase 2: docker-compose grants MYSQL_USER all privileges on the
database automatically, so ric_web is currently more powerful than docs/05 §11
specifies. Migration 002 creates the real ric_app / ric_reader / ric_admin roles
and narrows ric_web to ric_app.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pymysql
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

_ENV_LOADED = False


def _ensure_env() -> None:
    global _ENV_LOADED
    if not _ENV_LOADED:
        load_dotenv(PROJECT_ROOT / ".env", override=False)
        _ENV_LOADED = True


class DatabaseConfigError(RuntimeError):
    """Raised when database connection settings are missing."""


def _connection_kwargs() -> dict:
    _ensure_env()

    password = os.environ.get("MYSQL_PASSWORD", "")
    if not password:
        raise DatabaseConfigError("MYSQL_PASSWORD is not set in the environment")

    host = os.environ.get("MYSQL_HOST", "127.0.0.1")
    # Normalize localhost to 127.0.0.1 to avoid Windows IPv6 resolution latency
    if host in ("localhost", "127.0.0.1"):
        host = "127.0.0.1"

    connect_timeout = float(os.environ.get("MYSQL_CONNECT_TIMEOUT", "2.0"))

    return {
        "host": host,
        "port": int(os.environ.get("MYSQL_PORT", "3306")),
        "user": os.environ.get("MYSQL_USER", "ric_web"),
        "password": password,
        "database": os.environ.get("MYSQL_DB", "ric"),
        "charset": "utf8mb4",
        "connect_timeout": connect_timeout,
    }


def connect(*, autocommit: bool = False) -> pymysql.connections.Connection:
    """Open a connection as the application user (ric_app privileges)."""
    return pymysql.connect(autocommit=autocommit, **_connection_kwargs())


def connect_admin(*, autocommit: bool = False) -> pymysql.connections.Connection:
    """Open a privileged connection, for developer and operator tooling only.

    Migration 004 narrows ric_web to the ric_app role, which deliberately holds no
    DELETE on paper and no DDL at all. Developer tools that need more than the
    application is allowed — tearing down a demo fixture, for instance — must say
    so explicitly by asking for this connection rather than quietly widening
    ric_app's grants to suit a script.

    Never used by request-serving code.
    """
    _ensure_env()
    password = os.environ.get("MYSQL_ROOT_PASSWORD", "")
    if not password:
        raise DatabaseConfigError(
            "MYSQL_ROOT_PASSWORD is not set — admin tooling needs it"
        )
    host = os.environ.get("MYSQL_HOST", "127.0.0.1")
    if host in ("localhost", "127.0.0.1"):
        host = "127.0.0.1"
    connect_timeout = float(os.environ.get("MYSQL_CONNECT_TIMEOUT", "2.0"))
    return pymysql.connect(
        host=host,
        port=int(os.environ.get("MYSQL_PORT", "3306")),
        user="root",
        password=password,
        database=os.environ.get("MYSQL_DB", "ric"),
        charset="utf8mb4",
        connect_timeout=connect_timeout,
        autocommit=autocommit,
    )


def connect_reader(*, autocommit: bool = True) -> pymysql.connections.Connection:
    """Open a READ-ONLY connection for the NL->SQL console (docs/05 §10).

    Authenticated as the ric_query user, which holds the ric_reader role: SELECT
    on bibliographic tables only, and no access whatsoever to app_user,
    submission, integrity_report, report_item or audit_log.

    The NL->SQL console builds queries dynamically and is the application's
    highest-risk injection surface, so it runs on a connection that cannot write
    anything and cannot reach a single user record. Even a total failure of the
    identifier allowlist cannot leak personal data or modify the corpus through
    this connection.

    Created by scripts/setup_db_users.py.
    """
    _ensure_env()
    password = os.environ.get("MYSQL_READER_PASSWORD", "")
    if not password:
        raise DatabaseConfigError(
            "MYSQL_READER_PASSWORD is not set — run scripts/setup_db_users.py"
        )
    host = os.environ.get("MYSQL_HOST", "127.0.0.1")
    if host in ("localhost", "127.0.0.1"):
        host = "127.0.0.1"
    connect_timeout = float(os.environ.get("MYSQL_CONNECT_TIMEOUT", "2.0"))
    return pymysql.connect(
        host=host,
        port=int(os.environ.get("MYSQL_PORT", "3306")),
        user=os.environ.get("MYSQL_READER_USER", "ric_query"),
        password=password,
        database=os.environ.get("MYSQL_DB", "ric"),
        charset="utf8mb4",
        connect_timeout=connect_timeout,
        autocommit=autocommit,
    )


_CACHED_REDIS_CLIENT = None
_REDIS_BACKOFF_UNTIL = 0.0


def redis_client():
    """Shared Redis handle, or None when it cannot be reached.

    Every upstream client must be given this. The rate limiter, the bounded
    semaphore and the credit counter are all Redis-backed SO THAT THEY ARE
    SHARED: the OpenAlex budget belongs to the API key, not to a Python
    process, and a counter that is private to each worker under-reports
    consumption by exactly the number of workers.

    Returns None rather than raising, because every consumer degrades open —
    a dead cache must not take the product down.
    """
    global _CACHED_REDIS_CLIENT, _REDIS_BACKOFF_UNTIL
    _ensure_env()
    url = os.environ.get("REDIS_URL", "")
    if not url:
        return None

    import time
    now = time.monotonic()
    if now < _REDIS_BACKOFF_UNTIL:
        return None

    if _CACHED_REDIS_CLIENT is not None:
        return _CACHED_REDIS_CLIENT

    try:
        import redis as redis_lib

        # Avoid IPv6 ::1 lookup delays on Windows for localhost
        normalized_url = url.replace("://localhost:", "://127.0.0.1:").replace("@localhost:", "@127.0.0.1:")
        client = redis_lib.from_url(
            normalized_url,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
        client.ping()
        _CACHED_REDIS_CLIENT = client
        return client
    except Exception:
        # Back off for 15s so failed Redis attempts do not hang subsequent requests
        _REDIS_BACKOFF_UNTIL = time.monotonic() + 15.0
        return None


def raw_store():
    """Return a safe raw_store callback for MongoDB payload archiving, or None.

    Degrades silently if MongoDB is unreachable or unconfigured.
    """
    try:
        from app.repositories import mongo
        return mongo.make_safe_raw_store()
    except Exception:
        return None


@contextmanager
def transaction() -> Iterator[pymysql.connections.Connection]:
    """Run a block in one transaction, committing on success and rolling back on error."""
    conn = connect(autocommit=False)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
