"""Tests for the environment-backed application configuration."""

import pytest

from linkedin_job_checker.config import load_config


def test_load_config_defaults(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    cfg = load_config()
    assert cfg.job_sites == ["linkedin", "indeed", "bayt"]
    assert cfg.openrouter_model == "deepseek/deepseek-v4-pro-0813"
    assert (cfg.poll_min_minutes, cfg.poll_max_minutes) == (20, 45)
    assert cfg.telegram_bot_token == "t"
    assert cfg.openrouter_api_key == "k"
    assert cfg.db_path == "data/jobs.db"


def test_load_config_reads_env_overrides(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("OPENROUTER_API_KEY", "key")
    monkeypatch.setenv("OPENROUTER_MODEL", "claude-x")
    monkeypatch.setenv("DB_PATH", "other/jobs.db")
    cfg = load_config()
    assert cfg.telegram_bot_token == "tok"
    assert cfg.openrouter_api_key == "key"
    assert cfg.openrouter_model == "claude-x"
    assert cfg.db_path == "other/jobs.db"


def test_job_sites_env_is_parsed_as_csv(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "  linkedin , glassdoor ,, indeed ")
    cfg = load_config()
    assert cfg.job_sites == ["linkedin", "glassdoor", "indeed"]


@pytest.mark.parametrize("missing", ["TELEGRAM_BOT_TOKEN", "OPENROUTER_API_KEY"])
def test_empty_secret_raises_value_error(monkeypatch, missing):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv(missing, "  ")
    with pytest.raises(ValueError, match=missing):
        load_config()


def test_invalid_poll_range_raises_value_error(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("POLL_MIN_MINUTES", "60")
    monkeypatch.setenv("POLL_MAX_MINUTES", "30")
    with pytest.raises(ValueError, match="POLL_MIN_MINUTES"):
        load_config()
