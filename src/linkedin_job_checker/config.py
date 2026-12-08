"""Environment-backed application configuration.

Secrets and tuning knobs are read from the process environment (``os.environ``)
at load time; nothing is read from source or written to disk here.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

#: Default site allowlist (comma-separated ``JOB_SITES`` in env).
DEFAULT_JOB_SITES: list[str] = ["linkedin", "indeed", "bayt"]
#: Default OpenRouter model (``OPENROUTER_MODEL`` in env).
DEFAULT_OPENROUTER_MODEL = "deepseek/deepseek-v4-pro-0813"
#: Default OpenRouter API base URL (``OPENROUTER_API_BASE`` in env).
DEFAULT_OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"
#: Default lower/upper poll cadence bounds, in minutes.
DEFAULT_POLL_MIN_MINUTES = 20
DEFAULT_POLL_MAX_MINUTES = 45
#: Default SQLite database path (``DB_PATH`` in env).
DEFAULT_DB_PATH = "data/jobs.db"
#: Default HTTP port for the optional jobs API (``API_PORT`` in env).
DEFAULT_API_USERNAME = "admin"
DEFAULT_API_PORT = 8080
#: Default first-poll stagger window, in seconds (``STAGGER_SECONDS`` in env).
DEFAULT_STAGGER_SECONDS = 600
#: Default posting-age window, in days (``POSTING_MAX_AGE_DAYS`` in env):
#: postings older than this are filtered out at scrape time.
DEFAULT_MAX_POSTING_AGE_DAYS = 3
#: Default judge/notify poll interval, in seconds (``STAGE_POLL_SECONDS``
#: in env): how often each polling loop sweeps the store.
DEFAULT_STAGE_POLL_SECONDS = 30


@dataclass(frozen=True)
class Config:
    """Runtime configuration for the job checker."""

    telegram_bot_token: str
    openrouter_api_key: str
    openrouter_model: str = DEFAULT_OPENROUTER_MODEL
    openrouter_api_base: str = DEFAULT_OPENROUTER_API_BASE
    job_sites: list[str] = field(default_factory=lambda: list(DEFAULT_JOB_SITES))
    poll_min_minutes: int = DEFAULT_POLL_MIN_MINUTES
    poll_max_minutes: int = DEFAULT_POLL_MAX_MINUTES
    db_path: str = DEFAULT_DB_PATH
    api_password: str = ""
    api_username: str = DEFAULT_API_USERNAME
    api_port: int = DEFAULT_API_PORT
    stagger_seconds: int = DEFAULT_STAGGER_SECONDS
    max_posting_age_days: int = DEFAULT_MAX_POSTING_AGE_DAYS
    stage_poll_seconds: int = DEFAULT_STAGE_POLL_SECONDS


def _read_str(name: str, default: str = "") -> str:
    """Read a trimmed string from the environment, falling back to ``default``."""
    value = os.environ.get(name, "").strip()
    return value if value else default


def _read_int(name: str, default: int) -> int:
    """Read an int from the environment, falling back to ``default`` when unset."""
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


def _parse_job_sites(raw: str | None) -> list[str]:
    """Parse ``JOB_SITES``: split on commas, trim whitespace, drop empties."""
    if raw is None:
        return list(DEFAULT_JOB_SITES)
    return [site.strip() for site in raw.split(",") if site.strip()]


def load_config() -> Config:
    """Load configuration from environment variables.

    Raises:
        ValueError: If a required secret is missing or empty, or if
            ``POLL_MIN_MINUTES`` exceeds ``POLL_MAX_MINUTES``.
    """
    telegram_bot_token = _read_str("TELEGRAM_BOT_TOKEN")
    if not telegram_bot_token:
        raise ValueError("TELEGRAM_BOT_TOKEN must be set and non-empty")

    openrouter_api_key = _read_str("OPENROUTER_API_KEY")
    if not openrouter_api_key:
        raise ValueError("OPENROUTER_API_KEY must be set and non-empty")

    poll_min_minutes = _read_int("POLL_MIN_MINUTES", DEFAULT_POLL_MIN_MINUTES)
    poll_max_minutes = _read_int("POLL_MAX_MINUTES", DEFAULT_POLL_MAX_MINUTES)
    if poll_min_minutes > poll_max_minutes:
        raise ValueError(
            f"POLL_MIN_MINUTES ({poll_min_minutes}) must not exceed "
            f"POLL_MAX_MINUTES ({poll_max_minutes})"
        )

    stage_poll_seconds = _read_int("STAGE_POLL_SECONDS", DEFAULT_STAGE_POLL_SECONDS)
    if stage_poll_seconds < 1:
        raise ValueError(
            f"STAGE_POLL_SECONDS ({stage_poll_seconds}) must be a positive "
            "number of seconds"
        )

    return Config(
        telegram_bot_token=telegram_bot_token,
        openrouter_api_key=openrouter_api_key,
        openrouter_model=_read_str("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL),
        openrouter_api_base=_read_str(
            "OPENROUTER_API_BASE", DEFAULT_OPENROUTER_API_BASE
        ),
        job_sites=_parse_job_sites(os.environ.get("JOB_SITES")),
        poll_min_minutes=poll_min_minutes,
        poll_max_minutes=poll_max_minutes,
        db_path=_read_str("DB_PATH", DEFAULT_DB_PATH),
        api_password=_read_str("API_PASSWORD"),
        api_username=_read_str("API_USERNAME", DEFAULT_API_USERNAME),
        api_port=_read_int("API_PORT", DEFAULT_API_PORT),
        stagger_seconds=_read_int("STAGGER_SECONDS", DEFAULT_STAGGER_SECONDS),
        max_posting_age_days=_read_int(
            "POSTING_MAX_AGE_DAYS", DEFAULT_MAX_POSTING_AGE_DAYS
        ),
        stage_poll_seconds=stage_poll_seconds,
    )
