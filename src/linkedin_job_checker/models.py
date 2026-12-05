"""Domain models: the criteria translation contract.

``CriteriaInput`` is what the user sends (raw search text plus optional
keywords and resume text); ``TranslatedStructure`` is the bounded output
the LLM translator must produce for that input.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

#: Job boards the translator may emit (JobSpy site names), as an allow-list.
ALLOWED_BOARDS: frozenset[str] = frozenset(
    {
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
    }
)


class CriteriaInput(BaseModel):
    """Raw search text plus optional keywords and resume text."""

    raw_text: str
    keywords: list[str] = Field(default_factory=list)
    resume_text: str | None = None


class TranslatedStructure(BaseModel):
    """Bounded LLM output: the structured job-search parameters.

    List fields default to empty so partial LLM output still validates;
    ``boards`` must only contain names from :data:`ALLOWED_BOARDS`.
    """

    boards: list[str] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=list)
    stacks: list[str] = Field(default_factory=list)
    remote_modes: list[str] = Field(default_factory=list)
    seniority: str | None = None
    title_hint: str | None = None

    @field_validator("boards")
    @classmethod
    def check_boards(cls, value: list[str]) -> list[str]:
        """Reject board names outside :data:`ALLOWED_BOARDS`."""
        invalid = sorted(set(value) - ALLOWED_BOARDS)
        if invalid:
            raise ValueError(f"unknown job boards: {invalid}")
        return value
