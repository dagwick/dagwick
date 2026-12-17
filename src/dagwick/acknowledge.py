"""Acknowledgements: a DAG file marks a check it breaks on purpose.

A comment anywhere in the DAG file acknowledges one or more checks, with a reason::

    catchup=True,  # dagwick: ack catchup -- backfills daily files after outages

An ack can end on a date, after which the check counts again::

    # dagwick: ack retries -- waiting on idempotent loader, until 2027-03-01

The comment applies to every DAG defined in that file. The source is read with
:mod:`tokenize`, never executed.
"""

from __future__ import annotations

import functools
import io
import logging
import re
import tokenize
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType

_ACK = re.compile(
    r"^#\s*dagwick:\s*ack\s+"
    r"(?P<ids>[A-Za-z0-9_]+(?:\s*,\s*[A-Za-z0-9_]+)*)"
    r"\s*(?:(?:--|—|–)\s*(?P<reason>.*))?$",
    re.IGNORECASE,
)

# "until <something with a digit>" at the end of the reason. Words without a digit
# ("retry until the loader is fixed") stay part of the reason.
_UNTIL = re.compile(r"[,;]?\s*\buntil\s+(?P<date>\S*\d\S*?)[.,;]?\s*$", re.IGNORECASE)
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Ack:
    """Every ``# dagwick: ack`` comment in a file for one check, merged."""

    reason: str = ""  # "" when no comment gave one
    until: date | None = None  # the last day the ack counts; None: no end date
    bad_dates: tuple[str, ...] = ()  # "until" values that are not YYYY-MM-DD dates

    def expired(self, today: date) -> bool:
        return self.until is not None and today > self.until


_NO_ACKS: Mapping[str, Ack] = MappingProxyType({})

# An ack reason is shown to everyone who can see the DAG's grade.
MAX_REASON = 200


def _safe_reason(reason: str) -> str:
    """Hide anything that looks like a credential pasted into the comment, and cap it."""
    from dagwick.checks._secrets import PATTERNS, URI_PASSWORD

    for _kind, pattern in PATTERNS:
        reason = pattern.sub("[hidden]", reason)
    reason = URI_PASSWORD.sub(lambda m: m.group(0)[: m.start(1) - m.start()] + "[hidden]@", reason)
    return reason if len(reason) <= MAX_REASON else reason[: MAX_REASON - 1] + "…"


def _split_until(reason: str) -> tuple[str, date | None, str]:
    """Take a trailing ``until YYYY-MM-DD`` off a reason: (reason, date, bad date text)."""
    match = _UNTIL.search(reason)
    if not match:
        return reason, None, ""
    text = match["date"]
    rest = reason[: match.start()].rstrip(" ,;")
    if _ISO_DATE.fullmatch(text):
        try:
            return rest, date.fromisoformat(text), ""
        except ValueError:
            pass
    return rest, None, text[:20]


@functools.lru_cache(maxsize=64)
def ack_comments(source: str) -> Mapping[str, Ack]:
    """Map each acknowledged check id to its merged :class:`Ack`.

    Several comments for one check join their reasons. The ack ends on the latest
    ``until`` date among the comments with a reason, and has no end if one of them
    gives no date (or a date that can't be read).
    """
    reasons: dict[str, list[str]] = {}
    dates: dict[str, list[date | None]] = {}
    bad: dict[str, list[str]] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            match = _ACK.match(tok.string.strip())
            if not match:
                continue
            reason, until, bad_date = _split_until((match["reason"] or "").strip())
            reason = _safe_reason(reason)
            for check_id in match["ids"].split(","):
                key = check_id.strip().lower()
                seen = reasons.setdefault(key, [])
                if reason and reason not in seen:
                    seen.append(reason)
                if reason:
                    dates.setdefault(key, []).append(until)
                if bad_date and bad_date not in bad.setdefault(key, []):
                    bad[key].append(bad_date)
    except (tokenize.TokenError, SyntaxError):
        return _NO_ACKS
    except Exception:
        # tokenize itself can fail on odd text, for example a bare "\r" before a
        # non-ASCII character on Python 3.12 (UnicodeDecodeError, SystemError).
        # A comment must never stop a DAG from being scored.
        log.debug("dagwick: could not read ack comments", exc_info=True)
        return _NO_ACKS
    acks = {}
    for key, seen in reasons.items():
        ends = dates.get(key, [])
        until = None if not ends or None in ends else max(d for d in ends if d)
        acks[key] = Ack("; ".join(seen), until, tuple(bad.get(key, ())))
    return MappingProxyType(acks)


def acknowledgements(source: str, today: date | None = None) -> Mapping[str, str]:
    """Map each acknowledged check id to its reason ("" when none was given).

    Acks whose ``until`` date has passed are left out.
    """
    today = today or date.today()
    return MappingProxyType(
        {k: a.reason for k, a in ack_comments(source).items() if not a.expired(today)}
    )


def ack_lines(source: str) -> Mapping[str, int]:
    """Map each check id named in a ``# dagwick: ack`` comment to its first line (1-based).

    ``dagwick check --only-acks`` points there, so an ack can be found and reviewed.
    """
    lines: dict[str, int] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            match = _ACK.match(tok.string.strip())
            if match:
                for check_id in match["ids"].split(","):
                    lines.setdefault(check_id.strip().lower(), tok.start[0])
    except Exception:
        # As in ack_comments: a comment must never stop a DAG from being reported.
        log.debug("dagwick: could not read ack comment lines", exc_info=True)
        return MappingProxyType({})
    return MappingProxyType(lines)
