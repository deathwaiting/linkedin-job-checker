"""Full-flow integration test: the real pipeline, stubbed externals.

Everything here is the real thing — the SQLite store, the search
lifecycle service, parameter materialization, the poll scheduler, and
notification formatting — wired together the way ``main`` wires them.
Only the two genuine externals are stubbed: the scraper (a mutable
board, so a posting can "appear" between polls) and the LLM (one fixed
translation, always-suitable verdicts). The bot is a recording stand-in
for ``send``.

What is pinned is the composition, not any single unit: criteria text
becomes a persisted, materialized search; a poll scrapes exactly those
parameters; a new posting is judged against the stored criteria and
notified exactly once; and a repoll of the same board never notifies
again.
"""

from __future__ import annotations

import asyncio

import pytest

from linkedin_job_checker.models import TranslatedStructure
from linkedin_job_checker.notify import format_notification
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.scheduler import judge_pending, notify_pending, poll_one
from linkedin_job_checker.scraper import JobPosting
from linkedin_job_checker.searches import create_searches_from_criteria
from linkedin_job_checker.sqlite_store import SqliteStore

CHAT_ID = 100_200
CRITERIA = "hybrid java roles in Egypt"


@pytest.fixture(autouse=True)
def _config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide the env vars ``load_config`` reads at creation time."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin,indeed,bayt")


class StubLLM:
    """LLM stand-in: one fixed translation, always-suitable verdicts."""

    def __init__(self, structure: TranslatedStructure) -> None:
        self.structure = structure
        self.translate_calls: list[tuple[str, str | None]] = []
        self.judge_calls: list[tuple[str, str]] = []

    async def translate(self, criteria: str, resume: str | None) -> TranslatedStructure:
        """Record the call and hand back the fixed structure."""
        self.translate_calls.append((criteria, resume))
        return self.structure

    async def judge(self, description: str, criteria: str) -> tuple[bool, str]:
        """Record the call; every posting under judgment is suitable."""
        self.judge_calls.append((description, criteria))
        return (True, "matches the criteria")


class StubScraper:
    """Scraper stand-in scraping a mutable board, like a real one across polls."""

    def __init__(self) -> None:
        self.board: list[JobPosting] = []
        self.calls: list[SearchParameters] = []

    async def __call__(self, params: SearchParameters) -> list[JobPosting]:
        """Record the scraped params and return the current board."""
        self.calls.append(params)
        return list(self.board)


