"""Tests for the JobSpy scraper adapter."""

import asyncio
import dataclasses
import datetime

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
    # Indeed filters by country, not free-form location: derived from the
    # region so an Egypt-scoped search does not scrape US listings.
    "country_indeed": "egypt",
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


def test_scrape_maps_location_date_and_remote(monkeypatch):
    df = pd.DataFrame([
        {
            "site": "linkedin",
            "id": "li-1",
            "title": "Go Engineer",
            "company": "Acme",
            "job_url": "https://ex/1",
            "description": None,
            "location": "Cairo, Egypt",
            "date_posted": datetime.date(2026, 12, 1),
            "is_remote": True,
        },
        {
            "site": "linkedin",
            "id": "li-2",
            "title": "Backend",
            "company": "Beta",
            "job_url": "https://ex/2",
            "description": None,
            "location": None,
            "date_posted": None,
            "is_remote": None,
        },
    ])
    monkeypatch.setattr(scraper, "jobspy_scrape", lambda **kwargs: df)
    postings = asyncio.run(scrape(PARAMS))
    assert postings[0].location == "Cairo, Egypt"
    assert postings[0].date_posted == "2026-12-01"
    assert postings[0].is_remote is True
    assert postings[1].location == ""
    assert postings[1].date_posted == ""
    assert postings[1].is_remote is None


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


@pytest.mark.parametrize(
    ("location", "country"),
    [
        ("Egypt", "egypt"),
        ("EGYPT", "egypt"),
        ("  Egypt ", "egypt"),
        ("Saudi Arabia", "saudi arabia"),
        ("UAE", "united arab emirates"),
        ("United Arab Emirates", "united arab emirates"),
        ("Kuwait", "kuwait"),
        ("Qatar", "qatar"),
    ],
)
def test_scrape_passes_indeed_country_derived_from_location(
    monkeypatch, location, country
):
    # Regression (Indeed searches ignored the region): JobSpy's Indeed
    # scraper picks a country domain and defaults to "usa", so the
    # search's region is translated into a JobSpy country slug.
    captured = {}

    def fake_scrape(**kwargs):
        captured.update(kwargs)
        return _fake_df()

    monkeypatch.setattr(scraper, "jobspy_scrape", fake_scrape)
    params = dataclasses.replace(PARAMS, location=location)
    asyncio.run(scrape(params))
    assert captured["country_indeed"] == country


def test_scrape_unmapped_location_leaves_country_to_jobspy_default(monkeypatch):
    # A region with no known Indeed country mapping is passed through
    # untouched: JobSpy's own "usa" default applies.
    captured = {}

    def fake_scrape(**kwargs):
        captured.update(kwargs)
        return _fake_df()

    monkeypatch.setattr(scraper, "jobspy_scrape", fake_scrape)
    params = dataclasses.replace(PARAMS, location="Japan")
    asyncio.run(scrape(params))
    assert "country_indeed" not in captured


def test_scrape_logs_recorded_non_rate_limit_errors(monkeypatch, caplog):
    # Regression (silent per-board failures): JobSpy records non-fatal
    # board errors in attrs["errors"] and still returns rows. They must
    # not raise, but they must be logged so the failure is visible.
    df = _fake_df()
    df.attrs = {"errors": {"indeed": "failed to parse salary"}, "warnings": {}}
    monkeypatch.setattr(scraper, "jobspy_scrape", lambda **kwargs: df)

    with caplog.at_level("WARNING"):
        postings = asyncio.run(scrape(PARAMS))

    assert "failed to parse salary" in caplog.text
    assert [p.title for p in postings] == ["Senior Go Engineer", "Backend Engineer"]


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


def test_scrape_normalizes_datetime_and_nat_date_posted(monkeypatch):
    # A pandas Timestamp (datetime subclass) must collapse to a date-only
    # string, and pandas NaT (missing datetime) must become "" not "NaT".
    df = pd.DataFrame([
        {
            "site": "linkedin",
            "id": "li-1",
            "title": "Go Engineer",
            "company": "Acme",
            "job_url": "https://ex/1",
            "description": None,
            "location": "Cairo",
            "date_posted": pd.Timestamp("2026-12-01 14:30:00"),
            "is_remote": False,
        },
        {
            "site": "linkedin",
            "id": "li-2",
            "title": "Backend",
            "company": "Beta",
            "job_url": "https://ex/2",
            "description": None,
            "location": "Cairo",
            "date_posted": pd.NaT,
            "is_remote": None,
        },
    ])
    monkeypatch.setattr(scraper, "jobspy_scrape", lambda **kwargs: df)
    postings = asyncio.run(scrape(PARAMS))
    assert postings[0].date_posted == "2026-12-01"
    assert postings[1].date_posted == ""
