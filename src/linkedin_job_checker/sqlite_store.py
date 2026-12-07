"""SQLite-backed :class:`~linkedin_job_checker.store.Store` implementation.

Stdlib-only (``sqlite3``, no ORM). The bot is async but every store call
arrives through ``asyncio.to_thread`` from arbitrary worker threads, so
one connection is held for the lifetime of the store behind a lock:
``check_same_thread=False`` plus :attr:`SqliteStore._lock` serializes all
access. ``":memory:"`` opens an in-memory database that lives exactly as
long as this instance.
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.store import JobRecord, Search, Store, SuitabilityState
from linkedin_job_checker.tsid import new_tsid


def _job_record(row: sqlite3.Row) -> JobRecord:
    """Map one ``jobs`` row onto a :class:`JobRecord`."""
    return JobRecord(
        id=int(row["id"]),
        board=str(row["board"]),
        board_job_id=str(row["board_job_id"]),
        title=str(row["title"]),
        company=str(row["company"]),
        company_url=str(row["company_url"]),
        job_url=str(row["job_url"]),
        description=str(row["description"]),
        decision=row["suitability"],
        decision_reason=(
            None if row["decision_reason"] is None else str(row["decision_reason"])
        ),
        location=str(row["location"]),
        date_posted=str(row["date_posted"]),
        is_remote=(None if row["is_remote"] is None else bool(row["is_remote"])),
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    chat_id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS criteria (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS searches (
    id TEXT PRIMARY KEY,
    criteria_id TEXT NOT NULL REFERENCES criteria (id),
    params_json TEXT NOT NULL,
    keywords_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    next_poll_at REAL NOT NULL DEFAULT 0.0,
    polled_once INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER NOT NULL,
    search_id TEXT NOT NULL REFERENCES searches (id),
    board TEXT NOT NULL,
    board_job_id TEXT NOT NULL,
    suitability TEXT NOT NULL DEFAULT 'UNKNOWN',
    title TEXT NOT NULL DEFAULT '',
    company TEXT NOT NULL DEFAULT '',
    company_url TEXT NOT NULL DEFAULT '',
    job_url TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    decision_reason TEXT,
    location TEXT NOT NULL DEFAULT '',
    date_posted TEXT NOT NULL DEFAULT '',
    is_remote INTEGER,
    judge_state TEXT NOT NULL DEFAULT 'PENDING',
    PRIMARY KEY (search_id, board, board_job_id)
);
"""


