"""Tests for JobSpy search-parameter materialization."""

import pytest

from linkedin_job_checker.config import load_config
from linkedin_job_checker.models import TranslatedStructure
from linkedin_job_checker.parameters import materialize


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
    assert params[0].hours_old is None
