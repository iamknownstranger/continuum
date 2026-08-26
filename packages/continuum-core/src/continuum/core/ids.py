"""Identifier generation.

Continuum ids are prefixed and lexicographically sortable by creation time, so
that sorting a directory listing or a database index gives chronological order
without a separate timestamp column.
"""

from __future__ import annotations

import os
import time

_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"  # Crockford base32, no i/l/o/u


def _b32(value: int, width: int) -> str:
    out = []
    for _ in range(width):
        out.append(_ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(out))


def new_id(prefix: str) -> str:
    """Return a sortable unique id such as ``ses_01jd7q8xk2_9f3ba1``.

    The middle segment encodes milliseconds since the epoch, so ids sort by
    creation time; the suffix is random to break ties within the same
    millisecond.
    """
    ts = _b32(int(time.time() * 1000), 10)
    rand = _b32(int.from_bytes(os.urandom(5), "big"), 6)
    return f"{prefix}_{ts}_{rand}"


def session_id() -> str:
    return new_id("ses")


def device_id() -> str:
    return new_id("dev")


def event_id() -> str:
    return new_id("evt")


def instance_id() -> str:
    return new_id("ins")


def snapshot_id() -> str:
    return new_id("snp")
