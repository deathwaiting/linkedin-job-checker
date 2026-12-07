"""Tests for the poll scheduler: seeding, judging, notifying, and backoff.

The scheduler is now three stages — scrape (``poll_one`` / ``run``), judge
(``judge_pending`` / ``judge_loop``), and notify (``notify_pending`` /
``notify_loop``) — so each test drives the stages it cares about. Scrape-only
tests call ``poll_one``; tests that pin judge/notify behaviour drive all three
stages through the ``_poll`` helper, mirroring how ``main`` wires the loops.
"""

from __future__ import annotations

import asyncio
import datetime
from typing import Any

import pytest

from linkedin_job_checker.config import Config
from linkedin_job_checker.llm import LLMResponseError
from linkedin_job_checker.notify import format_notification
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.scheduler import (
    _IDLE_SLEEP_SECONDS,
    _PACE_MAX_SECONDS,
    _PACE_MIN_SECONDS,
    judge_pending,
    notify_pending,
    poll_one,
    run,
)
from linkedin_job_checker.scraper import JobPosting, ScrapeRateLimited
from linkedin_job_checker.searches import update_keywords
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


class FlakyJudge:
    """LLM stand-in that raises for one description and passes others."""

    def __init__(self, bad_description: str) -> None:
        self.calls: list[tuple[str, str]] = []
        self._bad_description = bad_description

    async def judge(self, description: str, criteria: str) -> tuple[bool, str]:
        self.calls.append((description, criteria))
        if description == self._bad_description:
            raise LLMResponseError("judge: bad verdict JSON")
        return (True, "matches")


