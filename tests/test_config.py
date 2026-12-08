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


def test_load_config_new_defaults(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    cfg = load_config()
    assert cfg.api_password == ""
    assert cfg.api_port == 8080
    assert cfg.stagger_seconds == 600


def test_load_config_reads_api_and_stagger(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("API_PASSWORD", "s3cret")
    monkeypatch.setenv("API_PORT", "9000")
    monkeypatch.setenv("STAGGER_SECONDS", "120")
    cfg = load_config()
    assert cfg.api_password == "s3cret"
    assert cfg.api_port == 9000
    assert cfg.stagger_seconds == 120


def test_max_posting_age_days_defaults_to_three(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert load_config().max_posting_age_days == 3


def test_max_posting_age_days_env_override(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("POSTING_MAX_AGE_DAYS", "7")
    assert load_config().max_posting_age_days == 7


def test_api_password_is_trimmed(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("API_PASSWORD", "  s3cret  ")
    cfg = load_config()
    assert cfg.api_password == "s3cret"


def test_api_username_defaults_to_admin(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert load_config().api_username == "admin"


def test_api_username_env_override(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("API_USERNAME", "boss")
    assert load_config().api_username == "boss"


def test_api_username_blank_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("API_USERNAME", "   ")
    assert load_config().api_username == "admin"


def test_stage_poll_seconds_defaults_to_thirty(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert load_config().stage_poll_seconds == 30


def test_stage_poll_seconds_env_override(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("STAGE_POLL_SECONDS", "15")
    assert load_config().stage_poll_seconds == 15


@pytest.mark.parametrize("bad", ["0", "-5"])
def test_non_positive_stage_poll_seconds_raises(monkeypatch, bad):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("STAGE_POLL_SECONDS", bad)
    with pytest.raises(ValueError, match="STAGE_POLL_SECONDS"):
        load_config()
