"""JobSpy scraper adapter.

`python-jobspy` is a synchronous, blocking scraping library, so this module
is its single integration point: :func:`scrape` runs it through
:func:`~linkedin_job_checker.async_boundary.run_blocking` (never on the
event loop) and folds the pandas ``DataFrame`` it returns into plain
:class:`JobPosting` records, so nothing else in the bot touches pandas.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from jobspy import scrape_jobs as jobspy_scrape

from linkedin_job_checker.async_boundary import run_blocking
from linkedin_job_checker.parameters import SearchParameters

#: Message fragments that signal a genuine rate limit from JobSpy.
#: Deliberately excludes a bare ``"blocked"``: a block can be geographic
#: or content-related, and only a rate limit justifies scheduler backoff.
#: (``"rate limit"`` also matches ``"rate limited"`` as a substring.)
_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "429",
    "rate limit",
    "rate limited",
    "too many requests",
)


class ScrapeRateLimited(Exception):
    """A job board answered with a 429 / rate limit.

    Raised — never swallowed — so the scheduler can back off before the
    next poll. Blocks without a rate-limit signal (geographic, content,
    ...) deliberately do *not* map here.
    """


@dataclass(frozen=True)
class JobPosting:
    """One scraped job, normalized across boards."""

    board: str
    board_job_id: str
    title: str
    company: str
    job_url: str
    company_url: str
    description: str


def _is_rate_limited(message: str) -> bool:
    """Whether ``message`` carries a genuine rate-limit signal.

    A rate limit is a 429 / "rate limit(ed)" / "too many requests" — not
    a bare ``"blocked"``, which may be a geographic or content block.
    """
    lowered = message.lower()
    return any(marker in lowered for marker in _RATE_LIMIT_MARKERS)


def _text(value: object) -> str:
    """Stringify a DataFrame cell, mapping missing values (``None``/NaN) to ``""``."""
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    return str(value)


def _first_text(row: Mapping[str, object], columns: tuple[str, ...]) -> str:
    """First non-empty cell among ``columns``; ``""`` when none is present."""
    for column in columns:
        value = _text(row.get(column))
        if value:
            return value
    return ""


def _to_posting(row: Mapping[str, object]) -> JobPosting:
    """Map one JobSpy row onto a :class:`JobPosting`.

    Column names vary slightly by board and JobSpy version, so every
    lookup is defensive: ``job_url`` prefers a direct posting link and
    falls back to the board link, ``company_url`` prefers the board's
    company page and falls back to the company's own site.
    """
    return JobPosting(
        board=_text(row.get("site")),
        board_job_id=_text(row.get("id")),
        title=_text(row.get("title")),
        company=_text(row.get("company")),
        job_url=_first_text(row, ("job_url_direct", "job_url")),
        company_url=_first_text(row, ("company_url", "company_url_direct")),
        description=_text(row.get("description")),
    )


def _recorded_errors(df: object) -> list[str]:
    """Per-board error strings JobSpy records in ``DataFrame.attrs``.

    JobSpy does not always *raise* on a 429 — the LinkedIn scraper
    records the failure in ``attrs["errors"]`` and returns partial
    results — so a recorded rate-limit signal is surfaced here too.
    """
    attrs = getattr(df, "attrs", None)
    errors = attrs.get("errors") if isinstance(attrs, dict) else None
    if not isinstance(errors, dict):
        return []
    return [str(message) for message in errors.values()]


async def scrape(params: SearchParameters) -> list[JobPosting]:
    """Run one JobSpy search off the event loop; map rows to ``JobPosting``s.

    Descriptions are not fetched at search time
    (``linkedin_fetch_description=False``); they are fetched separately,
    for new results only.

    Raises:
        ScrapeRateLimited: JobSpy hit a 429 / rate limit — raised, never
            swallowed, so the scheduler can back off.
        Exception: anything else JobSpy raises propagates unchanged.
    """
    try:
        df = await run_blocking(
            jobspy_scrape,
            site_name=params.site_name,
            search_term=params.search_term,
            location=params.location,
            job_type=params.job_type,
            is_remote=params.is_remote,
            results_wanted=params.results_wanted,
            hours_old=params.hours_old,
            linkedin_fetch_description=False,
        )
    except Exception as exc:
        if _is_rate_limited(str(exc)):
            raise ScrapeRateLimited(str(exc)) from exc
        raise

    for message in _recorded_errors(df):
        if _is_rate_limited(message):
            raise ScrapeRateLimited(message)

    records = df.to_dict("records")
    return [_to_posting(row) for row in records]