class SqliteStore(Store):
    """Store implementation over a single SQLite database file."""

    def __init__(
        self,
        db_path: str,
        *,
        stagger_seconds: int = 600,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        """Open or create the database at ``db_path`` and ensure the schema.

        Parent directories are created as needed (``":memory:"`` is passed
        through untouched). Databases written by older schema versions are
        migrated in place (see :meth:`_migrate_polled_once`). ``stagger_seconds``
        and ``now_fn`` scope the first-poll stagger so tests can freeze time;
        ``now_fn`` returns epoch seconds.
        """
        parent = os.path.dirname(db_path)
        if parent and db_path != ":memory:":
            os.makedirs(parent, exist_ok=True)
        self._stagger_seconds = stagger_seconds
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)
        self._migrate_polled_once()
        self._migrate_job_fields()
        self._migrate_judge_state()

    def _migrate_polled_once(self) -> None:
        """Add the ``polled_once`` column to pre-existing databases.

        ``CREATE TABLE IF NOT EXISTS`` never touches a table that already
        exists, so a database written before the column existed needs an
        explicit ``ALTER TABLE``.
        """
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(searches)")
        }
        if "polled_once" not in columns:
            with self._conn:
                self._conn.execute(
                    "ALTER TABLE searches"
                    " ADD COLUMN polled_once INTEGER NOT NULL DEFAULT 0"
                )

    def _migrate_job_fields(self) -> None:
        """Add the location/date_posted/is_remote columns to older databases.

        ``CREATE TABLE IF NOT EXISTS`` never touches an existing ``jobs``
        table, so a database written before these columns existed needs an
        explicit ``ALTER TABLE`` for each missing one.
        """
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(jobs)")
        }
        additions = [
            ("location", "TEXT NOT NULL DEFAULT ''"),
            ("date_posted", "TEXT NOT NULL DEFAULT ''"),
            ("is_remote", "INTEGER"),
            ("company", "TEXT NOT NULL DEFAULT ''"),
            ("company_url", "TEXT NOT NULL DEFAULT ''"),
            ("description", "TEXT NOT NULL DEFAULT ''"),
        ]
        with self._conn:
            for name, ddl in additions:
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {ddl}")

    def _migrate_judge_state(self) -> None:
        """Add the ``judge_state`` column and backfill existing rows.

        Rows written before the three-stage pipeline split carry no state.
        Their ``suitability`` is the best signal available: anything not
        ``UNKNOWN`` was clearly judged, and a ``SUITABLE`` that was judged
        in-process must have been notified too, so backfill those to
        ``NOTIFIED``; ``NOT_SUITABLE`` to ``JUDGED``; everything else
        (``UNKNOWN``) to ``PENDING`` so the judge loop picks it up.
        """
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(jobs)")
        }
        if "judge_state" not in columns:
            with self._conn:
                self._conn.execute(
                    "ALTER TABLE jobs ADD COLUMN judge_state TEXT NOT NULL"
                    " DEFAULT 'PENDING'"
                )
                self._conn.execute(
                    "UPDATE jobs SET judge_state = 'JUDGED'"
                    " WHERE suitability = 'NOT_SUITABLE'"
                )
                self._conn.execute(
                    "UPDATE jobs SET judge_state = 'NOTIFIED'"
                    " WHERE suitability = 'SUITABLE'"
                )

    def register_user(self, chat_id: int) -> bool:
        """Register the first chat id; later, different ids are rejected."""
        with self._lock, self._conn:
            row = self._conn.execute("SELECT chat_id FROM users LIMIT 1").fetchone()
            if row is None:
                self._conn.execute("INSERT INTO users (chat_id) VALUES (?)", (chat_id,))
                return True
            return bool(row["chat_id"] == chat_id)

    def get_active_chat_id(self) -> int | None:
        """Return the single registered chat id, or ``None``."""
        with self._lock:
            row = self._conn.execute("SELECT chat_id FROM users LIMIT 1").fetchone()
        return None if row is None else int(row["chat_id"])

    def upsert_criteria(self, text: str) -> str:
        """Insert ``text`` (or touch it), returning its stable criteria id."""
        criteria_id = uuid.uuid4().hex
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT id FROM criteria WHERE text = ?", (text,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO criteria (id, text, created_at) VALUES (?, ?, ?)",
                    (criteria_id, text, time.time()),
                )
            else:
                criteria_id = str(row["id"])
                self._conn.execute(
                    "UPDATE criteria SET created_at = ? WHERE id = ?",
                    (time.time(), criteria_id),
                )
        return criteria_id

    def get_criteria_text(self, criteria_id: str) -> str:
        """Return the text stored under ``criteria_id``.

        Raises:
            KeyError: no criteria row exists under ``criteria_id``.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT text FROM criteria WHERE id = ?", (criteria_id,)
            ).fetchone()
        if row is None:
            raise KeyError(criteria_id)
        return str(row["text"])

    def add_search(self, criteria_id: str, params: SearchParameters) -> str:
        """Append a search row, staggered by a random ``[0, stagger]`` delay.

        The stagger spreads a batch of new searches out so their first polls
        do not hit the boards back-to-back (the likely trigger for LinkedIn
        rate limits).
        """
        search_id = uuid.uuid4().hex
        first_poll_at = self._now_fn() + random.uniform(0, self._stagger_seconds)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO searches (id, criteria_id, params_json, next_poll_at)"
                " VALUES (?, ?, ?, ?)",
                (search_id, criteria_id, json.dumps(asdict(params)), first_poll_at),
            )
        return search_id

    def list_searches(self) -> list[Search]:
        """Return every search with its params rehydrated from ``params_json``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, criteria_id, params_json, enabled FROM searches"
            ).fetchall()
        return [
            Search(
                id=str(row["id"]),
                criteria_id=str(row["criteria_id"]),
                params=SearchParameters(**json.loads(row["params_json"])),
                enabled=bool(row["enabled"]),
            )
            for row in rows
        ]

    def update_search_keywords(self, search_id: str, keywords: dict[str, Any]) -> None:
        """Record the keyword overrides on the search row.

        Introspection only: what scraping reads is the row's
        ``params_json``, overwritten via :meth:`update_search_params`.
        """
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE searches SET keywords_json = ? WHERE id = ?",
                (json.dumps(keywords), search_id),
            )

    def update_search_params(self, search_id: str, params: SearchParameters) -> None:
        """Overwrite the search row's params; every other column stays.

        Only ``params_json`` is written — id, criteria, keywords record,
        enabled state, schedule, and dedup history are untouched — so
        the next poll scrapes with the new parameters while everything
        already seen stays seen.
        """
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE searches SET params_json = ? WHERE id = ?",
                (json.dumps(asdict(params)), search_id),
            )

    def cancel_search(self, search_id: str) -> None:
        """Disable ``search_id``; the row and its dedup history are kept."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE searches SET enabled = 0 WHERE id = ?", (search_id,)
            )

    def is_seen(self, search_id: str, board: str, board_job_id: str) -> bool:
        """Whether this ``(board, board_job_id)`` is in the search's dedup table."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM jobs"
                " WHERE search_id = ? AND board = ? AND board_job_id = ?",
                (search_id, board, board_job_id),
            ).fetchone()
        return row is not None

    def is_seen_anywhere(self, board: str, board_job_id: str) -> bool:
        """Whether ``(board, board_job_id)`` is in *any* search's dedup table.

        The composite key still applies: the same id on another board, or
        another id on the same board, is a different posting and stays
        unseen.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM jobs WHERE board = ? AND board_job_id = ?",
                (board, board_job_id),
            ).fetchone()
        return row is not None

    def mark_seen(
        self,
        search_id: str,
        board: str,
        board_job_id: str,
        *,
        title: str = "",
        company: str = "",
        company_url: str = "",
        job_url: str = "",
        description: str = "",
        location: str = "",
        date_posted: str = "",
        is_remote: bool | None = None,
    ) -> None:
        """Insert the dedup key, keeping any existing row (and its suitability).

        ``title``/``company``/``company_url``/``job_url``/``description``/
        ``location``/``date_posted``/``is_remote`` are stored only on
        insert, so re-marking an already-seen posting never clobbers a
        judged decision's data.
        """
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO jobs"
                " (id, search_id, board, board_job_id, title, company, company_url,"
                " job_url, description, location, date_posted, is_remote)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_tsid(),
                    search_id,
                    board,
                    board_job_id,
                    title,
                    company,
                    company_url,
                    job_url,
                    description,
                    location,
                    date_posted,
                    None if is_remote is None else int(is_remote),
                ),
            )

    def set_suitability(
        self,
        search_id: str,
        board_job_id: str,
        state: SuitabilityState,
        reason: str | None = None,
    ) -> None:
        """Set ``state`` (and ``reason``) on every seen ``board_job_id`` row.

        ``set_suitability`` takes no board: one job id may surface on several
        boards within a search, and all of them are judged together. Jobs
        that were never seen are silently skipped.
        """
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE jobs SET suitability = ?, decision_reason = ?"
                " WHERE search_id = ? AND board_job_id = ?",
                (state, reason, search_id, board_job_id),
            )

    def list_jobs(self, limit: int, offset: int) -> list[JobRecord]:
        """Return job rows ordered by TSID ``id`` descending, paginated."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, board, board_job_id, title, company, company_url,"
                " job_url, description, suitability, decision_reason, location,"
                " date_posted, is_remote"
                " FROM jobs ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [_job_record(row) for row in rows]

    def count_jobs(self) -> int:
        """Return the total number of job rows."""
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()
        return int(row[0])

    def restagger_due(self, now: float) -> None:
        """Re-jitter enabled, past-due searches by a fresh stagger delay.

        The first poll of a batch of searches (created against an older
        schema where ``next_poll_at`` defaulted to 0, or left due across a
        restart) would otherwise all fire at once; re-spreading them avoids
        a startup scrape burst.
        """
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id FROM searches WHERE enabled = 1 AND next_poll_at <= ?",
                (now,),
            ).fetchall()
            for row in rows:
                next_at = now + random.uniform(0, self._stagger_seconds)
                self._conn.execute(
                    "UPDATE searches SET next_poll_at = ? WHERE id = ?",
                    (next_at, row["id"]),
                )

    def get_next_poll_due(self, now: float) -> list[str]:
        """Return ids of enabled searches with ``next_poll_at <= now``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM searches"
                " WHERE enabled = 1 AND next_poll_at <= ?"
                " ORDER BY next_poll_at, id",
                (now,),
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def touch_search(self, search_id: str, next_poll_at: float) -> None:
        """Reschedule ``search_id``'s next poll."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE searches SET next_poll_at = ? WHERE id = ?",
                (next_poll_at, search_id),
            )

    def has_polled(self, search_id: str) -> bool:
        """Whether the search completed a poll at least once."""
        with self._lock:
            row = self._conn.execute(
                "SELECT polled_once FROM searches WHERE id = ?", (search_id,)
            ).fetchone()
        return bool(row is not None and row["polled_once"])

    def mark_polled(self, search_id: str) -> None:
        """Record a completed poll; unknown ids are a silent no-op."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE searches SET polled_once = 1 WHERE id = ?", (search_id,)
            )

    def pending_jobs(self, search_id: str) -> list[JobRecord]:
        """Return ``search_id``'s postings still awaiting judgement."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, board, board_job_id, title, company, company_url,"
                " job_url, description, suitability, decision_reason, location,"
                " date_posted, is_remote"
                " FROM jobs WHERE search_id = ? AND judge_state = 'PENDING'"
                " ORDER BY id",
                (search_id,),
            ).fetchall()
        return [_job_record(row) for row in rows]

    def pending_notifications(self, search_id: str) -> list[JobRecord]:
        """Return ``search_id``'s suitable postings not yet notified."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, board, board_job_id, title, company, company_url,"
                " job_url, description, suitability, decision_reason, location,"
                " date_posted, is_remote"
                " FROM jobs WHERE search_id = ? AND suitability = 'SUITABLE'"
                " AND judge_state = 'JUDGED'"
                " ORDER BY id",
                (search_id,),
            ).fetchall()
        return [_job_record(row) for row in rows]

    def mark_judged(
        self,
        search_id: str,
        board: str,
        board_job_id: str,
        state: SuitabilityState,
        reason: str | None = None,
    ) -> None:
        """Write a verdict and move ``(board, board_job_id)`` to ``JUDGED``.

        Scoped to the full ``(search_id, board, board_job_id)`` primary
        key: the same ``board_job_id`` on another board is a different
        posting and is judged independently.
        """
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE jobs SET suitability = ?, decision_reason = ?,"
                " judge_state = 'JUDGED'"
                " WHERE search_id = ? AND board = ? AND board_job_id = ?",
                (state, reason, search_id, board, board_job_id),
            )

    def mark_notified(self, search_id: str, board: str, board_job_id: str) -> None:
        """Move ``(board, board_job_id)`` to ``NOTIFIED`` (the send happened)."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE jobs SET judge_state = 'NOTIFIED'"
                " WHERE search_id = ? AND board = ? AND board_job_id = ?"
                " AND suitability = 'SUITABLE'",
                (search_id, board, board_job_id),
            )
