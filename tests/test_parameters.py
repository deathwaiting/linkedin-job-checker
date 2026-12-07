"""Tests for JobSpy search-parameter materialization."""

import pytest

from linkedin_job_checker.config import load_config
from linkedin_job_checker.models import TranslatedStructure
from linkedin_job_checker.parameters import MAX_SEARCHES, materialize


def test_materialize_fans_out_stacks(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin,indeed,bayt")
    cfg = load_config()
    s = TranslatedStructure(
        boards=["linkedin"],
        regions=["Egypt"],
        stacks=["java", "go"],
        remote_modes=["hybrid"],
        title_hint="senior backend engineer",
    )
    params = materialize(s, cfg)
    assert {p.search_term for p in params} == {
        "senior backend engineer java",
        "senior backend engineer go",
    }


def test_materialize_clips_boards_to_job_sites(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin,bayt")
    cfg = load_config()
    s = TranslatedStructure(
        boards=["bayt", "linkedin", "glassdoor"],
        regions=["Egypt"],
        stacks=["go"],
    )
    params = materialize(s, cfg)
    assert len(params) == 1
    assert params[0].site_name == ["bayt", "linkedin"]

    # No overlap between s.boards and config.job_sites -> use the configured sites.
    s = TranslatedStructure(boards=["google"], regions=["Egypt"], stacks=["go"])
    params = materialize(s, cfg)
    assert params[0].site_name == ["linkedin", "bayt"]


@pytest.mark.parametrize(
    ("remote_mode", "is_remote"),
    [("remote", True), ("Remote", True), ("hybrid", False), ("onsite", False)],
)
def test_materialize_maps_remote_mode_to_is_remote(monkeypatch, remote_mode, is_remote):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin")
    cfg = load_config()
    s = TranslatedStructure(
        boards=["linkedin"],
        regions=["Egypt"],
        stacks=["go"],
        remote_modes=[remote_mode],
    )
    params = materialize(s, cfg)
    assert len(params) == 1
    assert params[0].is_remote is is_remote
    assert params[0].location == "Egypt"


def test_materialize_dedupes_identical_parameter_sets(monkeypatch):
    # Regression (unbounded fan-out): "hybrid" and "onsite" both map to
    # is_remote=False, so the cartesian product used to create two
    # identical searches for one criteria. Identical parameter sets
    # collapse into one search.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin")
    cfg = load_config()
    s = TranslatedStructure(
        boards=["linkedin"],
        regions=["Egypt"],
        stacks=["go"],
        remote_modes=["hybrid", "onsite"],
    )
    params = materialize(s, cfg)
    assert len(params) == 1
    assert params[0].is_remote is False


def test_materialize_dedupes_repeated_values(monkeypatch):
    # A chatty LLM repeating the same regions/stacks also collapses:
    # the dedup key is the whole parameter set, whatever repeated it.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin")
    cfg = load_config()
    s = TranslatedStructure(
        boards=["linkedin"],
        regions=["Egypt", "Egypt"],
        stacks=["go", "go"],
    )
    params = materialize(s, cfg)
    assert len(params) == 1
    assert params[0].location == "Egypt"


def test_materialize_caps_total_searches(monkeypatch):
    # Regression (unbounded fan-out): a wild criteria must not fan out
    # into hundreds of searches — the total is capped at MAX_SEARCHES,
    # keeping the first combinations in cartesian order.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin")
    cfg = load_config()
    s = TranslatedStructure(
        regions=[f"region-{i}" for i in range(15)],
        stacks=["go"],
    )
    params = materialize(s, cfg)
    assert len(params) == MAX_SEARCHES
    assert [p.location for p in params] == [f"region-{i}" for i in range(MAX_SEARCHES)]


def test_materialize_prefixes_seniority_and_passes_empty_lists(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin")
    cfg = load_config()
    s = TranslatedStructure(
        boards=[],
        regions=[],
        stacks=["python"],
        remote_modes=[],
        seniority="senior",
    )
    params = materialize(s, cfg)
    assert len(params) == 1
    assert params[0].search_term == "senior engineer python"
    assert params[0].site_name == ["linkedin"]
    assert params[0].location == ""
    assert params[0].is_remote is False
    assert params[0].job_type is None
    assert params[0].results_wanted == 15
    # The committed default pins the scrape window to recent postings.
    assert params[0].hours_old == 72
