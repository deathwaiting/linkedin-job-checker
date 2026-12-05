"""Tests for Telegram notification formatting."""

from linkedin_job_checker.notify import format_notification
from linkedin_job_checker.scraper import JobPosting

JOB_URL = "https://www.linkedin.com/jobs/view/3912"
COMPANY_URL = "https://www.linkedin.com/company/acme"


def _posting(description: str) -> JobPosting:
    """A realistic posting with only ``description`` varying."""
    return JobPosting(
        board="linkedin",
        board_job_id="3912",
        title="Senior Go Engineer",
        company="Acme",
        job_url=JOB_URL,
        company_url=COMPANY_URL,
        description=description,
    )


def test_long_description_truncated():
    p = JobPosting("linkedin", "1", "t", "c", "http://j", "http://c", "x" * 5000)
    out = format_notification(p)
    assert len(out) <= 4096


def test_short_posting_untruncated():
    p = _posting("We are hiring.")
    out = format_notification(p)
    assert "We are hiring." in out
    assert JOB_URL in out
    assert "Acme" in out
    assert COMPANY_URL in out
    assert not out.endswith("…")
    assert len(out) <= 4096


def test_truncation_preserves_links():
    p = _posting("y" * 5000)
    out = format_notification(p)
    assert JOB_URL in out
    assert COMPANY_URL in out
    assert out.endswith("…")
    assert len(out) <= 4096


def test_oversized_header_hard_truncated():
    p = JobPosting(
        board="linkedin",
        board_job_id="1",
        title="t" * 2000,
        company="c" * 2000,
        job_url="http://j",
        company_url="http://c" + "y" * 2000,
        description="body",
    )
    out = format_notification(p)
    assert len(out) <= 4096
    assert out.startswith("http://j")
