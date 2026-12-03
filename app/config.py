"""Typed configuration loaded from environment variables.

Refuses to start if any required variable is missing. A silent fallback to a
default secret key is how projects get compromised (see docs/04-ARCHITECTURE.md §7
and docs/12-SECURITY.md §5).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterable

from dotenv import load_dotenv


class MissingConfigError(RuntimeError):
    """Raised when a required environment variable is missing or empty."""


@dataclass(frozen=True)
class Config:
    # Flask
    secret_key: str
    flask_env: str

    # MySQL
    mysql_host: str
    mysql_port: int
    mysql_db: str
    mysql_user: str
    mysql_password: str

    # MongoDB
    mongo_uri: str
    mongo_db: str

    # Redis
    redis_url: str

    # Upstream APIs
    openalex_api_key: str
    crossref_mailto: str
    semantic_scholar_api_key: str

    # Budget guards
    openalex_daily_credit_cap: int
    openalex_credit_alert_pct: int
    max_nodes_per_job: int
    default_traversal_depth: int
    deep_scan_max_depth: int

    # Limits
    max_upload_bytes: int
    max_references_per_submission: int
    anon_submissions_per_day: int
    user_submissions_per_day: int
    user_deep_scans_per_day: int

    # Demo / offline operation
    demo_mode: bool

    # Security
    session_cookie_secure: bool
    bcrypt_rounds: int
    upload_quarantine_dir: str

    # Retention
    upload_retention_hours: int
    report_retention_days: int


REQUIRED_VARS: tuple[str, ...] = (
    "SECRET_KEY",
    "MYSQL_HOST",
    "MYSQL_DB",
    "MYSQL_USER",
    "MYSQL_PASSWORD",
    "MONGO_URI",
    "MONGO_DB",
    "REDIS_URL",
    "OPENALEX_API_KEY",
    "CROSSREF_MAILTO",
)


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise MissingConfigError(f"Required environment variable {name} is missing or empty")
    return value


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _assert_all_required_present(names: Iterable[str]) -> None:
    missing = [n for n in names if not os.environ.get(n, "").strip()]
    if missing:
        joined = ", ".join(missing)
        raise MissingConfigError(f"Missing required environment variables: {joined}")


def load_config(*, load_env_file: bool = True) -> Config:
    """Load and validate config from the process environment.

    :param load_env_file: read .env if present. Tests pass False for a clean environment.
    """
    if load_env_file:
        load_dotenv(override=False)
    _assert_all_required_present(REQUIRED_VARS)

    return Config(
        secret_key=_require("SECRET_KEY"),
        flask_env=os.environ.get("FLASK_ENV", "production"),
        mysql_host=_require("MYSQL_HOST"),
        mysql_port=_int("MYSQL_PORT", 3306),
        mysql_db=_require("MYSQL_DB"),
        mysql_user=_require("MYSQL_USER"),
        mysql_password=_require("MYSQL_PASSWORD"),
        mongo_uri=_require("MONGO_URI"),
        mongo_db=_require("MONGO_DB"),
        redis_url=_require("REDIS_URL"),
        openalex_api_key=_require("OPENALEX_API_KEY"),
        crossref_mailto=_require("CROSSREF_MAILTO"),
        semantic_scholar_api_key=os.environ.get("S2_API_KEY") or os.environ.get("SEMANTIC_SCHOLAR_API_KEY", ""),
        openalex_daily_credit_cap=_int("OPENALEX_DAILY_CREDIT_CAP", 100_000),
        openalex_credit_alert_pct=_int("OPENALEX_CREDIT_ALERT_PCT", 80),
        max_nodes_per_job=_int("MAX_NODES_PER_JOB", 5_000),
        default_traversal_depth=_int("DEFAULT_TRAVERSAL_DEPTH", 2),
        deep_scan_max_depth=_int("DEEP_SCAN_MAX_DEPTH", 3),
        max_upload_bytes=_int("MAX_UPLOAD_BYTES", 10 * 1024 * 1024),
        max_references_per_submission=_int("MAX_REFERENCES_PER_SUBMISSION", 300),
        anon_submissions_per_day=_int("ANON_SUBMISSIONS_PER_DAY", 3),
        user_submissions_per_day=_int("USER_SUBMISSIONS_PER_DAY", 25),
        user_deep_scans_per_day=_int("USER_DEEP_SCANS_PER_DAY", 2),
        # docs/16 Phase 7: with DEMO_MODE=true every upstream client is
        # withheld and every code path works with ZERO network calls. The
        # pipeline is built local-first precisely so this is a matter of not
        # constructing the clients rather than of stubbing them out — a
        # reference whose DOI is already in `paper` resolves exactly, offline,
        # for no credits.
        demo_mode=_bool("DEMO_MODE", False),
        session_cookie_secure=_bool("SESSION_COOKIE_SECURE", True),
        bcrypt_rounds=_int("BCRYPT_ROUNDS", 12),
        upload_quarantine_dir=os.environ.get("UPLOAD_QUARANTINE_DIR", "./var/quarantine"),
        upload_retention_hours=_int("UPLOAD_RETENTION_HOURS", 24),
        report_retention_days=_int("REPORT_RETENTION_DAYS", 365),
    )
