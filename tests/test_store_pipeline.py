"""Tests for the three-stage pipeline's store surface.

The pipeline splits scrape (insert) / judge / notify into separate loops.
The store must be able to (1) tell which inserted postings still need
judging, (2) write a verdict and mark them judged, and (3) tell which
suitable postings still need notifying, then mark them notified — while
preserving the existing seeding and dedup rules.
"""

from __future__ import annotations

from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.sqlite_store import SqliteStore

CRITERIA = "go roles in Egypt"


def _seed_search(store: SqliteStore) -> str:
    criteria_id = store.upsert_criteria(CRITERIA)
    return store.add_search(criteria_id, SearchParameters(["linkedin"], "go", "Cairo"))


def _insert(store: SqliteStore, search_id: str, job_id: str) -> None:
    store.mark_seen(
        search_id,
        "linkedin",
        job_id,
        title=f"Title {job_id}",
        job_url=f"https://jobs.example/{job_id}",
    )


def test_mark_seen_starts_pending():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)

    _insert(store, search_id, "j-1")

    pending = store.pending_jobs(search_id)
    assert [j.board_job_id for j in pending] == ["j-1"]
    # Not yet judged → not available for notification.
    assert store.pending_notifications(search_id) == []


def test_mark_judged_moves_posting_out_of_pending():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)

    _insert(store, search_id, "j-1")
    _insert(store, search_id, "j-2")
    store.mark_judged(search_id, "linkedin", "j-1", "SUITABLE", "matches")

    pending = store.pending_jobs(search_id)
    assert [j.board_job_id for j in pending] == ["j-2"]


def test_suitable_posting_is_pending_notification_after_judge():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)

    _insert(store, search_id, "j-1")
    store.mark_judged(search_id, "linkedin", "j-1", "SUITABLE", "matches")

    assert [j.board_job_id for j in store.pending_notifications(search_id)] == [
        "j-1"
    ]
    assert store.pending_jobs(search_id) == []


def test_not_suitable_posting_is_never_pending_notification():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)

    _insert(store, search_id, "j-1")
    store.mark_judged(search_id, "linkedin", "j-1", "NOT_SUITABLE", "wrong stack")

    assert store.pending_notifications(search_id) == []
    assert store.pending_jobs(search_id) == []


def test_mark_notified_stops_notification_retries():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)

    _insert(store, search_id, "j-1")
    store.mark_judged(search_id, "linkedin", "j-1", "SUITABLE", "matches")
    assert len(store.pending_notifications(search_id)) == 1

    store.mark_notified(search_id, "linkedin", "j-1")
    assert store.pending_notifications(search_id) == []
