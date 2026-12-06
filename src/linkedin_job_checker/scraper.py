"""JobSpy scraper adapter.

`python-jobspy` is a synchronous, blocking scraping library, so this module
is its single integration point: :func:`scrape` runs it through
:func:`~linkedin_job_checker.async_boundary.run_blocking` (never on the
event loop) and folds the pandas ``DataFrame`` it returns into plain
:class:`JobPosting` records, so nothing else in the bot touches pandas.
"""

from __future__ import annotations

import datetime
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jobspy import scrape_jobs as jobspy_scrape

from linkedin_job_checker.async_boundary import run_blocking
from linkedin_job_checker.parameters import SearchParameters

logger = logging.getLogger(__name__)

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

#: JobSpy's Indeed scraper selects a *country* domain, not a free-form
#: location — ``country_indeed`` defaults to ``"usa"``, so a search scoped
#: to Egypt would scrape US listings unless the country is passed too.
#: This maps the regions this bot is used with onto JobSpy's country
#: slugs (case-insensitively); an unmapped region is left to JobSpy's own
#: default rather than guessed at.
_INDEED_COUNTRIES: dict[str, str] = {
    "egypt": "egypt",
    "saudi arabia": "saudi arabia",
    "uae": "united arab emirates",
    "united arab emirates": "united arab emirates",
    "kuwait": "kuwait",
    "qatar": "qatar",
}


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
    location: str = ""
    date_posted: str = ""
    is_remote: bool | None = None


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


def _date_text(value: object) -> str:
    """ISO ``YYYY-MM-DD`` for a date-like cell, else ``""``.

    JobSpy returns a ``datetime.date``, but a pandas ``Timestamp`` (a
    ``datetime`` subclass) or ``NaT`` can leak through a DataFrame. A
    ``datetime`` is collapsed to its date part; ``NaT`` (which is not a
    ``date`` and stringifies to ``"NaT"``) and any other non-date value
    map to ``""``.
    """
    if value != value:  # NaN / pandas NaT: a missing datetime
        return ""
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    return ""


def _bool_or_none(value: object) -> bool | None:
    """The cell as a ``bool`` when it is one, else ``None`` (NaN/None)."""
    return value if isinstance(value, bool) else None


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
        location=_text(row.get("location")),
        date_posted=_date_text(row.get("date_posted")),
        is_remote=_bool_or_none(row.get("is_remote")),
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


def _country_indeed(location: str) -> str | None:
    """The JobSpy Indeed-country slug for ``location``, when it is known.

    Matching is case-insensitive on the trimmed location; ``None`` means
    the region has no known mapping and JobSpy's own default applies.
    """
    return _INDEED_COUNTRIES.get(location.strip().lower())


async def scrape(params: SearchParameters) -> list[JobPosting]:
    """Run one JobSpy search off the event loop; map rows to ``JobPosting``s.

    Descriptions are not fetched at search time
    (``linkedin_fetch_description=False``); they are fetched separately,
    for new results only. For Indeed, the search's location is translated
    into a ``country_indeed`` slug where one is known, so the region
    actually scopes the scrape.

    Raises:
        ScrapeRateLimited: JobSpy hit a 429 / rate limit — raised, never
            swallowed, so the scheduler can back off.
        Exception: anything else JobSpy raises propagates unchanged.
    """
    scrape_kwargs: dict[str, Any] = {
        "site_name": params.site_name,
        "search_term": params.search_term,
        "location": params.location,
        "job_type": params.job_type,
        "is_remote": params.is_remote,
        "results_wanted": params.results_wanted,
        "hours_old": params.hours_old,
        "linkedin_fetch_description": False,
    }
    country_indeed = _country_indeed(params.location)
    if country_indeed is not None:
        scrape_kwargs["country_indeed"] = country_indeed
    try:
        df = await run_blocking(jobspy_scrape, **scrape_kwargs)
    except Exception as exc:
        if _is_rate_limited(str(exc)):
            raise ScrapeRateLimited(str(exc)) from exc
        raise

    for message in _recorded_errors(df):
        if _is_rate_limited(message):
            raise ScrapeRateLimited(message)
        # Non-fatal board errors (JobSpy records them and still returns
        # rows) must not raise — but never pass silently either.
        logger.warning("jobspy recorded a non-fatal scrape error: %s", message)

    records = df.to_dict("records")
    return [_to_posting(row) for row in records]
