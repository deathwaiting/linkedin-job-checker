"""Telegram notification formatting.

Turns a :class:`~linkedin_job_checker.scraper.JobPosting` into the plain
text of one Telegram message: title, company, the two links, then the
description. Telegram caps messages at 4096 characters, so the
description — the only unbounded field — is truncated to fit, with a
trailing ellipsis marking the cut. Title, links, and company name are
never truncated.
"""

from __future__ import annotations

from linkedin_job_checker.scraper import JobPosting

#: Telegram's hard limit on one message's length.
_MAX_MESSAGE_LEN = 4096

#: Appended to the description when it had to be cut short.
_ELLIPSIS = "…"


def format_notification(p: JobPosting) -> str:
    """Format ``p`` as one Telegram message (<= 4096 characters).

    The header (title, company name, job link, company link) is always
    emitted intact; only the description body is truncated, and only
    when the full message would exceed Telegram's limit.
    """
    header = f"{p.title} @ {p.company}\n{p.job_url}\n{p.company_url}\n\n"
    if len(header) + len(p.description) <= _MAX_MESSAGE_LEN:
        return header + p.description
    keep = max(_MAX_MESSAGE_LEN - len(header) - len(_ELLIPSIS), 0)
    return header + p.description[:keep] + _ELLIPSIS
