"""Dedup edge cases: the composite ``(board, board_job_id)`` key.

These tests pin the invariant the whole bot leans on: a posting is
identified by its board *and* its board-local job id, so the same job id
on two boards (or two ids on one board) are two different postings.
Store-level pins prove the key is composite and idempotent; the
scheduler-path pins prove a repoll that re-surfaces an already-seen id
never judges or notifies again.
"""

from __future__ import annotations

import asyncio
import datetime

from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.scheduler import judge_pending, notify_pending, poll_one
from linkedin_job_checker.scraper import JobPosting
from linkedin_job_checker.sqlite_store import SqliteStore

CRITERIA = "go roles in Egypt"


def _seed_search(store: SqliteStore) -> str:
    criteria_id = store.upsert_criteria(CRITERIA)
    return store.add_search(criteria_id, SearchParameters(["linkedin"], "go", "Cairo"))


def _posting(
    job_id: str = "j-1", board: str = "linkedin", description: str = "Go backend role"
) -> JobPosting:
    return JobPosting(
        board=board,
        board_job_id=job_id,
        title="Backend Engineer",
        company="Acme",
        job_url=f"https://jobs.example/{job_id}",
        company_url="https://acme.example",
        description=description,
    )


# --- Store level: the dedup key is the composite (board, board_job_id). ---


def test_seen_key_stays_seen() -> None:
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    assert store.is_seen(search_id, "linkedin", "123") is False
    store.mark_seen(search_id, "linkedin", "123")
    # Once seen, the key is never re-reported as unseen.
    assert store.is_seen(search_id, "linkedin", "123") is True
    assert store.is_seen(search_id, "linkedin", "123") is True


def test_same_board_different_id_is_independently_unseen() -> None:
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_seen(search_id, "linkedin", "123")
    # Same board, different job id: a different posting entirely.
    assert store.is_seen(search_id, "linkedin", "456") is False


def test_same_id_different_board_is_independently_unseen() -> None:
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_seen(search_id, "linkedin", "123")
    # Same job id on another board: a different posting entirely.
    assert store.is_seen(search_id, "bayt", "123") is False


def test_mark_seen_twice_is_idempotent() -> None:
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_seen(search_id, "linkedin", "123")
    store.mark_seen(search_id, "linkedin", "123")  # must not raise
    assert store.is_seen(search_id, "linkedin", "123") is True


# --- Scheduler path: dedup enforced end-to-end through poll_one. ---


class RecordingScraper:
    """Scraper stand-in: hands out one canned result list per call."""

    def __init__(self, *results: list[JobPosting]) -> None:
        self._results = list(results)

    async def __call__(self, params: SearchParameters) -> list[JobPosting]:
        if not self._results:
            return []
        return self._results.pop(0)


class RecordingJudge:
    """LLM stand-in: any call beyond the canned verdicts fails the test."""

    def __init__(self, *verdicts: tuple[bool, str]) -> None:
        self.calls: list[tuple[str, str]] = []
        self._verdicts = list(verdicts)

    async def judge(self, description: str, criteria: str) -> tuple[bool, str]:
        self.calls.append((description, criteria))
        if not self._verdicts:
            raise AssertionError("unexpected judge call")
        return self._verdicts.pop(0)


