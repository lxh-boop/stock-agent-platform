from __future__ import annotations

from core.user_scope import owned_path

from functools import lru_cache
import csv
import json
import os
from pathlib import Path
from typing import Any

import pandas as pd

from config import PAPER_MARKET_OHLC_CACHE_PATH


OHLC_COLUMNS = ["code", "date", "open", "high", "low", "close", "source"]


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=OHLC_COLUMNS)


def _normalized_frame(value: Any, *, source: str) -> pd.DataFrame:
    frame = pd.DataFrame(value).copy()
    if frame.empty:
        return _empty()
    code_column = next(
        (column for column in ("code", "stock_code", "ts_code") if column in frame.columns),
        None,
    )
    date_column = next(
        (column for column in ("date", "trade_date") if column in frame.columns),
        None,
    )
    if code_column is None or date_column is None:
        return _empty()
    required = {"open", "high", "low", "close"}
    if not required.issubset(frame.columns):
        return _empty()

    normalized = pd.DataFrame(index=frame.index)
    normalized["code"] = (
        frame[code_column]
        .astype(str)
        .str.extract(r"(\d{6})", expand=False)
        .fillna("")
        .str.zfill(6)
    )
    date_text = frame[date_column].astype(str).str.replace(r"[^0-9]", "", regex=True).str[:8]
    normalized["date"] = pd.to_datetime(date_text, format="%Y%m%d", errors="coerce").dt.strftime("%Y-%m-%d")
    for column in ("open", "high", "low", "close"):
        normalized[column] = pd.to_numeric(frame[column], errors="coerce")
    if "source" in frame.columns:
        normalized["source"] = frame["source"].fillna("").astype(str)
        normalized.loc[normalized["source"].str.strip().eq(""), "source"] = source
    else:
        normalized["source"] = source
    normalized = normalized.dropna(subset=["date", "open", "high", "low", "close"])
    normalized = normalized[
        normalized["code"].str.fullmatch(r"\d{6}")
        & normalized["code"].ne("000000")
    ]
    return normalized.loc[:, OHLC_COLUMNS].drop_duplicates(["date", "code"], keep="last")


@lru_cache(maxsize=1)
def _read_cache(path_text: str, modified_ns: int) -> pd.DataFrame:
    del modified_ns
    path = Path(path_text)
    if not path.is_file():
        return _empty()
    try:
        return _normalized_frame(pd.read_csv(path, dtype={"code": str, "date": str}), source="paper_market_cache")
    except (OSError, ValueError, pd.errors.ParserError):
        return _empty()


def load_paper_ohlc_for_date(
    trade_date: str,
    *,
    cache_path: str | Path = PAPER_MARKET_OHLC_CACHE_PATH,
) -> pd.DataFrame:
    path = owned_path(cache_path)
    if not path.is_file():
        return _empty()
    frame = _read_cache(str(path.resolve()), path.stat().st_mtime_ns)
    selected_date = str(pd.Timestamp(trade_date).date())
    return frame[frame["date"].eq(selected_date)].copy().reset_index(drop=True)


def merge_paper_market_ohlc(
    value: Any,
    *,
    source: str,
    cache_path: str | Path = PAPER_MARKET_OHLC_CACHE_PATH,
) -> dict[str, Any]:
    incoming = _normalized_frame(value, source=source)
    path = owned_path(cache_path)
    existing = (
        _normalized_frame(pd.read_csv(path, dtype={"code": str, "date": str}), source="paper_market_cache")
        if path.is_file()
        else _empty()
    )
    before = len(existing)
    combined = pd.concat([existing, incoming], ignore_index=True, sort=False)
    if not combined.empty:
        combined = (
            combined.drop_duplicates(["date", "code"], keep="last")
            .sort_values(["date", "code"], kind="stable")
            .reset_index(drop=True)
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    combined.to_csv(temporary, index=False, encoding="utf-8-sig")
    os.replace(temporary, path)
    _read_cache.cache_clear()
    return {
        "cache_path": str(path),
        "input_rows": int(len(incoming)),
        "rows_before": int(before),
        "rows_after": int(len(combined)),
        "dates": int(combined["date"].nunique()) if not combined.empty else 0,
    }


def append_paper_day(path: Path, quotes: pd.DataFrame, signal: str, *, source: str):
    """Keep the date-sorted CSV usable while copying historical bytes without decoding them."""
    from factor_history import _replace_file
    from raw_history_index import _copy_bytes

    rows = _normalized_frame(quotes, source=source).sort_values("code")
    if rows.empty or set(rows["date"]) != {signal}:
        raise ValueError("paper_quote_target_mismatch")
    marker = path.with_suffix(".last-day.json")
    prefix = 0
    if path.is_file() and path.stat().st_size:
        stat = path.stat()
        try:
            known = json.loads(marker.read_text(encoding="utf8"))
        except (FileNotFoundError, ValueError):
            known = {}
        if known.get("identity") == [stat.st_size, stat.st_mtime_ns]:
            if signal < known["day"]:
                raise ValueError("paper_quote_cache_ahead_of_target")
            prefix = known["offset"] if signal == known["day"] else stat.st_size
        else:
            # One metadata pass for pre-checkpoint exports or interrupted marker replacement.
            with path.open("rb") as stream:
                reader = csv.reader(iter(lambda: stream.readline().decode("utf-8-sig"), ""))
                if next(reader) != OHLC_COLUMNS:
                    raise ValueError("invalid_paper_market_header")
                prefix = stream.tell()
                last = ""
                for row in reader:
                    trade_day = row[1]
                    if trade_day < last or trade_day > signal:
                        raise ValueError("paper_market_dates_out_of_order")
                    last = trade_day
                    if trade_day < signal:
                        prefix = stream.tell()
    def write(temporary):
        nonlocal prefix
        with temporary.open("wb", buffering=0) as dest:
            if prefix:
                with path.open("rb", buffering=0) as src:
                    _copy_bytes(src, dest, 0, prefix)
                    src.seek(prefix - 1)
                    if src.read(1) not in (b"\n", b"\r"):
                        dest.write(b"\n")
            else:
                dest.write((",".join(OHLC_COLUMNS) + "\n").encode("utf-8-sig"))
            prefix = dest.tell()
            dest.write(rows.to_csv(index=False, header=False).encode("utf8"))
    _replace_file(path, write)
    stat = path.stat()
    state = {"identity": [stat.st_size, stat.st_mtime_ns], "day": signal, "offset": prefix}
    _replace_file(marker, lambda temporary: temporary.write_text(json.dumps(state), encoding="utf8"))
    _read_cache.cache_clear()


__all__ = ["load_paper_ohlc_for_date", "merge_paper_market_ohlc"]
