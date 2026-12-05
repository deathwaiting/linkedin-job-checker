"""JobSpy search-parameter materialization.

The LLM translator never emits free-form keyword text; it only returns a
bounded :class:`~linkedin_job_checker.models.TranslatedStructure`. This module
deterministically expands that structure into concrete JobSpy parameter sets —
one :class:`SearchParameters` per (region × stack × remote-mode) combination —
so the search terms are fully reproducible from the structure alone.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from linkedin_job_checker.config import Config
from linkedin_job_checker.models import TranslatedStructure

#: Hard cap on searches materialized from one criteria. The cartesian
#: product of regions × stacks × remote modes is unbounded in principle;
#: a wild (or malicious) LLM translation must not fan the bot out into
#: hundreds of scrapes. Identical parameter sets are de-duplicated first,
#: so the cap is spent on genuinely distinct searches.
MAX_SEARCHES = 10


@dataclass
class SearchParameters:
    """One concrete JobSpy parameter set (persisted as ``params_json``)."""

    site_name: list[str]
    search_term: str
    location: str
    job_type: str | None = None
    is_remote: bool = False
    results_wanted: int = 15
    hours_old: int | None = None


def _dedup_key(p: SearchParameters) -> tuple[object, ...]:
    """A stable hashable key identifying one parameter set."""
    return (
        tuple(p.site_name),
        p.search_term,
        p.location,
        p.job_type,
        p.is_remote,
        p.results_wanted,
        p.hours_old,
    )


def materialize(s: TranslatedStructure, config: Config) -> list[SearchParameters]:
    """Expand ``s`` into one :class:`SearchParameters` per search combination.

    Iterates the cartesian product of regions × stacks × remote modes; an
    empty list counts as a single ``None`` pass, so a partial structure still
    yields one search. Identical parameter sets — e.g. ``hybrid`` and
    ``onsite``, which both mean ``is_remote=False`` — are de-duplicated, and
    the total is capped at :data:`MAX_SEARCHES` (the first combinations in
    cartesian order win). Boards are clipped to the configured job sites
    (falling back to ``config.job_sites`` when nothing overlaps), and
    ``search_term`` is composed as ``seniority? title_hint|engineer stack?``.
    """
    boards = _clip_boards(s.boards, config.job_sites)
    params: list[SearchParameters] = []
    seen: set[tuple[object, ...]] = set()
    for region in _passes(s.regions):
        for stack in _passes(s.stacks):
            for remote_mode in _passes(s.remote_modes):
                candidate = SearchParameters(
                    site_name=list(boards),
                    search_term=_search_term(s.seniority, s.title_hint, stack),
                    location=region or "",
                    job_type=None,
                    is_remote=(
                        remote_mode is not None and remote_mode.lower() == "remote"
                    ),
                )
                key = _dedup_key(candidate)
                if key in seen:
                    continue
                seen.add(key)
                params.append(candidate)
                if len(params) >= MAX_SEARCHES:
                    return params
    return params


def _passes(values: list[str]) -> Iterable[str | None]:
    """Iterate ``values``, or a single ``None`` pass when the list is empty."""
    return values if values else [None]


def _clip_boards(boards: list[str], job_sites: list[str]) -> list[str]:
    """Intersect ``boards`` with ``job_sites``, preserving ``boards`` order.

    Falls back to ``job_sites`` when the intersection is empty, so a structure
    can never push a search onto a board the user has not configured.
    """
    allowed = set(job_sites)
    clipped = [board for board in boards if board in allowed]
    return clipped or list(job_sites)


def _search_term(
    seniority: str | None, title_hint: str | None, stack: str | None
) -> str:
    """Compose the search term: ``seniority? title_hint|engineer stack?``."""
    parts: list[str] = []
    if seniority:
        parts.append(seniority)
    parts.append(title_hint or "engineer")
    if stack:
        parts.append(stack)
    return " ".join(parts)
