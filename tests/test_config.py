"""Tests for app/config.py.

The app must refuse to start when a required environment variable is missing
or empty. Silent fallback to a default is a security bug (docs/04 §7).
"""

from __future__ import annotations

import pytest

from app.config import MissingConfigError, load_config


REQUIRED_FOR_STARTUP: list[str] = [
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
]


def test_load_config_succeeds_with_full_env(env: pytest.MonkeyPatch) -> None:
    cfg = load_config(load_env_file=False)
    assert cfg.secret_key == "test-secret-key-not-for-prod"
    assert cfg.mysql_port == 3306
    assert cfg.default_traversal_depth == 2
    assert cfg.deep_scan_max_depth == 3
    assert cfg.openalex_daily_credit_cap == 100_000
    assert cfg.max_upload_bytes == 10 * 1024 * 1024


@pytest.mark.parametrize("var", REQUIRED_FOR_STARTUP)
def test_load_config_refuses_when_required_var_missing(
    env: pytest.MonkeyPatch, var: str
) -> None:
    env.delenv(var)
    with pytest.raises(MissingConfigError, match=var):
        load_config(load_env_file=False)


def test_load_config_refuses_when_required_var_is_empty_string(
    env: pytest.MonkeyPatch,
) -> None:
    env.setenv("MYSQL_PASSWORD", "")
    with pytest.raises(MissingConfigError, match="MYSQL_PASSWORD"):
        load_config(load_env_file=False)


def test_load_config_refuses_when_required_var_is_whitespace_only(
    env: pytest.MonkeyPatch,
) -> None:
    env.setenv("SECRET_KEY", "   ")
    with pytest.raises(MissingConfigError, match="SECRET_KEY"):
        load_config(load_env_file=False)
