"""Tests for the three-stage pipeline's orchestration.

The scrape loop inserts postings; the judge loop judges pending postings;
the notify loop sends suitable ones. The judge and notify loops poll the
store on a fixed interval rather than waiting for a signal: each sweep
runs immediately on startup, then after every interval.
"""

from __future__ import annotations

import asyncio
from typing import Any

from linkedin_job_checker.config import Config
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.scheduler import (
    judge_loop,
    judge_pending,
    notify_loop,
    notify_pending,
    poll_one,
    run,
)
from linkedin_job_checker.scraper import JobPosting
from linkedin_job_checker.sqlite_store import SqliteStore

CRITERIA = "go roles in Egypt"


def _config() -> Config:
    return Config(
        telegram_bot_token="t",
        openrouter_api_key="k",
        poll_min_minutes=20,
        poll_max_minutes=45,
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
        job_url=f"https://jobs.example/{job_id}",
        company_url="https://acme.example",
        description=description,
    )


class Scraper:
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


class Judge:
    def __init__(self, *verdicts: tuple[bool, str]) -> None:
        self.calls: list[tuple[str, str]] = []
        self._verdicts = list(verdicts)

    async def judge(self, description: str, criteria: str) -> tuple[bool, str]:
        self.calls.append((description, criteria))
        if not self._verdicts:
            raise AssertionError("unexpected judge call")
        return self._verdicts.pop(0)


class Notifier:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)


def test_poll_one_inserts_but_does_not_judge_or_notify():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = Scraper([_posting()])

    asyncio.run(poll_one(store, scraper, search_id))

    # The scrape inserted the posting as pending, but judged nothing and
    # sent nothing: those are separate stages now.
    assert len(store.pending_jobs(search_id)) == 1


def test_judge_pending_judges_and_writes_verdicts():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_seen(
        search_id, "linkedin", "j-1", title="Backend", company="Acme", job_url="u"
    )
    store.mark_seen(
        search_id, "linkedin", "j-2", title="Dev", company="Beta", job_url="u"
    )
    judge = Judge((True, "matches"), (False, "no"))

    asyncio.run(judge_pending(store, judge, [search_id]))

    # Empty descriptions fall back to "title at company", matching the
    # pre-split judge input.
    assert judge.calls == [
        ("Backend at Acme", CRITERIA),
        ("Dev at Beta", CRITERIA),
    ]
    # Both moved out of pending; the suitable one is awaiting notification.
    assert store.pending_jobs(search_id) == []
    assert [j.board_job_id for j in store.pending_notifications(search_id)] == ["j-1"]


def test_notify_pending_sends_suitable_only():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_seen(search_id, "linkedin", "j-1", title="A", job_url="https://a")
    store.mark_judged(search_id, "linkedin", "j-1", "SUITABLE", "matches")
    notifier = Notifier()

    asyncio.run(notify_pending(store, notifier, [search_id]))

    assert len(notifier.sent) == 1
    assert "https://a" in notifier.sent[0]
    # No longer pending notification after the send.
    assert store.pending_notifications(search_id) == []


class Sleeps:
    """A ``sleep_fn`` that records durations instead of sleeping."""

    def __init__(self) -> None:
        self.values: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.values.append(seconds)


def test_run_inserts_pending_and_stops():
    store = SqliteStore(":memory:", now_fn=lambda: 0.0)
    search_id = _seed_search(store)
    scraper = Scraper([_posting()])

    sleeps = Sleeps()
    stops = iter([True])

    asyncio.run(
        run(
            _config(),
            store,
            scraper,
            should_stop=lambda: next(stops),
            now_fn=lambda: 1_000.0,
            sleep_fn=sleeps,
        )
    )

    # The scrape inserted j-1 as pending for the judge stage.
    assert store.is_seen(search_id, "linkedin", "j-1") is True


def test_judge_loop_sweeps_pending_without_waiting():
    # A posting left PENDING by an earlier process is judged on the very
    # first sweep — no waiting for an interval — then one interval sleep,
    # then the stop check ends the loop.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_seen(
        search_id, "linkedin", "j-1", title="Backend", company="Acme", job_url="u"
    )
    judge = Judge((True, "matches"))
    sleeps = Sleeps()
    stops = iter([False, True])

    asyncio.run(
        judge_loop(
            store,
            judge,
            poll_seconds=30.0,
            should_stop=lambda: next(stops),
            sleep_fn=sleeps,
        )
    )

    assert judge.calls == [("Backend at Acme", CRITERIA)]
    assert store.pending_jobs(search_id) == []
    assert sleeps.values == [30.0]


def test_notify_loop_sends_without_waiting():
    # A suitable, undelivered posting is sent on the very first sweep,
    # then one interval sleep, then the stop check ends the loop.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_seen(
        search_id,
        "linkedin",
        "j-1",
        title="Backend Engineer",
        company="Acme",
        job_url="https://jobs.example/1",
    )
    store.mark_judged(search_id, "linkedin", "j-1", "SUITABLE", "matches")
    notifier = Notifier()
    sleeps = Sleeps()
    stops = iter([False, True])

    asyncio.run(
        notify_loop(
            store,
            notifier,
            poll_seconds=30.0,
            should_stop=lambda: next(stops),
            sleep_fn=sleeps,
        )
    )

    assert len(notifier.sent) == 1
    assert "https://jobs.example/1" in notifier.sent[0]
    assert store.pending_notifications(search_id) == []
    assert sleeps.values == [30.0]


def test_loops_sweep_an_empty_store_cleanly():
    # Before any search exists the loops sweep once, find nothing, and
    # stop before the first sleep — no errors, no calls, no sleeps.
    store = SqliteStore(":memory:")
    judge = Judge()
    notifier = Notifier()
    sleeps = Sleeps()

    asyncio.run(
        judge_loop(
            store,
            judge,
            poll_seconds=30.0,
            should_stop=lambda: True,
            sleep_fn=sleeps,
        )
    )
    asyncio.run(
        notify_loop(
            store,
            notifier,
            poll_seconds=30.0,
            should_stop=lambda: True,
            sleep_fn=sleeps,
        )
    )

    assert judge.calls == []
    assert notifier.sent == []
    assert sleeps.values == []


def test_judge_loop_retries_failed_judges_next_sweep():
    # An LLM failure mid-sweep is contained: the posting stays PENDING
    # and the next sweep retries it — the loop itself lives on.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_seen(
        search_id, "linkedin", "j-1", title="Backend", company="Acme", job_url="u"
    )

    class FlakyJudge:
        """Raises on the first call; healthy afterwards."""

        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def judge(self, description: str, criteria: str) -> tuple[bool, str]:
            self.calls.append((description, criteria))
            if len(self.calls) == 1:
                raise RuntimeError("llm outage")
            return (True, "matches")

    judge = FlakyJudge()
    sleeps = Sleeps()
    stops = iter([False, False, True])

    asyncio.run(
        judge_loop(
            store,
            judge,
            poll_seconds=30.0,
            should_stop=lambda: next(stops),
            sleep_fn=sleeps,
        )
    )

    assert len(judge.calls) == 2  # the failing sweep 1 + the retry sweep 2
    assert store.pending_jobs(search_id) == []
    assert sleeps.values == [30.0, 30.0]