class ExplodingNotifier:
    """Bot stand-in whose ``send`` always raises."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)  # record the attempt before failing
        raise self.error


class PerSearchScraper:
    """Scraper stand-in keyed on the search's ``search_term``.

    ``get_next_poll_due`` orders due searches by id, so results cannot be
    handed out positionally — they are mapped per search term instead.
    """

    def __init__(self, results: dict[str, list[JobPosting]]) -> None:
        self.calls: list[SearchParameters] = []
        self._results = results

    async def __call__(self, params: SearchParameters) -> list[JobPosting]:
        self.calls.append(params)
        return self._results.get(params.search_term, [])


def _recording_sleep(sleeps: list[float]) -> Any:
    """A ``sleep_fn`` for ``run`` that records durations instead of sleeping."""

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return sleep


def _poll(
    store: SqliteStore,
    scraper: StubScraper,
    llm: StubJudge,
    notifier: StubNotifier,
    search_id: str,
) -> None:
    """Run one scrape / judge / notify round for ``search_id``."""
    asyncio.run(poll_one(store, scraper, search_id))
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))


def test_new_posting_notifies_and_is_marked_seen():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)  # an earlier poll already seeded the board
    scraper = StubScraper([_posting()])
    llm = StubJudge((True, "matches the criteria"))
    notifier = StubNotifier()

    _poll(store, scraper, llm, notifier, search_id)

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

    _poll(store, scraper, llm, notifier, search_id)

    assert notifier.sent == []
    assert store.is_seen(search_id, "linkedin", "j-1") is True


def test_first_poll_seeds_silently():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = StubScraper([_posting("j-1"), _posting("j-2")])
    llm = StubJudge()  # no verdicts: any judge call fails the test
    notifier = StubNotifier()

    assert store.has_polled(search_id) is False
    asyncio.run(poll_one(store, scraper, search_id))
    # Even after the judge + notify stages run, nothing is judged or sent:
    # the seed poll only marks the board seen.
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))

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
        asyncio.run(poll_one(store, scraper, search_id))

    # The poll never completed, so the search still looks un-polled and
    # the retry seeds silently instead of notifying the whole board.
    assert store.has_polled(search_id) is False
    asyncio.run(judge_pending(store, llm, [search_id]))
    assert llm.calls == []
    assert notifier.sent == []


def test_seen_posting_is_not_rejudged_or_renotified():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    # j-1 was already seen and handled (marked judged with no verdict).
    store.mark_seen(search_id, "linkedin", "j-1")
    store.mark_judged(search_id, "linkedin", "j-1", "UNKNOWN")
    scraper = StubScraper([_posting()])  # j-1, already seen
    llm = StubJudge()
    notifier = StubNotifier()

    _poll(store, scraper, llm, notifier, search_id)

    assert llm.calls == []
    assert notifier.sent == []


def test_empty_description_falls_back_to_title_and_company():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_posting(description="")])
    llm = StubJudge((True, "matches"))
    notifier = StubNotifier()

    _poll(store, scraper, llm, notifier, search_id)

    # v1: no description fetch — the judge still gets title + company.
    assert llm.calls == [("Backend Engineer at Acme", CRITERIA)]
    assert notifier.sent == [format_notification(_posting(description=""))]


def test_judge_failure_leaves_posting_pending(caplog):
    # Regression (LLM judge failure silently loses postings): a posting is
    # inserted as PENDING by the scrape stage, and a judge that raises
    # leaves it PENDING — it is retried by the judge loop, never silently
    # swallowed. It is seen (in the dedup table) but not yet judged, so it
    # is neither notified nor re-scraped as new.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)  # an earlier poll seeded the board
    scraper = StubScraper([_posting()])
    llm = FlakyJudge(bad_description="Go backend role")  # raises for j-1
    notifier = StubNotifier()

    with caplog.at_level("WARNING"):
        _poll(store, scraper, llm, notifier, search_id)

    # The judge failure was logged (with the posting id) and skipped —
    # not raised — and the posting stays pending for the next judge pass.
    assert "j-1" in caplog.text
    assert notifier.sent == []
    assert store.is_seen(search_id, "linkedin", "j-1") is True  # inserted
    assert [j.board_job_id for j in store.pending_jobs(search_id)] == ["j-1"]

    # The retry with a healthy judge judges and notifies it exactly once.
    retry_llm = StubJudge((True, "matches"))
    asyncio.run(judge_pending(store, retry_llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))
    assert retry_llm.calls == [("Go backend role", CRITERIA)]
    assert notifier.sent == [format_notification(_posting())]


def test_judge_failure_skips_posting_but_notifies_rest_of_batch(caplog):
    # Regression (a judge failure aborts the whole batch): one posting's
    # bad LLM response must not stop the rest of the batch. The failing
    # posting is logged and skipped (stays pending, retried next pass);
    # the healthy one is judged and notified in the same pass.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    bad = _posting("j-1", description="go role desc")
    good = _posting("j-2", description="java role desc")
    scraper = StubScraper([bad, good])
    llm = FlakyJudge(bad_description="go role desc")  # raises for j-1 only
    notifier = StubNotifier()

    with caplog.at_level("WARNING"):
        _poll(store, scraper, llm, notifier, search_id)

    # The failing posting was logged and skipped; the healthy one was
    # judged and notified on the same pass.
    assert "j-1" in caplog.text
    assert notifier.sent == [format_notification(good)]
    assert store.is_seen(search_id, "linkedin", "j-1") is True  # inserted
    assert store.is_seen(search_id, "linkedin", "j-2") is True
    assert [j.board_job_id for j in store.pending_jobs(search_id)] == ["j-1"]

    # Next pass: j-1 is retried with a healthy judge and notified once.
    retry_llm = StubJudge((True, "matches"))
    asyncio.run(judge_pending(store, retry_llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))
    assert retry_llm.calls == [("go role desc", CRITERIA)]
    assert notifier.sent == [format_notification(good), format_notification(bad)]


def test_empty_first_poll_does_not_count_as_seeded():
    # Regression (partial first poll): an empty first scrape must not mark
    # the search seeded — otherwise the next, fuller poll would judge and
    # notify the whole board instead of seeding silently.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = StubScraper([], [_posting("j-1"), _posting("j-2")])
    llm = StubJudge()
    notifier = StubNotifier()

    asyncio.run(poll_one(store, scraper, search_id))

    assert store.has_polled(search_id) is False  # empty poll: not seeded

    asyncio.run(poll_one(store, scraper, search_id))
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))

    # The first non-empty poll seeds silently: no judge, no notify.
    assert store.has_polled(search_id) is True
    assert llm.calls == []
    assert notifier.sent == []
    assert store.is_seen(search_id, "linkedin", "j-1") is True
    assert store.is_seen(search_id, "linkedin", "j-2") is True


def test_failing_first_scrape_does_not_count_as_seeded():
    # Same rule when the scrape fails outright: the poll never completed,
    # so a later successful poll still seeds instead of notifying.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = StubScraper(ValueError("jobspy exploded"), [_posting("j-1")])
    llm = StubJudge()
    notifier = StubNotifier()

    with pytest.raises(ValueError, match="jobspy exploded"):
        asyncio.run(poll_one(store, scraper, search_id))
    assert store.has_polled(search_id) is False

    asyncio.run(poll_one(store, scraper, search_id))
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))

    assert store.has_polled(search_id) is True
    assert llm.calls == []
    assert notifier.sent == []
    assert store.is_seen(search_id, "linkedin", "j-1") is True


def test_run_scrapes_jitters_and_inserts_pending():
    store = SqliteStore(":memory:", now_fn=lambda: 0.0)
    search_id = _seed_search(store)
    store.mark_polled(search_id)  # the seeding poll already happened
    scraper = StubScraper([_posting()])
    judge_wake = asyncio.Event()
    sleeps: list[float] = []
    stops = iter([True])  # stop after the first processed cycle
    start = 1_000.0

    asyncio.run(
        run(
            _config(),
            store,
            scraper,
            judge_wake,
            should_stop=lambda: next(stops),
            now_fn=lambda: start,
            sleep_fn=_recording_sleep(sleeps),
        )
    )

    # The scrape inserted j-1 as pending and signalled the judge to wake.
    assert [j.board_job_id for j in store.pending_jobs(search_id)] == ["j-1"]
    assert judge_wake.is_set() is True
    # Rescheduled into the jitter window [start + 20*60, start + 45*60].
    assert store.get_next_poll_due(start) == []
    assert search_id in store.get_next_poll_due(start + 45 * 60)


def test_rate_limited_search_backs_off_exponentially_without_notify():
    store = SqliteStore(":memory:", now_fn=lambda: 0.0)
    search_id = _seed_search(store)
    scraper = StubScraper(
        ScrapeRateLimited("429 too many requests"),
        ScrapeRateLimited("rate limited"),
    )
    judge_wake = asyncio.Event()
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
            judge_wake,
            should_stop=lambda: next(stops),
            now_fn=lambda: next(times),
            sleep_fn=_recording_sleep(sleeps),
        )
    )

    # Nothing was inserted, so the judge was never woken.
    assert judge_wake.is_set() is False
    # Two consecutive rate limits: first backoff is one poll-min window,
    # the second doubles it — so the search is due only past start+4601.
    assert store.get_next_poll_due(start + 3 * base) == []
    assert search_id in store.get_next_poll_due(start + 3 * base + base * 2 + 1)
    # Two idle sleeps (one per cycle transition) plus one pacing sleep
    # per scrape: two scrapes happened, both rate-limited.
    assert sleeps.count(_IDLE_SLEEP_SECONDS) == 2
    paces = [s for s in sleeps if s != _IDLE_SLEEP_SECONDS]
    assert len(paces) == 2
    assert all(_PACE_MIN_SECONDS <= p <= _PACE_MAX_SECONDS for p in paces)


def test_failing_search_is_not_hot_retried(caplog):
    # Regression (non-rate-limit failures hot-retry every 30s): a
    # persistent failure — deterministic JobSpy ValueError, transient
    # OpenRouter outage — used to leave the search due, re-scraping it
    # every idle cycle forever. It must be backed off exponentially,
    # like a rate limit.
    store = SqliteStore(":memory:", now_fn=lambda: 0.0)
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper(ValueError("jobspy exploded"), ValueError("jobspy exploded"))
    judge_wake = asyncio.Event()
    sleeps: list[float] = []
    stops = iter([False, False, True])  # three cycles
    base = 20 * 60
    start = 1_000.0
    # Cycle 2 runs 30s later: the search must NOT be due (no hot retry).
    # Cycle 3 runs past the first backoff window: it fails again.
    times = iter([start, start + 31, start + base + 1_000])

    with caplog.at_level("ERROR"):
        asyncio.run(
            run(
                _config(),
                store,
                scraper,
                judge_wake,
                should_stop=lambda: next(stops),
                now_fn=lambda: next(times),
                sleep_fn=_recording_sleep(sleeps),
            )
        )

    assert "jobspy exploded" in caplog.text
    # No hot retry: only two scrapes happened across three cycles.
    assert len(scraper.calls) == 2
    # Two consecutive failures: one poll window of backoff, then two.
    assert store.get_next_poll_due(start + base + 1_000) == []
    assert search_id in store.get_next_poll_due(start + base + 1_000 + base * 2)


def test_run_paces_scrapes_within_a_burst():
    # A burst of due searches must not hit the boards back-to-back: every
    # scrape is followed by a small random pause (1–3 seconds).
    store = SqliteStore(":memory:", now_fn=lambda: 0.0)
    criteria_id = store.upsert_criteria(CRITERIA)
    a_id = store.add_search(criteria_id, SearchParameters(["linkedin"], "go", "Cairo"))
    b_id = store.add_search(
        criteria_id, SearchParameters(["linkedin"], "golang", "Cairo")
    )
    store.mark_polled(a_id)
    store.mark_polled(b_id)
    scraper = PerSearchScraper({"go": [], "golang": []})
    judge_wake = asyncio.Event()
    sleeps: list[float] = []
    stops = iter([True])  # stop after the first cycle

    asyncio.run(
        run(
            _config(),
            store,
            scraper,
            judge_wake,
            should_stop=lambda: next(stops),
            now_fn=lambda: 1_000.0,
            sleep_fn=_recording_sleep(sleeps),
        )
    )

    assert len(scraper.calls) == 2  # both due searches scraped, in one cycle
    # One pacing sleep per scrape, each inside the paced window.
    assert len(sleeps) == 2
    assert all(_PACE_MIN_SECONDS <= p <= _PACE_MAX_SECONDS for p in sleeps)
    assert _IDLE_SLEEP_SECONDS not in sleeps  # stopped before the idle sleep


def _dated_posting(job_id: str, days_ago: int) -> JobPosting:
    """A posting whose ``date_posted`` is ``days_ago`` days before today."""
    posted = (datetime.date.today() - datetime.timedelta(days=days_ago)).isoformat()
    return JobPosting(
        board="linkedin",
        board_job_id=job_id,
        title="Backend Engineer",
        company="Acme",
        job_url=f"https://jobs.example/{job_id}",
        company_url="https://acme.example",
        description="Go backend role",
        date_posted=posted,
    )


def test_old_postings_are_filtered_out(caplog):
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    fresh = _dated_posting("j-fresh", 1)
    old = _dated_posting("j-old", 10)
    undated = _posting("j-undated")  # no date on the board: must survive
    scraper = StubScraper([fresh, old, undated])
    llm = StubJudge((True, "matches"), (True, "matches"))
    notifier = StubNotifier()

    with caplog.at_level("INFO"):
        _poll(store, scraper, llm, notifier, search_id)

    assert "filtered out 1 old postings" in caplog.text
    # The stale posting never reaches the judge or the user; the fresh and
    # the undated ones do, in scrape order.
    assert notifier.sent == [format_notification(fresh), format_notification(undated)]
    assert store.pending_jobs(search_id) == []


def test_age_window_boundary_is_inclusive():
    # A posting dated exactly the window old survives; one day past it
    # does not — and the window itself is settable per call.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    edge = _dated_posting("j-edge", 1)
    stale = _dated_posting("j-stale", 2)
    scraper = StubScraper([edge, stale])
    llm = StubJudge((True, "matches"))
    notifier = StubNotifier()

    asyncio.run(poll_one(store, scraper, search_id, max_posting_age_days=1))
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))

    assert notifier.sent == [format_notification(edge)]


def test_unparseable_date_posting_is_kept():
    # Boards without exact dates (e.g. Indeed intervals) stringify to
    # something unparseable; a formatting quirk must never lose a real job.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    weird = JobPosting(
        board="indeed",
        board_job_id="j-weird",
        title="Backend Engineer",
        company="Acme",
        job_url="https://jobs.example/w",
        company_url="https://acme.example",
        description="Go backend role",
        date_posted="30+ days ago",
    )
    scraper = StubScraper([weird])
    llm = StubJudge((True, "matches"))
    notifier = StubNotifier()

    _poll(store, scraper, llm, notifier, search_id)

    assert notifier.sent == [format_notification(weird)]


def test_run_forwards_configured_age_window(caplog):
    # The window comes from config: with a 1-day window a 2-day-old
    # posting must be filtered before it ever reaches the judge queue.
    # Asserting the filter log (not just the empty queue) pins that the
    # *configured* window ran — the default 3-day one would keep it.
    store = SqliteStore(":memory:", now_fn=lambda: 0.0)
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_dated_posting("j-1", 2)])
    cfg = Config(
        telegram_bot_token="t",
        openrouter_api_key="k",
        poll_min_minutes=20,
        poll_max_minutes=45,
        max_posting_age_days=1,
    )
    judge_wake = asyncio.Event()
    sleeps: list[float] = []

    with caplog.at_level("INFO"):
        asyncio.run(
            run(
                cfg,
                store,
                scraper,
                judge_wake,
                should_stop=lambda: True,
                now_fn=lambda: 1_000.0,
                sleep_fn=_recording_sleep(sleeps),
            )
        )

    assert "filtered out 1 old postings" in caplog.text
    assert store.pending_jobs(search_id) == []
    assert judge_wake.is_set() is False  # nothing inserted: judge stays asleep


def test_judge_failure_for_one_search_does_not_kill_the_batch(caplog):
    # One search's judge failure must not stop the others: the failing
    # posting is logged and skipped (stays pending), while another search's
    # healthy posting is judged and notified in the same pass.
    store = SqliteStore(":memory:", now_fn=lambda: 0.0)
    go_id = _seed_search(store)  # criteria "go roles in Egypt"
    java_criteria_id = store.upsert_criteria("java roles")
    java_id = store.add_search(
        java_criteria_id,
        SearchParameters(["linkedin"], "java", "Alexandria"),
    )
    # Both searches have already been seeded by an earlier poll.
    store.mark_polled(go_id)
    store.mark_polled(java_id)
    go_posting = _posting(description="go role desc")
    java_posting = JobPosting(
        board="linkedin",
        board_job_id="j-9",
        title="Java Engineer",
        company="Beta",
        job_url="https://jobs.example/9",
        company_url="https://beta.example",
        description="java role desc",
    )
    asyncio.run(
        poll_one(store, PerSearchScraper({"go": [go_posting]}), go_id)
    )
    asyncio.run(
        poll_one(
            store,
            PerSearchScraper({"java": [java_posting]}),
            java_id,
        )
    )
    # The judge raises LLMResponseError for the go posting but passes the
    # java posting through — proving one search's LLM failure neither
    # crashes the batch nor blocks the other search.
    llm = FlakyJudge(bad_description="go role desc")
    notifier = StubNotifier()

    with caplog.at_level("WARNING"):
        asyncio.run(judge_pending(store, llm, [go_id, java_id]))
        asyncio.run(notify_pending(store, notifier, [go_id, java_id]))

    # The failing posting's judge error was logged (with its posting and
    # search ids) and skipped — not raised, and no other search affected.
    assert go_id in caplog.text
    assert "j-1" in caplog.text  # the go posting's board_job_id
    assert "LLMResponseError" in caplog.text
    # Both searches were judged; only the healthy one notified.
    assert len(llm.calls) == 2
    assert notifier.sent == [format_notification(java_posting)]
    # The failing posting remains pending, awaiting a healthy re-judge.
    assert [j.board_job_id for j in store.pending_jobs(go_id)] == ["j-1"]


def test_keyword_edit_drives_next_scrape_without_renotifying():
    # Regression for /set-job-search-keywords: the edit used to be stored
    # where nothing reads it — a silent no-op. It must land on the
    # persisted params (so the next poll scrapes with the edited term)
    # while the dedup history survives: dedup keys on
    # (board, board_job_id), so a seen posting is never re-judged or
    # re-notified just because its search's keywords changed.
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)  # search_term "go"
    first = StubScraper([_posting("j-1")])
    asyncio.run(poll_one(store, first, search_id))  # seed poll
    assert first.calls[0].search_term == "go"  # pre-edit scrape

    asyncio.run(update_keywords(store, search_id, "golang cairo remote"))

    # j-1 is re-surfaced (already seen) and j-2 is brand new: only j-2
    # may be judged and notified, and the scrape must use the new term.
    second = StubScraper([_posting("j-1"), _posting("j-2")])
    llm = StubJudge((True, "matches"))
    notifier = StubNotifier()
    asyncio.run(poll_one(store, second, search_id))
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))

    assert second.calls[0].search_term == "golang cairo remote"  # the edit applied
    assert llm.calls == [("Go backend role", CRITERIA)]  # j-2 only: j-1 skipped
    assert notifier.sent == [format_notification(_posting("j-2"))]
    assert store.is_seen(search_id, "linkedin", "j-1") is True
    assert store.is_seen(search_id, "linkedin", "j-2") is True


def test_bot_send_error_does_not_kill_the_loop():
    # The notification send failed, but the loop lives on: the posting was
    # judged as suitable, and a failed send leaves it awaiting notification
    # (still pending), so it is retried rather than hot-crashing. The
    # posting is never re-judged: it is already JUDGED, just un-notified.
    store = SqliteStore(":memory:", now_fn=lambda: 0.0)
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_posting()])
    llm = StubJudge((True, "matches"))
    notifier = ExplodingNotifier(RuntimeError("telegram is down"))

    asyncio.run(poll_one(store, scraper, search_id))
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))

    # The send raised, but judge+notify survived: the posting is suitable,
    # seen, and still awaiting notification (not re-judged, not lost).
    assert len(llm.calls) == 1
    assert store.is_seen(search_id, "linkedin", "j-1") is True
    assert [j.board_job_id for j in store.pending_notifications(search_id)] == ["j-1"]
    assert store.pending_jobs(search_id) == []


def test_poll_one_persists_judge_reason(caplog):
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_posting()])
    llm = StubJudge((False, "wrong stack"))
    notifier = StubNotifier()
    with caplog.at_level("INFO"):
        _poll(store, scraper, llm, notifier, search_id)
    row = store.list_jobs(10, 0)[0]
    assert row.decision_reason == "wrong stack"
    assert row.decision == "NOT_SUITABLE"


def test_poll_one_logs_scrape_and_judge(caplog):
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_posting("j-1"), _posting("j-2")])
    llm = StubJudge((True, "matches"), (False, "no"))
    notifier = StubNotifier()
    with caplog.at_level("INFO"):
        _poll(store, scraper, llm, notifier, search_id)
    assert "returned 2 postings" in caplog.text
    assert "inserted 2 new postings" in caplog.text


def test_seed_poll_stores_title_and_link():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = StubScraper([_posting()])
    asyncio.run(poll_one(store, scraper, search_id))
    row = store.list_jobs(10, 0)[0]
    assert row.title == "Backend Engineer"
    assert row.job_url == "https://jobs.example/1"
    assert row.decision == "UNKNOWN"


def test_poll_one_persists_location_date_and_remote():
    store = SqliteStore(":memory:")
    sid = _seed_search(store)
    store.mark_polled(sid)  # skip the seed path; go straight to judging
    posted = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    posting = JobPosting(
        board="linkedin",
        board_job_id="j-1",
        title="Backend Engineer",
        company="Acme",
        job_url="https://jobs.example/1",
        company_url="https://acme.example",
        description="Go backend role",
        location="Cairo, Egypt",
        date_posted=posted,
        is_remote=True,
    )
    scraper = StubScraper([posting])
    llm = StubJudge((True, "matches"))
    notifier = StubNotifier()
    _poll(store, scraper, llm, notifier, sid)
    row = store.list_jobs(10, 0)[0]
    assert row.location == "Cairo, Egypt"
    assert row.date_posted == posted
    assert row.is_remote is True