class RecordingNotifier:
    """Bot stand-in that records every notification it is asked to send."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)


def _poll(
    store: SqliteStore,
    scraper: RecordingScraper,
    llm: RecordingJudge,
    notifier: RecordingNotifier,
    search_id: str,
) -> None:
    asyncio.run(poll_one(store, scraper, search_id))
    asyncio.run(judge_pending(store, llm, [search_id]))
    asyncio.run(notify_pending(store, notifier, [search_id]))


def test_repoll_of_seeded_id_never_judges_or_notifies() -> None:
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    # Three polls, each re-surfacing the same posting.
    scraper = RecordingScraper([_posting()], [_posting()], [_posting()])
    llm = RecordingJudge()  # zero verdicts: any judge call fails the test
    notifier = RecordingNotifier()

    _poll(store, scraper, llm, notifier, search_id)  # first poll seeds
    _poll(store, scraper, llm, notifier, search_id)  # repoll: seen already
    _poll(store, scraper, llm, notifier, search_id)  # repoll again: still seen

    assert llm.calls == []
    assert notifier.sent == []
    assert store.is_seen(search_id, "linkedin", "j-1") is True


def test_judged_posting_is_not_rejudged_or_renotified_on_repoll() -> None:
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)  # the seeding poll already happened
    # Poll 1 judges and notifies j-1; poll 2 re-surfaces the same id.
    scraper = RecordingScraper([_posting()], [_posting()])
    llm = RecordingJudge((True, "matches"))  # one verdict: a second judge fails
    notifier = RecordingNotifier()

    _poll(store, scraper, llm, notifier, search_id)
    assert len(llm.calls) == 1
    assert len(notifier.sent) == 1

    _poll(store, scraper, llm, notifier, search_id)

    # Still exactly one judge call and one notification: the seen id was
    # skipped, not re-judged or re-notified.
    assert llm.calls == [("Go backend role", CRITERIA)]
    assert len(notifier.sent) == 1
    assert store.is_seen(search_id, "linkedin", "j-1") is True


def test_overlapping_searches_notify_the_same_job_once() -> None:
    """Cross-search dedup: two searches surfacing the same posting.

    Overlapping searches (same region, neighboring stacks) re-surface the
    same board job. The posting is judged and notified once — under the
    first search — and every later search skips it, instead of
    re-judging and re-notifying it per search.
    """
    store = SqliteStore(":memory:")
    criteria_id = store.upsert_criteria(CRITERIA)
    go_id = store.add_search(criteria_id, SearchParameters(["linkedin"], "go", "Cairo"))
    golang_id = store.add_search(
        criteria_id, SearchParameters(["linkedin"], "golang", "Cairo")
    )
    store.mark_polled(go_id)  # both searches were seeded by earlier polls
    store.mark_polled(golang_id)
    scraper = RecordingScraper([_posting("j-1")], [_posting("j-1")], [_posting("j-1")])
    llm = RecordingJudge((True, "matches"))  # exactly one verdict allowed
    notifier = RecordingNotifier()

    _poll(store, scraper, llm, notifier, go_id)  # judges + notifies j-1
    assert len(llm.calls) == 1
    assert len(notifier.sent) == 1

    # The overlapping search re-surfaces j-1: seen anywhere already, so it
    # is skipped (no second judge call, no second notification) — and
    # marked seen for this search so later polls skip it locally too.
    _poll(store, scraper, llm, notifier, golang_id)
    _poll(store, scraper, llm, notifier, golang_id)

    assert len(llm.calls) == 1
    assert len(notifier.sent) == 1
    assert store.is_seen(golang_id, "linkedin", "j-1") is True
    assert store.is_seen(go_id, "linkedin", "j-1") is True


def test_same_id_on_a_new_board_is_judged_again() -> None:
    """The composite key end-to-end: same job id, different board."""
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    # The seeding poll saw the job on linkedin only.
    scraper = RecordingScraper(
        [_posting(board="linkedin")],
        [_posting(board="bayt")],
        [_posting(board="bayt")],
    )
    llm = RecordingJudge((True, "matches"))  # exactly one verdict allowed
    notifier = RecordingNotifier()

    _poll(store, scraper, llm, notifier, search_id)  # seeds linkedin j-1
    assert store.is_seen(search_id, "linkedin", "j-1") is True
    assert store.is_seen(search_id, "bayt", "j-1") is False

    _poll(store, scraper, llm, notifier, search_id)  # bayt j-1: unseen, judged
    assert len(llm.calls) == 1
    assert len(notifier.sent) == 1
    assert store.is_seen(search_id, "bayt", "j-1") is True

    # Repoll: the bayt key is now seen, so it is never judged again.
    _poll(store, scraper, llm, notifier, search_id)
    assert len(llm.calls) == 1
    assert len(notifier.sent) == 1


def test_overlap_path_persists_location_date_and_remote() -> None:
    """The cross-search dedup path also records the new audit metadata.

    When an overlapping search re-surfaces a posting already seen under
    another search, it marks the posting seen for itself (title + link)
    without re-judging. That row must carry location/date/remote too, so
    the audit API does not show ``null`` for a posting whose scrape had
    the data.
    """
    store = SqliteStore(":memory:")
    criteria_id = store.upsert_criteria(CRITERIA)
    go_id = store.add_search(criteria_id, SearchParameters(["linkedin"], "go", "Cairo"))
    golang_id = store.add_search(
        criteria_id, SearchParameters(["linkedin"], "golang", "Cairo")
    )
    store.mark_polled(go_id)
    store.mark_polled(golang_id)

    def posting() -> JobPosting:
        posted = (
            datetime.date.today() - datetime.timedelta(days=1)
        ).isoformat()  # inside the default age window
        return JobPosting(
            board="linkedin",
            board_job_id="j-1",
            title="Backend Engineer",
            company="Acme",
            job_url="https://jobs.example/j-1",
            company_url="https://acme.example",
            description="Go backend role",
            location="Cairo, Egypt",
            date_posted=posted,
            is_remote=True,
        )

    scraper = RecordingScraper([posting()], [posting()])
    llm = RecordingJudge((True, "matches"))
    notifier = RecordingNotifier()

    _poll(store, scraper, llm, notifier, go_id)  # judges + notifies j-1
    _poll(store, scraper, llm, notifier, golang_id)  # overlap: skip, mark seen

    # The overlap row (golang search) carries the metadata too.
    rows = store.list_jobs(10, 0)
    overlap_row = next(r for r in rows if r.board_job_id == "j-1")
    assert overlap_row.location == "Cairo, Egypt"
    assert overlap_row.date_posted == (
        datetime.date.today() - datetime.timedelta(days=1)
    ).isoformat()
    assert overlap_row.is_remote is True
