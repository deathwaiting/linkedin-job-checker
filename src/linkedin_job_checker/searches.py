"""Search lifecycle service: criteria text in, persisted searches out.

This module owns the orchestration behind ``/set-criteria`` and
``/set-job-search-keywords``: translating natural-language criteria via
the LLM, expanding the bounded structure into concrete parameter sets,
and persisting them — appending, never replacing.
"""

from __future__ import annotations

from typing import Any, Protocol

from linkedin_job_checker.config import load_config
from linkedin_job_checker.models import TranslatedStructure
from linkedin_job_checker.parameters import materialize
from linkedin_job_checker.store import Store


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
    store: Store, search_id: str, keywords_dict: dict[str, Any]
) -> None:
    """Overwrite the keywords of ``search_id`` in place.

    The store serializes the dict into the existing search row: the id,
    params, and dedup history are untouched, so already-seen jobs are
    never re-notified.
    """
    store.update_search_keywords(search_id, keywords_dict)
