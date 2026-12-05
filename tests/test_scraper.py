"""Tests for the JobSpy scraper adapter."""

import asyncio

import pandas as pd
import pytest

from linkedin_job_checker import scraper
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.scraper import JobPosting, ScrapeRateLimited, scrape

PARAMS = SearchParameters(
    site_name=["linkedin"],
    search_term="senior backend engineer go",
    location="Egypt",
    job_type=None,
    is_remote=True,
    results_wanted=25,
    hours_old=72,
)

EXPECTED_KWARGS = {
    "site_name": ["linkedin"],
    "search_term": "senior backend engineer go",
    "location": "Egypt",
    "job_type": None,
    "is_remote": True,
    "results_wanted": 25,
    "hours_old": 72,
    "linkedin_fetch_description": False,
}


def _fake_df() -> pd.DataFrame:
    """A DataFrame shaped like ``jobspy.scrape_jobs`` output.

    Row 0 is a typical LinkedIn hit (company link present, no direct
    posting URL); row 1 exercises the fallbacks: a present
    ``job_url_direct`` wins ``job_url``, and a missing company link maps
    to ``""``. JobSpy leaves unfetched descriptions as NaN/None.
    """
    return pd.DataFrame(
        [
            {
                "site": "linkedin",
                "id": "li-3912",
                "title": "Senior Go Engineer",
                "company": "Acme",
                "company_url": "https://www.linkedin.com/company/acme",
                "job_url": "https://www.linkedin.com/jobs/view/3912",
                "job_url_direct": None,
                "description": None,
            },
            {
                "site": "linkedin",
                "id": "li-3913",
                "title": "Backend Engineer",
                "company": "Beta",
                "job_url": "https://www.linkedin.com/jobs/view/3913",
                "job_url_direct": "https://jobs.beta.example/3913",
                "description": None,
            },
        ]
    )


def test_scrape_calls_jobspy(monkeypatch):
    captured = {}

    def fake_scrape(**kwargs):
        captured.update(kwargs)
        return _fake_df()

    monkeypatch.setattr(scraper, "jobspy_scrape", fake_scrape)

    postings = asyncio.run(scrape(PARAMS))

    # Every SearchParameters field is forwarded, and descriptions are
    # never fetched at search time.
    assert captured == EXPECTED_KWARGS
    assert postings == [
        JobPosting(
            board="linkedin",
            board_job_id="li-3912",
            title="Senior Go Engineer",
            company="Acme",
            job_url="https://www.linkedin.com/jobs/view/3912",
            company_url="https://www.linkedin.com/company/acme",
            description="",
        ),
        JobPosting(
            board="linkedin",
            board_job_id="li-3913",
            title="Backend Engineer",
            company="Beta",
            job_url="https://jobs.beta.example/3913",
            company_url="",
            description="",
        ),
    ]


def test_scrape_maps_empty_dataframe_to_no_postings(monkeypatch):
    monkeypatch.setattr(scraper, "jobspy_scrape", lambda **kwargs: pd.DataFrame())
    assert asyncio.run(scrape(PARAMS)) == []


def test_scrape_propagates_unrelated_jobspy_errors(monkeypatch):
    def boom(**kwargs):
        raise ValueError("Invalid search_term: 'x'. Unexpected error")

    monkeypatch.setattr(scraper, "jobspy_scrape", boom)

    with pytest.raises(ValueError, match="Invalid search_term"):
        asyncio.run(scrape(PARAMS))


def test_scrape_translates_429_raise_to_scrape_rate_limited(monkeypatch):
    # The exact message JobSpy's check_status raises on 429.
    def blocked(**kwargs):
        raise ValueError("response status code 429 (blocked: use a proxy)")

    monkeypatch.setattr(scraper, "jobspy_scrape", blocked)

    with pytest.raises(ScrapeRateLimited, match="429"):
        asyncio.run(scrape(PARAMS))


def test_recorded_429_rate_limit_raises(monkeypatch):
    # JobSpy 1.5 does not always raise on a 429: the LinkedIn scraper
    # records the error in DataFrame.attrs["errors"] and returns partial
    # results. A recorded rate-limit signal must still surface as
    # ScrapeRateLimited.
    df = _fake_df()
    df.attrs = {
        "errors": {"linkedin": "response status code 429: rate limit exceeded"},
        "warnings": {},
    }
    monkeypatch.setattr(scraper, "jobspy_scrape", lambda **kwargs: df)

    with pytest.raises(ScrapeRateLimited, match="429"):
        asyncio.run(scrape(PARAMS))


def test_scrape_ignores_unrelated_recorded_errors(monkeypatch):
    # Non-block attrs errors (JobSpy records them and still returns rows)
    # must not raise; the mapped postings come back untouched.
    df = _fake_df()
    df.attrs = {"errors": {"linkedin": "failed to parse salary"}, "warnings": {}}
    monkeypatch.setattr(scraper, "jobspy_scrape", lambda **kwargs: df)

    postings = asyncio.run(scrape(PARAMS))

    assert [p.title for p in postings] == ["Senior Go Engineer", "Backend Engineer"]


@pytest.mark.parametrize("message", ["geographic location blocked", "content blocked"])
def test_recorded_blocked_without_rate_limit_does_not_raise(monkeypatch, message):
    # Regression: a recorded error merely containing "blocked" is NOT a
    # rate limit. Only genuine rate-limit signals (429 / rate limit /
    # too many requests) may raise ScrapeRateLimited; other recorded
    # errors are ignored like any non-fatal scrape error.
    df = _fake_df()
    df.attrs = {"errors": {"linkedin": message}, "warnings": {}}
    monkeypatch.setattr(scraper, "jobspy_scrape", lambda **kwargs: df)

    postings = asyncio.run(scrape(PARAMS))

    assert [p.title for p in postings] == ["Senior Go Engineer", "Backend Engineer"]


def test_raised_blocked_without_rate_limit_propagates_unwrapped(monkeypatch):
    # Same rule on the raise path: a block carrying no rate-limit signal
    # propagates unchanged instead of being wrapped into ScrapeRateLimited
    # (which would trigger scheduler backoff for a non-rate-limit block).
    def blocked(**kwargs):
        raise ValueError("geographic location blocked")

    monkeypatch.setattr(scraper, "jobspy_scrape", blocked)

    with pytest.raises(ValueError, match="geographic location blocked") as excinfo:
        asyncio.run(scrape(PARAMS))
    assert not isinstance(excinfo.value, ScrapeRateLimited)
