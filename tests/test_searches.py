"""Tests for the search lifecycle service."""

import asyncio
import json
import sqlite3

import pytest

from linkedin_job_checker.models import TranslatedStructure
from linkedin_job_checker.searches import (
    create_searches_from_criteria,
    update_keywords,
)
from linkedin_job_checker.sqlite_store import SqliteStore


@pytest.fixture(autouse=True)
def _config_env(monkeypatch):
    """Provide the env vars ``load_config`` needs inside the service."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin,indeed,bayt")


class StubLLM:
    """LLM stand-in: returns one canned structure per ``translate`` call."""

    def __init__(self, *structures: TranslatedStructure) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._structures = list(structures)

    async def translate(self, criteria: str, resume: str | None) -> TranslatedStructure:
        """Record the call and hand back the next canned structure."""
        self.calls.append((criteria, resume))
        return self._structures.pop(0)


def _fetch_keywords(db: str, search_id: str) -> object:
    """Read one search's ``keywords_json`` straight from the database file."""
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT keywords_json FROM searches WHERE id = ?", (search_id,)
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row[0])


def test_create_persists_one_search_per_params():
    store = SqliteStore(":memory:")
    structure = TranslatedStructure(
        boards=["linkedin"],
        regions=["Egypt"],
        stacks=["go", "python"],
        remote_modes=["remote"],
        seniority="senior",
        title_hint="backend engineer",
    )
    llm = StubLLM(structure)
    ids = asyncio.run(create_searches_from_criteria(store, llm, "senior backend roles"))
    # One search per (region x stack x remote-mode) combination: two stacks.
    assert len(ids) == 2
    searches = store.list_searches()
    assert [s.id for s in searches] == ids
    criteria_id = store.upsert_criteria("senior backend roles")
    for search in searches:
        assert search.criteria_id == criteria_id
        assert search.params.site_name == ["linkedin"]
        assert search.params.location == "Egypt"
        assert search.params.is_remote is True
        assert search.enabled is True


def test_create_passes_criteria_and_resume_to_llm():
    store = SqliteStore(":memory:")
    llm = StubLLM(TranslatedStructure(regions=["Egypt"], stacks=["go"]))
    asyncio.run(
        create_searches_from_criteria(store, llm, "go roles", resume_text="resume text")
    )
    assert llm.calls == [("go roles", "resume text")]
    assert len(store.list_searches()) == 1


def test_second_set_criteria_appends():
    # The review focus: a second /set-criteria must append, never replace.
    store = SqliteStore(":memory:")
    first_llm = StubLLM(
        TranslatedStructure(
            boards=["linkedin"], regions=["Egypt"], stacks=["go", "python"]
        )
    )
    first_ids = asyncio.run(
        create_searches_from_criteria(store, first_llm, "backend roles")
    )
    assert len(first_ids) == 2
    first_snapshot = store.list_searches()

    second_llm = StubLLM(
        TranslatedStructure(boards=["bayt"], regions=["Riyadh"], stacks=["rust"])
    )
    second_ids = asyncio.run(
        create_searches_from_criteria(store, second_llm, "rust roles")
    )

    # The search list grew instead of being replaced.
    searches = store.list_searches()
    assert len(searches) == 3
    assert set(second_ids) == {s.id for s in searches} - set(first_ids)
    # Every pre-existing search survives untouched: same id, params, criteria.
    by_id = {s.id: s for s in searches}
    for search in first_snapshot:
        assert by_id[search.id] == search


def test_update_keywords_mutates_in_place_preserving_dedup(tmp_path):
    db = str(tmp_path / "t.db")
    store = SqliteStore(db)
    llm = StubLLM(TranslatedStructure(boards=["linkedin"], regions=["Egypt"]))
    search_id = asyncio.run(create_searches_from_criteria(store, llm, "go roles"))[0]
    store.mark_seen(search_id, "linkedin", "j-1")
    store.mark_seen(search_id, "indeed", "j-2")

    keywords_dict = {"search_term": "golang", "hours_old": 24}
    asyncio.run(update_keywords(store, search_id, keywords_dict))

    # In place: same single row, same id, still enabled.
    searches = store.list_searches()
    assert len(searches) == 1
    assert searches[0].id == search_id
    assert searches[0].enabled is True
    # The overrides land on the persisted params — what poll_one scrapes
    # with — while unspecified fields keep their current values.
    assert searches[0].params.search_term == "golang"
    assert searches[0].params.hours_old == 24
    assert searches[0].params.site_name == ["linkedin"]
    assert searches[0].params.location == "Egypt"
    # The dedup base survives: previously seen jobs stay seen.
    assert store.is_seen(search_id, "linkedin", "j-1") is True
    assert store.is_seen(search_id, "indeed", "j-2") is True
    # The keyword dict is still persisted on the same search row.
    assert _fetch_keywords(db, search_id) == keywords_dict


def test_update_keywords_accepts_plain_string_term():
    store = SqliteStore(":memory:")
    llm = StubLLM(TranslatedStructure(boards=["linkedin"], regions=["Egypt"]))
    search_id = asyncio.run(create_searches_from_criteria(store, llm, "go roles"))[0]

    # What /set-job-search-keywords <id> <text ...> sends: the whole text
    # after the id is the new search term, verbatim.
    asyncio.run(update_keywords(store, search_id, "senior backend golang"))

    search = store.list_searches()[0]
    assert search.id == search_id
    assert search.params.search_term == "senior backend golang"
    # Only the term changed; every other field is untouched.
    assert search.params.site_name == ["linkedin"]
    assert search.params.location == "Egypt"
    assert search.params.job_type is None


def test_update_keywords_rejects_bad_input():
    store = SqliteStore(":memory:")
    llm = StubLLM(TranslatedStructure(boards=["linkedin"], regions=["Egypt"]))
    search_id = asyncio.run(create_searches_from_criteria(store, llm, "go roles"))[0]

    # A keyword edit must fail loudly, never land as a silent no-op:
    # unknown fields, wrong value types, and empty terms all raise.
    with pytest.raises(ValueError, match="unknown keyword fields: bogus"):
        asyncio.run(update_keywords(store, search_id, {"bogus": 1}))
    with pytest.raises(ValueError, match="search_term"):
        asyncio.run(update_keywords(store, search_id, {"search_term": "  "}))
    with pytest.raises(ValueError, match="invalid hours_old"):
        asyncio.run(update_keywords(store, search_id, {"hours_old": "day"}))
    with pytest.raises(ValueError, match="unknown search"):
        asyncio.run(update_keywords(store, "no-such-id", "golang"))

    # Nothing leaked into the row through any of the failed edits.
    search = store.list_searches()[0]
    assert search.params.search_term == "engineer"
    # The materialized default stays put (72-hour scrape window).
    assert search.params.hours_old == 72
    assert search.params.site_name == ["linkedin"]
