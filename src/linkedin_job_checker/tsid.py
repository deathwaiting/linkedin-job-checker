"""TSID ids: time-sortable 64-bit integers with a Crockford base-32 string form.

A TSID packs a timestamp into the high bits and a counter into the low bits,
so numeric sort order equals chronological order. This module implements the
same idea stdlib-only (no dependency), in two shapes:

* ``new_tsid()`` returns the 64-bit integer — persisted, and sorted with a
  plain numeric ``ORDER BY id DESC``.
* ``to_string()`` renders that integer in Crockford base-32, for display.

The integer is 42 bits of Unix time in milliseconds (high bits) followed by
22 bits of randomness (``secrets.randbits(22)``, low bits), combined into a
non-negative value that always fits SQLite's signed 64-bit ``INTEGER``. A
monotonicity guard bumps the timestamp past the last issued value when two
ids are minted in the same millisecond, so the sequence is strictly
increasing.
"""

from __future__ import annotations

import secrets
import time

#: Crockford's base-32 alphabet: excludes I, L, O, U to avoid ambiguity.
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

#: Bit width of the low (counter) bits; the remainder of 64 is the timestamp.
_COUNTER_BITS = 22
_TIMESTAMP_SHIFT = _COUNTER_BITS

#: Last issued value, for the monotonicity guard.
_last_tsid = 0


def new_tsid() -> int:
    """Return a new, strictly increasing 64-bit TSID integer.

    A 42-bit Unix-millisecond timestamp in the high bits and a 22-bit random
    counter in the low bits are combined into one non-negative integer that
    fits SQLite's signed 64-bit ``INTEGER``. The guard bumps the timestamp
    past the last issued value when two ids are minted in the same
    millisecond.
    """
    global _last_tsid

    millis = int(time.time() * 1000)
    value = (millis << _TIMESTAMP_SHIFT) | secrets.randbits(_COUNTER_BITS)
    if value <= _last_tsid:
        value = _last_tsid + 1
    _last_tsid = value
    return value


def to_string(tsid: int) -> str:
    """Render ``tsid`` in Crockford base-32, without padding."""
    if tsid == 0:
        return _CROCKFORD[0]
    chars: list[str] = []
    value = tsid
    while value:
        value, remainder = divmod(value, 32)
        chars.append(_CROCKFORD[remainder])
    return "".join(reversed(chars))


def from_tsid(tsid: int) -> int:
    """Return the Unix-millisecond timestamp encoded in ``tsid``'s high bits."""
    return tsid >> _TIMESTAMP_SHIFT
