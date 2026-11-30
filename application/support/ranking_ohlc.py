"""Bounded, versioned OHLC slices from the existing scoped market snapshot."""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from threading import RLock

import pandas as pd

_COLUMNS = ("code", "date", "open", "high", "low", "close")
_CACHE: OrderedDict[tuple, pd.DataFrame] = OrderedDict()
_LOCK = RLock()
_MAX_ENTRIES = 4
_MAX_CACHED_ROWS = 5000


def normalize_dates(values: pd.Series) -> pd.Series:
    # Normalize unique dates once, rather than applying regexes to every stock/day.
    text = values.astype(str).str.strip()
    unique = pd.Series(text.unique(), dtype=str)
    digits = unique.str.replace(r"[^0-9]", "", regex=True).str.slice(0, 8)
    compact = digits.str.len() == 8
    iso = digits.str.slice(0, 4) + "-" + digits.str.slice(4, 6) + "-" + digits.str.slice(6, 8)
    parsed = pd.to_datetime(unique.where(~compact), errors="coerce").dt.strftime("%Y-%m-%d")
    return text.map(dict(zip(unique, iso.where(compact, parsed))))


def load_ohlc_slice(path: Path, dates: tuple[str, ...]) -> pd.DataFrame:
    dates = tuple(sorted(set(dates)))
    if not dates or not path.exists():
        return pd.DataFrame(columns=_COLUMNS)
    path = path.resolve()
    # Single flight: concurrent readers share the cold read, including across users
    # when their scoped market path resolves to the same shared snapshot.
    with _LOCK:
        stat = path.stat()
        version = (str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
        key = (*version, dates)
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key].copy()
        parts = []
        with pd.read_csv(path, usecols=lambda c: c in _COLUMNS,
                         dtype={"code": str, "date": str}, chunksize=50000) as chunks:
            for chunk in chunks:
                if not set(_COLUMNS).issubset(chunk.columns):
                    return pd.DataFrame(columns=_COLUMNS)
                normalized = normalize_dates(chunk["date"])
                selected = chunk.loc[normalized.isin(dates)].copy()
                if not selected.empty:
                    selected["date"] = normalized.loc[selected.index]
                    parts.append(selected)
        frame = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=_COLUMNS)
        after = path.stat()
        unchanged = version == (str(path), after.st_mtime_ns, after.st_ctime_ns, after.st_size, after.st_ino)
        if unchanged and len(frame) <= _MAX_CACHED_ROWS:
            # Drop obsolete versions of this path; never mix different users' paths.
            for old in list(_CACHE):
                if old[0] == str(path) and old[:-1] != version:
                    del _CACHE[old]
            _CACHE[key] = frame.copy()
            while len(_CACHE) > _MAX_ENTRIES:
                _CACHE.popitem(last=False)
        return frame
