"""Persistence contract: the :class:`Store` protocol and its data shapes.

Business logic only ever talks to :class:`Store`; the concrete
implementation lives in :mod:`linkedin_job_checker.sqlite_store`. Keeping
the protocol in its own module lets a later Firestore (or other) backend
be swapped in without touching any caller.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from linkedin_job_checker.parameters import SearchParameters

#: Suitability verdicts a seen job can carry (LLM-judged).
SuitabilityState = Literal["UNKNOWN", "SUITABLE", "NOT_SUITABLE"]

#: Pipeline stage of one recorded posting: inserted but unjudged, judged
#: (suitability written) but not notified, or already notified. Kept
#: separate from ``suitability`` so the judge and notify loops can each
#: select exactly the rows they still owe work on.
JudgeState = Literal["PENDING", "JUDGED", "NOTIFIED"]


@dataclass
class Search:
    """One persisted search row, as returned by :meth:`Store.list_searches`."""

    id: str
    criteria_id: str
    params: SearchParameters
    enabled: bool


@dataclass
class JobRecord:
    """One job row for the audit API, ordered by ``id`` descending.

    ``id`` is the TSID integer (see :mod:`linkedin_job_checker.tsid`); the
    API layer converts it to its string form. ``decision_reason`` is the
    judge's reason, or ``None`` for an unjudged posting.
    """

    id: int
    board: str
    board_job_id: str
    title: str
    company: str
    company_url: str
    job_url: str
    description: str
    decision: SuitabilityState
    decision_reason: str | None
    location: str
    date_posted: str
    is_remote: bool | None


class Store(Protocol):
    """Persistence surface for users, criteria, searches, and job state."""

    def register_user(self, chat_id: int) -> bool:
        """Claim this single-user bot for ``chat_id``.

        Returns ``True`` when ``chat_id`` is the active chat id afterwards
        (first registration, or the already-active chat re-registering);
        ``False`` when a different chat id already owns the bot.
        """
        ...

    def get_active_chat_id(self) -> int | None:
        """Return the registered chat id, or ``None`` until one registers."""
        ...

    def upsert_criteria(self, text: str) -> str:
        """Persist criteria ``text``, returning its stable id.

        Idempotent per text: re-submitting identical criteria returns the
        existing criteria id instead of appending a duplicate row.
        """
        ...

    def get_criteria_text(self, criteria_id: str) -> str:
        """Return the stored text for ``criteria_id``.

        Raises:
            KeyError: no criteria row exists under ``criteria_id``.
        """
        ...

    def add_search(self, criteria_id: str, params: SearchParameters) -> str:
        """Append a new enabled search under ``criteria_id``; return its id."""
        ...

    def list_searches(self) -> list[Search]:
        """Return every search, enabled and disabled, params rehydrated."""
        ...

    def update_search_keywords(self, search_id: str, keywords: dict[str, Any]) -> None:
        """Record ``keywords`` on ``search_id``'s row for introspection.

        This is a debugging record of the last keyword edit, not what
        scraping reads: the effective scrape parameters live in the
        search's ``params`` and change via :meth:`update_search_params`
        (or :mod:`~linkedin_job_checker.searches`, which drives both).
        """
        ...

    def update_search_params(self, search_id: str, params: SearchParameters) -> None:
        """Overwrite ``search_id``'s persisted scrape parameters in place.

        Only the params change: the search keeps its id, criteria,
        enabled state, and schedule — and its dedup history is keyed on
        ``(board, board_job_id)``, so a keyword edit can never cause an
        already-seen job to be re-notified.
        """
        ...

    def cancel_search(self, search_id: str) -> None:
        """Disable ``search_id``; its dedup history is kept, never deleted."""
        ...

    def is_seen(self, search_id: str, board: str, board_job_id: str) -> bool:
        """Whether ``board``/``board_job_id`` was already seen for the search."""
        ...

    def is_seen_anywhere(self, board: str, board_job_id: str) -> bool:
        """Whether ``board``/``board_job_id`` was seen under *any* search.

        Cross-search dedup: overlapping searches surface the same board
        job, and it must be judged and notified once — not once per
        search. Callers still mark it seen per search
        (:meth:`mark_seen`) so each search skips it locally too.
        """
        ...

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
        """Record ``board``/``board_job_id`` as seen (idempotent).

        ``title``/``company``/``company_url``/``job_url``/``description``
        populate the row for the audit API, the judge, and notification
        formatting; they are stored only when the row is new, so a later
        ``mark_seen`` never clobbers a judged posting's data.
        """
        ...

    def set_suitability(
        self,
        search_id: str,
        board_job_id: str,
        state: SuitabilityState,
        reason: str | None = None,
    ) -> None:
        """Set the suitability of every seen ``board_job_id`` in the search.

        ``reason`` is the judge's explanation, stored alongside the verdict.
        """
        ...

    def list_jobs(self, limit: int, offset: int) -> list[JobRecord]:
        """Return job rows ordered by TSID ``id`` descending, paginated."""
        ...

    def count_jobs(self) -> int:
        """Return the total number of job rows (for the API's ``total``)."""
        ...

    def restagger_due(self, now: float) -> None:
        """Re-jitter past-due enabled searches with a fresh stagger delay."""
        ...

    def get_next_poll_due(self, now: float) -> list[str]:
        """Return ids of enabled searches due at or before ``now``."""
        ...

    def touch_search(self, search_id: str, next_poll_at: float) -> None:
        """Reschedule ``search_id``'s next poll to ``next_poll_at``."""
        ...

    def has_polled(self, search_id: str) -> bool:
        """Whether ``search_id`` has completed a poll at least once.

        Drives the "first poll seeds silently" rule: the very first poll
        of a search only records what is on the board — no judging, no
        notifications.
        """
        ...

    def mark_polled(self, search_id: str) -> None:
        """Record that ``search_id`` completed a poll (idempotent)."""
        ...

    def pending_jobs(self, search_id: str) -> list[JobRecord]:
        """Return ``search_id``'s postings still awaiting judgement (``PENDING``)."""
        ...

    def pending_notifications(self, search_id: str) -> list[JobRecord]:
        """Return ``search_id``'s suitable postings not yet notified."""
        ...

    def mark_judged(
        self,
        search_id: str,
        board: str,
        board_job_id: str,
        state: SuitabilityState,
        reason: str | None = None,
    ) -> None:
        """Write a verdict and move ``(board, board_job_id)`` to ``JUDGED``.

        Scoped to the full ``(search_id, board, board_job_id)`` key: the
        same ``board_job_id`` on another board is a different posting and
        is judged independently.
        """
        ...

    def mark_notified(self, search_id: str, board: str, board_job_id: str) -> None:
        """Move ``(board, board_job_id)`` to ``NOTIFIED`` (the send happened)."""
        ...