class StubBot:
    """Bot stand-in that records every notification it is asked to send."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)


def _posting(
    job_id: str = "java-42",
    title: str = "Java Backend Engineer",
    description: str = "Hybrid Java backend role in Cairo.",
) -> JobPosting:
    """A job on the board; the defaults are the one that appears between polls."""
    return JobPosting(
        board="linkedin",
        board_job_id=job_id,
        title=title,
        company="Acme",
        job_url=f"https://jobs.example/{job_id}",
        company_url="https://acme.example",
        description=description,
    )


def _criteria_structure() -> TranslatedStructure:
    """The fixed translation the stub LLM returns for the criteria text."""
    return TranslatedStructure(
        boards=["linkedin"],
        regions=["Egypt"],
        stacks=["java"],
        remote_modes=["hybrid"],
    )


def test_end_to_end_new_posting_notified() -> None:
    store = SqliteStore(":memory:")
    assert store.register_user(CHAT_ID) is True
    assert store.get_active_chat_id() == CHAT_ID
    llm = StubLLM(_criteria_structure())
    scraper = StubScraper()
    bot = StubBot()

    # /set-criteria: the criteria text becomes one persisted search,
    # materialized from the translated structure.
    search_ids = asyncio.run(create_searches_from_criteria(store, llm, CRITERIA))
    assert len(search_ids) == 1
    search_id = search_ids[0]
    assert llm.translate_calls == [(CRITERIA, None)]
    searches = store.list_searches()
    assert [s.id for s in searches] == [search_id]
    criteria_text = store.get_criteria_text(searches[0].criteria_id)
    assert criteria_text == CRITERIA

    # Poll 1: the board already carries one posting. There is no silent
    # seed anymore — it is inserted like any posting, then judged and
    # notified once the stages run.
    scraper.board = [
        _posting("java-41", "Java Engineer", "An older Java role already on the board.")
    ]
    asyncio.run(poll_one(store, scraper, search_id))
    assert llm.judge_calls == []  # the scrape stage alone judges nothing
    assert bot.sent == []
    # The search scraped is the one materialized from the criteria.
    assert len(scraper.calls) == 1
    assert scraper.calls[0].site_name == ["linkedin"]
    assert scraper.calls[0].location == "Egypt"
    assert scraper.calls[0].search_term == "engineer java"
    assert scraper.calls[0].is_remote is False

    older = _posting(
        "java-41", "Java Engineer", "An older Java role already on the board."
    )
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, bot, [search_id]))
    assert llm.judge_calls == [
        ("An older Java role already on the board.", CRITERIA)
    ]
    assert bot.sent == [format_notification(older)]

    # A new job appears on the board; poll 2 inserts it (no judge, no
    # notify yet — those are separate stages driven explicitly).
    scraper.board = [older, _posting()]
    asyncio.run(poll_one(store, scraper, search_id))
    assert len(llm.judge_calls) == 1
    assert len(bot.sent) == 1

    # The judge stage judges the pending posting; the notify stage sends it.
    asyncio.run(judge_pending(store, llm, [search_id]))
    assert llm.judge_calls[-1] == ("Hybrid Java backend role in Cairo.", CRITERIA)
    asyncio.run(notify_pending(store, bot, [search_id]))
    assert len(bot.sent) == 2

    # The notification is the formatted posting: the job link first, then
    # title @ company, the company link, and the description.
    message = bot.sent[-1]
    assert "https://jobs.example/java-42" in message
    assert "Java Backend Engineer" in message
    assert "Acme" in message

    # Poll 3: same board, same postings. Dedup holds end to end — no
    # second judge call, no second notification.
    asyncio.run(poll_one(store, scraper, search_id))
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, bot, [search_id]))
    assert len(llm.judge_calls) == 2
    assert len(bot.sent) == 2
    assert store.is_seen(search_id, "linkedin", "java-42") is True


def test_second_set_criteria_appends() -> None:
    store = SqliteStore(":memory:")
    assert store.register_user(CHAT_ID) is True

    first_llm = StubLLM(_criteria_structure())
    first_ids = asyncio.run(create_searches_from_criteria(store, first_llm, CRITERIA))
    assert first_llm.translate_calls == [(CRITERIA, None)]
    first_snapshot = store.list_searches()
    assert len(first_ids) == 1

    # A second /set-criteria, with different criteria and a resume.
    second_llm = StubLLM(
        TranslatedStructure(
            boards=["bayt"], regions=["Riyadh"], stacks=["go", "python"]
        )
    )
    second_ids = asyncio.run(
        create_searches_from_criteria(
            store,
            second_llm,
            "golang roles in Riyadh",
            resume_text="resume text",
        )
    )
    assert second_llm.translate_calls == [("golang roles in Riyadh", "resume text")]
    assert len(second_ids) == 2  # two stacks -> two searches

    # The list grew (1 -> 3); nothing was replaced.
    searches = store.list_searches()
    assert len(searches) == 3
    # Every first search survives untouched: same id, criteria, params.
    by_id = {s.id: s for s in searches}
    for search in first_snapshot:
        assert by_id[search.id] == search
    # The new ids are new rows, not rewrites of the old ones.
    assert set(second_ids).isdisjoint(set(first_ids))
    # Both criteria texts round-trip through the store.
    assert store.get_criteria_text(by_id[first_ids[0]].criteria_id) == CRITERIA
    assert (
        store.get_criteria_text(by_id[second_ids[0]].criteria_id)
        == "golang roles in Riyadh"
    )
