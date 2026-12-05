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
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict
from typing import Any

from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.store import Search, Store, SuitabilityState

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
    search_id TEXT NOT NULL REFERENCES searches (id),
    board TEXT NOT NULL,
    board_job_id TEXT NOT NULL,
    suitability TEXT NOT NULL DEFAULT 'UNKNOWN',
    PRIMARY KEY (search_id, board, board_job_id)
);
"""


class SqliteStore(Store):
    """Store implementation over a single SQLite database file."""

    def __init__(self, db_path: str) -> None:
        """Open or create the database at ``db_path`` and ensure the schema.

        Parent directories are created as needed (``":memory:"`` is passed
        through untouched). Databases written by older schema versions are
        migrated in place (see :meth:`_migrate_polled_once`).
        """
        parent = os.path.dirname(db_path)
        if parent and db_path != ":memory:":
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)
        self._migrate_polled_once()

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
        """Append a search row: enabled, empty keywords, due immediately."""
        search_id = uuid.uuid4().hex
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO searches (id, criteria_id, params_json) VALUES (?, ?, ?)",
                (search_id, criteria_id, json.dumps(asdict(params))),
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

    def mark_seen(self, search_id: str, board: str, board_job_id: str) -> None:
        """Insert the dedup key, keeping any existing row (and its suitability)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO jobs (search_id, board, board_job_id)"
                " VALUES (?, ?, ?)",
                (search_id, board, board_job_id),
            )

    def set_suitability(
        self, search_id: str, board_job_id: str, state: SuitabilityState
    ) -> None:
        """Set ``state`` on every seen ``board_job_id`` row in the search.

        ``set_suitability`` takes no board: one job id may surface on several
        boards within a search, and all of them are judged together. Jobs
        that were never seen are silently skipped.
        """
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE jobs SET suitability = ?"
                " WHERE search_id = ? AND board_job_id = ?",
                (state, search_id, board_job_id),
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
