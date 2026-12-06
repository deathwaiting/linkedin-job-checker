"""Tests for the SQLite-backed Store implementation."""

import json
import os
import sqlite3
from dataclasses import asdict
from typing import Any

import pytest

from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.sqlite_store import SqliteStore


def _fetch_all(db_path: str, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    """Read rows straight from the database file, outside the Store API."""
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_add_and_list_searches(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("backend roles")
    params = SearchParameters(
        site_name=["linkedin"], search_term="backend go", location="Egypt"
    )
    sid = store.add_search(cid, params)
    assert any(s.id == sid and s.criteria_id == cid for s in store.list_searches())


def test_list_searches_roundtrips_params(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("backend roles")
    params = SearchParameters(
        site_name=["linkedin", "bayt"],
        search_term="backend go",
        location="Egypt",
        is_remote=True,
        results_wanted=20,
        hours_old=48,
    )
    sid = store.add_search(cid, params)
    row = next(s for s in store.list_searches() if s.id == sid)
    assert row.params == params
    assert row.criteria_id == cid
    assert row.enabled is True


def test_register_user_is_single_user(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    assert store.get_active_chat_id() is None
    assert store.register_user(111) is True
    assert store.get_active_chat_id() == 111
    # A second, different chat id is rejected; the first registration wins.
    assert store.register_user(222) is False
    assert store.get_active_chat_id() == 111
    # Re-registering the active user is idempotent.
    assert store.register_user(111) is True


def test_upsert_criteria_is_idempotent_per_text(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    first = store.upsert_criteria("go roles in Egypt")
    again = store.upsert_criteria("go roles in Egypt")
    other = store.upsert_criteria("java roles")
    assert first == again
    assert first != other


def test_is_seen_and_mark_seen_dedup(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Egypt"))
    assert store.is_seen(sid, "linkedin", "j-1") is False
    store.mark_seen(sid, "linkedin", "j-1")
    assert store.is_seen(sid, "linkedin", "j-1") is True
    # Dedup keys on (board, board_job_id): another id or board stays unseen.
    assert store.is_seen(sid, "linkedin", "j-2") is False
    assert store.is_seen(sid, "bayt", "j-1") is False
    # Re-marking is idempotent.
    store.mark_seen(sid, "linkedin", "j-1")
    # A different search has its own dedup table.
    other = store.add_search(cid, SearchParameters(["linkedin"], "java", "Egypt"))
    assert store.is_seen(other, "linkedin", "j-1") is False


def test_is_seen_anywhere_spans_searches(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid_a = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    sid_b = store.add_search(cid, SearchParameters(["linkedin"], "golang", "Cairo"))
    assert store.is_seen_anywhere("linkedin", "j-1") is False
    store.mark_seen(sid_a, "linkedin", "j-1")
    # Per-search dedup stays scoped to its own search...
    assert store.is_seen(sid_b, "linkedin", "j-1") is False
    # ...while cross-search dedup sees the job under any search.
    assert store.is_seen_anywhere("linkedin", "j-1") is True
    # The composite key applies here too: another board or id stays unseen.
    assert store.is_seen_anywhere("bayt", "j-1") is False
    assert store.is_seen_anywhere("linkedin", "j-2") is False


def test_cancel_search_disables(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"), now_fn=lambda: 1000.0)
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Egypt"))
    assert sid in store.get_next_poll_due(now=1000.0 + 600.0)
    store.cancel_search(sid)
    row = next(s for s in store.list_searches() if s.id == sid)
    assert row.enabled is False
    assert sid not in store.get_next_poll_due(now=1000.0 + 600.0)


def test_get_next_poll_due_and_touch_search(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"), now_fn=lambda: 0.0)
    cid = store.upsert_criteria("go roles")
    sid_a = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    sid_b = store.add_search(cid, SearchParameters(["bayt"], "java", "Alexandria"))
    # New searches are staggered into [now, now + 600]; both are due by the
    # end of the stagger window.
    assert set(store.get_next_poll_due(now=600.0)) == {sid_a, sid_b}
    store.touch_search(sid_a, next_poll_at=500.0)
    # Now sid_a is bumped back to 500 (still < 600): ordering by due time
    # puts the earlier-due search first; both remain due by 600.
    assert set(store.get_next_poll_due(now=600.0)) == {sid_a, sid_b}
    assert store.get_next_poll_due(now=600.0)[0] in {sid_a, sid_b}
    # A disabled search is never due, whatever its schedule says.
    store.cancel_search(sid_b)
    assert store.get_next_poll_due(now=600.0) == [sid_a]


def test_update_search_keywords_persists(tmp_path):
    db = str(tmp_path / "t.db")
    store = SqliteStore(db)
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.update_search_keywords(sid, {"search_term": "golang", "hours_old": 24})
    rows = _fetch_all(db, "SELECT keywords_json FROM searches WHERE id = ?", (sid,))
    assert len(rows) == 1
    assert json.loads(rows[0][0]) == {"search_term": "golang", "hours_old": 24}


def test_update_search_params_overrides_in_place(tmp_path):
    db = str(tmp_path / "params.db")
    store = SqliteStore(db)
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(
        cid, SearchParameters(["linkedin"], "go", "Cairo", hours_old=12)
    )
    store.mark_seen(sid, "linkedin", "j-1")
    store.mark_polled(sid)
    store.touch_search(sid, next_poll_at=500.0)

    store.update_search_params(
        sid, SearchParameters(["linkedin"], "golang", "Riyadh", is_remote=True)
    )

    row = next(s for s in store.list_searches() if s.id == sid)
    assert row.params.search_term == "golang"
    assert row.params.location == "Riyadh"
    assert row.params.is_remote is True
    # Only the params changed: id, criteria, enabled state, schedule, and
    # poll/dedup history all survive the edit untouched.
    assert row.criteria_id == cid
    assert row.enabled is True
    assert store.get_next_poll_due(now=100.0) == []  # schedule kept (500 > 100)
    assert store.get_next_poll_due(now=500.0) == [sid]
    assert store.has_polled(sid) is True
    assert store.is_seen(sid, "linkedin", "j-1") is True
    assert store.is_seen(sid, "linkedin", "j-2") is False


def test_update_search_params_unknown_id_is_no_op(tmp_path):
    store = SqliteStore(str(tmp_path / "noop.db"))
    # Mirrors mark_polled/cancel_search: unknown ids never raise.
    store.update_search_params("missing", SearchParameters(["linkedin"], "x", "y"))
    assert store.list_searches() == []


def test_set_suitability_updates_seen_jobs(tmp_path):
    db = str(tmp_path / "t.db")
    store = SqliteStore(db)
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin", "bayt"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")
    store.mark_seen(sid, "bayt", "j-1")
    # set_suitability has no board argument: it judges the board_job_id
    # wherever it was seen within the search.
    store.set_suitability(sid, "j-1", "SUITABLE")
    rows = _fetch_all(
        db,
        "SELECT board, suitability FROM jobs WHERE search_id = ? AND board_job_id = ?",
        (sid, "j-1"),
    )
    assert dict(rows) == {"linkedin": "SUITABLE", "bayt": "SUITABLE"}
    # Judging a job that was never seen is a silent no-op.
    store.set_suitability(sid, "j-404", "NOT_SUITABLE")


def test_add_search_rejects_unknown_criteria(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    with pytest.raises(sqlite3.IntegrityError):
        store.add_search("missing", SearchParameters(["linkedin"], "go", "Cairo"))


def test_opens_in_memory_database():
    store = SqliteStore(":memory:")
    assert store.register_user(1) is True
    assert store.get_active_chat_id() == 1


def test_creates_parent_directories(tmp_path):
    db = str(tmp_path / "nested" / "jobs.db")
    store = SqliteStore(db)
    cid = store.upsert_criteria("go roles")
    store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    assert os.path.isfile(db)


def test_get_criteria_text_roundtrip():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    assert store.get_criteria_text(cid) == "go roles"
    with pytest.raises(KeyError):
        store.get_criteria_text("missing")


def test_has_polled_and_mark_polled():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    assert store.has_polled(sid) is False
    store.mark_polled(sid)
    assert store.has_polled(sid) is True
    # Idempotent: re-marking a polled search changes nothing.
    store.mark_polled(sid)
    assert store.has_polled(sid) is True


def test_mark_polled_on_unknown_search_is_no_op():
    store = SqliteStore(":memory:")
    store.mark_polled("missing")  # must not raise
    assert store.has_polled("missing") is False


def test_polled_once_column_migrates_for_older_databases(tmp_path):
    # A database written by the previous schema (no polled_once column)
    # must be migrated in place when opened.
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE criteria (
            id TEXT PRIMARY KEY, text TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE searches (
            id TEXT PRIMARY KEY,
            criteria_id TEXT NOT NULL REFERENCES criteria (id),
            params_json TEXT NOT NULL,
            keywords_json TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            next_poll_at REAL NOT NULL DEFAULT 0.0
        );
        """
    )
    conn.execute(
        "INSERT INTO criteria (id, text, created_at) VALUES ('c1', 'go roles', 0)"
    )
    conn.execute(
        "INSERT INTO searches (id, criteria_id, params_json) VALUES ('s1', 'c1', ?)",
        (json.dumps(asdict(SearchParameters(["linkedin"], "go", "Cairo"))),),
    )
    conn.commit()
    conn.close()

    store = SqliteStore(db)
    assert store.has_polled("s1") is False
    store.mark_polled("s1")
    assert store.has_polled("s1") is True


def test_jobs_table_stores_title_link_and_decision_reason(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1", title="Backend", job_url="https://ex/1")
    store.set_suitability(sid, "j-1", "SUITABLE", reason="strong match")
    row = store.list_jobs(10, 0)[0]
    assert row.title == "Backend"
    assert row.job_url == "https://ex/1"
    assert row.decision == "SUITABLE"
    assert row.decision_reason == "strong match"
    assert isinstance(row.id, int) and not isinstance(row.id, bool)


def test_list_jobs_orders_newest_first(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")
    store.mark_seen(sid, "linkedin", "j-2")
    rows = store.list_jobs(10, 0)
    assert [r.board_job_id for r in rows] == ["j-2", "j-1"]


def test_list_jobs_paginates(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    for i in range(5):
        store.mark_seen(sid, "linkedin", f"j-{i}")
    assert len(store.list_jobs(2, 0)) == 2
    assert len(store.list_jobs(2, 4)) == 1


def test_unjudged_posting_is_unknown_with_none_reason(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")
    row = store.list_jobs(10, 0)[0]
    assert row.decision == "UNKNOWN"
    assert row.decision_reason is None


def test_add_search_staggers_first_poll(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"), now_fn=lambda: 1_000.0)
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    # not due immediately; due within the stagger window
    assert store.get_next_poll_due(1_000.0) == []
    assert sid in store.get_next_poll_due(1_000.0 + 600.0)


def test_restagger_due_spreads_past_due_searches(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"), now_fn=lambda: 1_000.0)
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.touch_search(sid, 0.0)  # simulate an old row that is past-due
    store.restagger_due(1_000.0)
    assert store.get_next_poll_due(1_000.0) == []
    assert sid in store.get_next_poll_due(1_000.0 + 600.0)


def test_jobs_table_stores_location_date_and_remote(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(
        sid, "linkedin", "j-1",
        title="Backend", job_url="https://ex/1",
        location="Cairo, Egypt", date_posted="2026-12-01", is_remote=True,
    )
    row = store.list_jobs(10, 0)[0]
    assert row.location == "Cairo, Egypt"
    assert row.date_posted == "2026-12-01"
    assert row.is_remote is True


def test_jobs_table_defaults_new_fields_when_absent(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")
    row = store.list_jobs(10, 0)[0]
    assert row.location == ""
    assert row.date_posted == ""
    assert row.is_remote is None


def test_jobs_table_migrates_new_columns(tmp_path):
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE criteria (
            id TEXT PRIMARY KEY, text TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE searches (
            id TEXT PRIMARY KEY,
            criteria_id TEXT NOT NULL REFERENCES criteria (id),
            params_json TEXT NOT NULL,
            keywords_json TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            next_poll_at REAL NOT NULL DEFAULT 0.0,
            polled_once INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE jobs (
            id INTEGER NOT NULL,
            search_id TEXT NOT NULL REFERENCES searches (id),
            board TEXT NOT NULL,
            board_job_id TEXT NOT NULL,
            suitability TEXT NOT NULL DEFAULT 'UNKNOWN',
            title TEXT NOT NULL DEFAULT '',
            job_url TEXT NOT NULL DEFAULT '',
            decision_reason TEXT,
            PRIMARY KEY (search_id, board, board_job_id)
        );
        """
    )
    conn.execute("INSERT INTO criteria (id, text, created_at) VALUES ('c1', 'go', 0)")
    conn.execute(
        "INSERT INTO searches (id, criteria_id, params_json) VALUES ('s1', 'c1', ?)",
        (json.dumps(asdict(SearchParameters(["linkedin"], "go", "Cairo"))),),
    )
    conn.execute(
        "INSERT INTO jobs (id, search_id, board, board_job_id, title, job_url)"
        " VALUES (1, 's1', 'linkedin', 'j-1', 'Backend', 'https://ex/1')"
    )
    conn.commit()
    conn.close()

    store = SqliteStore(db)
    row = store.list_jobs(10, 0)[0]
    assert row.title == "Backend"
    assert row.location == ""
    assert row.date_posted == ""
    assert row.is_remote is None
