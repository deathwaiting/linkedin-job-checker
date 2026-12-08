# linkedin-job-checker — a single async process runs the Telegram bot
# and the poll scheduler (scrape -> dedup -> LLM judge -> notify).
#
# Configuration is env-only (see README.md). The two secrets must be
# supplied at runtime; every other variable falls back to a default.
# SQLite state lives under /data, mounted as a volume.

FROM python:3.12-slim

# uv, pinned to the version that generated uv.lock so dependency
# resolution is reproducible.
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /usr/local/bin/

# Hardlinks between the uv cache and the venv do not survive every
# Docker storage setup; plain copies are always correct.
ENV UV_LINK_MODE=copy

WORKDIR /app

# Runtime dependencies first, straight from the lockfile. This layer
# is only invalidated when pyproject.toml or uv.lock changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# The application itself. README.md and LICENSE are read by the build
# backend when it packages the project, so they travel with src/.
COPY README.md LICENSE ./
COPY src/ ./src/
RUN uv sync --frozen --no-dev

# The venv uv created above is the runtime environment.
ENV PATH="/app/.venv/bin:$PATH"

# Supported configuration; defaults mirror linkedin_job_checker.config.
# TELEGRAM_BOT_TOKEN and OPENROUTER_API_KEY must be overridden at
# runtime, or startup exits with a clear error.
ENV TELEGRAM_BOT_TOKEN="" \
    OPENROUTER_API_KEY="" \
    OPENROUTER_MODEL="deepseek/deepseek-v4-pro-0813" \
    OPENROUTER_API_BASE="https://openrouter.ai/api/v1" \
    JOB_SITES="linkedin,indeed,bayt" \
    POLL_MIN_MINUTES="20" \
    POLL_MAX_MINUTES="45" \
    DB_PATH="/data/jobs.db" \
    API_USERNAME="admin" \
    API_PASSWORD="" \
    API_PORT="8080" \
    STAGGER_SECONDS="600" \
    STAGE_POLL_SECONDS="30"

VOLUME /data

CMD ["python", "-m", "linkedin_job_checker.main"]