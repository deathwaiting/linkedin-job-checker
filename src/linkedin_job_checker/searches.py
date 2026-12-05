"""Search lifecycle service: criteria text in, persisted searches out.

This module owns the orchestration behind ``/set-criteria`` and
``/set-job-search-keywords``: translating natural-language criteria via
the LLM, expanding the bounded structure into concrete parameter sets,
and persisting them — appending, never replacing — plus applying a
keyword edit onto an existing search's persisted params, in place.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Protocol

from linkedin_job_checker.config import load_config
from linkedin_job_checker.models import TranslatedStructure
from linkedin_job_checker.parameters import materialize
from linkedin_job_checker.store import Search, Store


class Translator(Protocol):
    """The ``translate`` slice of ``LLMClient`` this service depends on.

    Kept as a narrow protocol (mirroring ``Store``) so tests can plug in
    a stub while the real ``LLMClient`` satisfies it structurally.
    """

    async def translate(
        self, criteria: str, resume: str | None
    ) -> TranslatedStructure: ...


async def create_searches_from_criteria(
    store: Store,
    llm: Translator,
    criteria_text: str,
    resume_text: str | None = None,
) -> list[str]:
    """Turn criteria text into persisted searches; return the new ids.

    Translates via ``llm.translate``, materializes the structure into one
    :class:`~linkedin_job_checker.parameters.SearchParameters` per search
    combination, and persists one search per parameter set. APPEND-only:
    a second call never deletes or replaces earlier searches.

    The ``Config`` used for materialization is loaded from the process
    environment via :func:`~linkedin_job_checker.config.load_config`.
    """
    structure = await llm.translate(criteria_text, resume_text)
    criteria_id = store.upsert_criteria(criteria_text)
    search_ids: list[str] = []
    for params in materialize(structure, load_config()):
        search_ids.append(store.add_search(criteria_id, params))
    return search_ids


async def update_keywords(
    store: Store, search_id: str, keywords: str | dict[str, Any]
) -> None:
    """Overwrite ``search_id``'s keywords; the next poll scrapes with them.

    A plain string replaces ``search_term`` outright. A dict maps a
    small set of overridable
    :class:`~linkedin_job_checker.parameters.SearchParameters` fields —
    ``search_term`` at minimum — onto the search's persisted params,
    merged over the current values so unspecified fields are kept.

    The search keeps its id, criteria, enabled state, and schedule, and
    its dedup history is untouched: dedup keys on
    ``(board, board_job_id)``, so editing the term never re-notifies a
    job the search has already seen. The raw overrides are additionally
    recorded on the search row (``keywords_json``) for introspection.

    Raises:
        ValueError: ``search_id`` is unknown, or ``keywords`` names
            fields that are not overridable or holds wrongly-typed or
            empty values.
    """
    overrides = _checked_overrides(keywords)
    params = dataclasses.replace(_search(store, search_id).params, **overrides)
    store.update_search_params(search_id, params)
    store.update_search_keywords(search_id, overrides)


#: ``SearchParameters`` fields a keyword edit may override, with the
#: value types the persisted params must round-trip. ``site_name`` is
#: deliberately absent: boards are clipped to the configured job sites
#: when a search is materialized, and a raw edit must not bypass that.
_KEYWORD_FIELDS: dict[str, tuple[type[Any], ...]] = {
    "search_term": (str,),
    "location": (str,),
    "job_type": (str, type(None)),
    "is_remote": (bool,),
    "results_wanted": (int,),
    "hours_old": (int, type(None)),
}


def _checked_overrides(keywords: str | dict[str, Any]) -> dict[str, Any]:
    """Validate ``keywords`` into ``SearchParameters`` field overrides.

    A plain string is the new ``search_term``; a dict maps overridable
    field names onto new values. Anything else — unknown fields, wrong
    value types, an empty term — raises ``ValueError``: a keyword edit
    must fail loudly, never land as a silent no-op.
    """
    overrides: dict[str, Any] = (
        {"search_term": keywords.strip()}
        if isinstance(keywords, str)
        else dict(keywords)
    )
    unknown = sorted(set(overrides) - set(_KEYWORD_FIELDS))
    if unknown:
        raise ValueError(f"unknown keyword fields: {', '.join(unknown)}")
    for field, value in overrides.items():
        if not isinstance(value, _KEYWORD_FIELDS[field]):
            raise ValueError(f"invalid {field} value: {value!r}")
    if "search_term" in overrides and not str(overrides["search_term"]).strip():
        raise ValueError("search_term must be a non-empty string")
    return overrides


def _search(store: Store, search_id: str) -> Search:
    """The persisted search row for ``search_id``.

    Raises:
        ValueError: no search exists under ``search_id``.
    """
    for search in store.list_searches():
        if search.id == search_id:
            return search
    raise ValueError(f"unknown search: {search_id}")
