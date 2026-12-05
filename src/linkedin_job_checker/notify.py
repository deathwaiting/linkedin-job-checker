"""Telegram notification formatting.

Turns a :class:`~linkedin_job_checker.scraper.JobPosting` into the plain
text of one Telegram message. The job link comes first — it can never be
clipped by truncation — followed by title, company, company link, and
description. Telegram caps a message at 4096 characters, so if the
composed text exceeds that, the whole message is truncated to fit and a
trailing ellipsis marks the cut.
"""

from __future__ import annotations

from linkedin_job_checker.scraper import JobPosting

#: Telegram's hard limit on one message's length.
_MAX_MESSAGE_LEN = 4096

#: Appended when the message had to be cut short.
_ELLIPSIS = "…"


def format_notification(p: JobPosting) -> str:
    """Format ``p`` as one Telegram message.

    Guarantees the result is at most 4096 characters under *all* inputs:
    the message starts with the job link, then title, company, and
    company link (best-effort, in that priority order), then the
    description. Anything past the 4096-character limit is cut, and a
    trailing ellipsis marks any truncation.
    """
    text = f"{p.job_url}\n{p.title} @ {p.company}\n{p.company_url}\n\n{p.description}"
    if len(text) <= _MAX_MESSAGE_LEN:
        return text
    return text[: _MAX_MESSAGE_LEN - len(_ELLIPSIS)] + _ELLIPSIS
