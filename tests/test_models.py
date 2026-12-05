"""Tests for the pydantic domain models (the translation contract)."""

import pytest
from pydantic import ValidationError

from linkedin_job_checker.models import CriteriaInput, TranslatedStructure


def test_translated_structure_parse():
    data = {
        "boards": ["linkedin", "indeed"],
        "regions": ["Egypt"],
        "stacks": ["java", "go"],
        "remote_modes": ["hybrid"],
    }
    s = TranslatedStructure.model_validate(data)
    assert s.stacks == ["java", "go"]


@pytest.mark.parametrize(
    "board",
    [
        "linkedin",
        "indeed",
        "bayt",
        "zip_recruiter",
        "glassdoor",
        "google",
        "seek",
        "naukri",
        "hellowork",
        "bdjobs",
    ],
)
def test_translated_structure_accepts_known_board(board):
    s = TranslatedStructure.model_validate(
        {"boards": [board], "regions": [], "stacks": [], "remote_modes": []}
    )
    assert s.boards == [board]


def test_translated_structure_rejects_unknown_board():
    data = {
        "boards": ["linkedin", "monstersoup"],
        "regions": ["Egypt"],
        "stacks": [],
        "remote_modes": [],
    }
    with pytest.raises(ValidationError, match="monstersoup"):
        TranslatedStructure.model_validate(data)


def test_translated_structure_defaults_missing_fields():
    s = TranslatedStructure.model_validate({})
    assert s.boards == []
    assert s.regions == []
    assert s.stacks == []
    assert s.remote_modes == []
    assert s.seniority is None
    assert s.title_hint is None


def test_translated_structure_keeps_optional_fields():
    s = TranslatedStructure.model_validate(
        {
            "boards": ["linkedin"],
            "regions": ["Egypt"],
            "stacks": ["go"],
            "remote_modes": ["remote"],
            "seniority": "senior",
            "title_hint": "Backend Engineer",
        }
    )
    assert s.seniority == "senior"
    assert s.title_hint == "Backend Engineer"


def test_criteria_input_defaults():
    c = CriteriaInput(raw_text="backend roles in Cairo")
    assert c.raw_text == "backend roles in Cairo"
    assert c.keywords == []
    assert c.resume_text is None


def test_criteria_input_holds_keywords_and_resume():
    c = CriteriaInput(
        raw_text="go roles",
        keywords=["go", "kubernetes"],
        resume_text="Skills: Go, Kubernetes",
    )
    assert c.raw_text == "go roles"
    assert c.keywords == ["go", "kubernetes"]
    assert c.resume_text == "Skills: Go, Kubernetes"
