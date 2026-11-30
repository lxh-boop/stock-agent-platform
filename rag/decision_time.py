"""Normalize decision cutoffs in the A-share market's time zone."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

from rag.utils import parse_datetime

CST = timezone(timedelta(hours=8))


def market_time(value) -> datetime | None:
    parsed = parse_datetime(value)
    if parsed is None:
        return None
    return parsed.astimezone(CST).replace(tzinfo=None) if parsed.tzinfo else parsed


def normalize_cutoff(value: str | None, *, now: datetime | None = None) -> str:
    current = market_time(now) if now is not None else datetime.now(CST).replace(tzinfo=None)
    if not value:
        # Stable minute-level cache key; rounding down never includes future rows.
        return current.replace(second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    raw = str(value).strip()
    cutoff = market_time(raw)
    if cutoff is None:
        raise ValueError("invalid_decision_time")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{8}", raw):
        # Date-only query means end of that calendar day, capped at now.
        cutoff = cutoff.replace(hour=23, minute=59, second=59)
    return min(cutoff, current).strftime("%Y-%m-%d %H:%M:%S")


def published_before(value, cutoff) -> bool:
    # A date alone cannot prove availability at a specific intraday decision.
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{8}", value.strip()):
        date = market_time(value)
        published = date.replace(hour=23, minute=59, second=59) if date else None
    else:
        published = market_time(value)
    end = market_time(cutoff)
    return published is not None and end is not None and published <= end


def normalize_query(query: str, stock_code: str = "") -> str:
    # Preserve entities, exact identifiers and all constraints; no generated facts.
    text = " ".join(str(query or "").split())
    return text or str(stock_code or "").strip()
