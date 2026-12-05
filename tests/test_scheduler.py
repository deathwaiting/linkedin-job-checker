"""Tests for the poll scheduler: seeding, judging, notifying, and backoff."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from linkedin_job_checker.config import Config
from linkedin_job_checker.notify import format_notification
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.scheduler import poll_one, run
from linkedin_job_checker.scraper import JobPosting, ScrapeRateLimited
from linkedin_job_checker.sqlite_store import SqliteStore

CRITERIA = "go roles in Egypt"


def _config(min_minutes: int = 20, max_minutes: int = 45) -> Config:
    return Config(
        telegram_bot_token="t",
        openrouter_api_key="k",
        poll_min_minutes=min_minutes,
        poll_max_minutes=max_minutes,
    )


def _seed_search(store: SqliteStore) -> str:
    criteria_id = store.upsert_criteria(CRITERIA)
    return store.add_search(criteria_id, SearchParameters(["linkedin"], "go", "Cairo"))


def _posting(job_id: str = "j-1", description: str = "Go backend role") -> JobPosting:
    return JobPosting(
        board="linkedin",
        board_job_id=job_id,
        title="Backend Engineer",
        company="Acme",
        job_url="https://jobs.example/1",
        company_url="https://acme.example",
        description=description,
    )


class StubScraper:
    """Scraper stand-in: yields canned results (or raises) one per call."""

    def __init__(self, *results: Any) -> None:
        self.calls: list[SearchParameters] = []
        self._results = list(results)

    async def __call__(self, params: SearchParameters) -> list[JobPosting]:
        self.calls.append(params)
        if not self._results:
            return []
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class StubJudge:
    """LLM stand-in: returns one canned verdict per ``judge`` call."""

    def __init__(self, *verdicts: tuple[bool, str]) -> None:
        self.calls: list[tuple[str, str]] = []
        self._verdicts = list(verdicts)

    async def judge(self, description: str, criteria: str) -> tuple[bool, str]:
        self.calls.append((description, criteria))
        if not self._verdicts:
            raise AssertionError("unexpected judge call")
        return self._verdicts.pop(0)


class StubNotifier:
    """Bot stand-in that records every notification it is asked to send."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)


def _recording_sleep(sleeps: list[float]) -> Any:
    """A ``sleep_fn`` for ``run`` that records durations instead of sleeping."""

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return sleep


def test_new_posting_notifies_and_is_marked_seen():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)  # an earlier poll already seeded the board
    scraper = StubScraper([_posting()])
    llm = StubJudge((True, "matches the criteria"))
    notifier = StubNotifier()

    asyncio.run(poll_one(store, scraper, llm, notifier, search_id, CRITERIA))

    assert notifier.sent == [format_notification(_posting())]
    assert store.is_seen(search_id, "linkedin", "j-1") is True
    assert llm.calls == [("Go backend role", CRITERIA)]


def test_unsuitable_posting_is_not_notified():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_posting()])
    llm = StubJudge((False, "wrong stack"))
    notifier = StubNotifier()

    asyncio.run(poll_one(store, scraper, llm, notifier, search_id, CRITERIA))

    assert notifier.sent == []
    assert store.is_seen(search_id, "linkedin", "j-1") is True


def test_first_poll_seeds_silently():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = StubScraper([_posting("j-1"), _posting("j-2")])
    llm = StubJudge()  # no verdicts: any judge call fails the test
    notifier = StubNotifier()

    assert store.has_polled(search_id) is False
    asyncio.run(poll_one(store, scraper, llm, notifier, search_id, CRITERIA))

    assert store.has_polled(search_id) is True
    assert store.is_seen(search_id, "linkedin", "j-1") is True
    assert store.is_seen(search_id, "linkedin", "j-2") is True
    assert llm.calls == []
    assert notifier.sent == []


def test_first_poll_rate_limited_keeps_seeding_on_retry():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = StubScraper(ScrapeRateLimited("429 too many requests"))
    llm = StubJudge()
    notifier = StubNotifier()

    with pytest.raises(ScrapeRateLimited):
        asyncio.run(poll_one(store, scraper, llm, notifier, search_id, CRITERIA))

    # The poll never completed, so the search still looks un-polled and
    # the retry seeds silently instead of notifying the whole board.
    assert store.has_polled(search_id) is False
    assert llm.calls == []
    assert notifier.sent == []


def test_seen_posting_is_not_rejudged_or_renotified():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    store.mark_seen(search_id, "linkedin", "j-1")
    scraper = StubScraper([_posting()])  # j-1, already seen
    llm = StubJudge()
    notifier = StubNotifier()

    asyncio.run(poll_one(store, scraper, llm, notifier, search_id, CRITERIA))

    assert llm.calls == []
    assert notifier.sent == []


def test_empty_description_falls_back_to_title_and_company():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_posting(description="")])
    llm = StubJudge((True, "matches"))
    notifier = StubNotifier()

    asyncio.run(poll_one(store, scraper, llm, notifier, search_id, CRITERIA))

    # v1: no description fetch — the judge still gets title + company.
    assert llm.calls == [("Backend Engineer at Acme", CRITERIA)]
    assert notifier.sent == [format_notification(_posting(description=""))]


def test_run_polls_jitters_and_notifies():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)  # the seeding poll already happened
    scraper = StubScraper([_posting()])
    llm = StubJudge((True, "matches"))
    notifier = StubNotifier()
    sleeps: list[float] = []
    stops = iter([True])  # stop after the first processed cycle
    start = 1_000.0

    asyncio.run(
        run(
            _config(),
            store,
            scraper,
            llm,
            notifier,
            should_stop=lambda: next(stops),
            now_fn=lambda: start,
            sleep_fn=_recording_sleep(sleeps),
        )
    )

    assert notifier.sent == [format_notification(_posting())]
    assert llm.calls == [("Go backend role", CRITERIA)]
    # Rescheduled into the jitter window [start + 20*60, start + 45*60].
    assert store.get_next_poll_due(start) == []
    assert search_id in store.get_next_poll_due(start + 45 * 60)


def test_rate_limited_search_backs_off_exponentially_without_notify():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = StubScraper(
        ScrapeRateLimited("429 too many requests"),
        ScrapeRateLimited("rate limited"),
    )
    llm = StubJudge()
    notifier = StubNotifier()
    sleeps: list[float] = []
    stops = iter([False, False, True])  # three cycles, stop after the third
    base = 20 * 60
    start = 1_000.0
    # Cycle 1 runs at start; cycle 2 must be past the first backoff; the
    # third tick sits inside the doubled backoff window's edge.
    times = iter([start, start + base + 1, start + 3 * base])

    asyncio.run(
        run(
            _config(),
            store,
            scraper,
            llm,
            notifier,
            should_stop=lambda: next(stops),
            now_fn=lambda: next(times),
            sleep_fn=_recording_sleep(sleeps),
        )
    )

    assert llm.calls == []
    assert notifier.sent == []
    # Two consecutive rate limits: first backoff is one poll-min window,
    # the second doubles it — so the search is due only past start+4601.
    assert store.get_next_poll_due(start + 3 * base) == []
    assert search_id in store.get_next_poll_due(start + 3 * base + base * 2 + 1)
    assert len(sleeps) == 2
