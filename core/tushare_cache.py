"""Immutable monthly raw-input partitions for shared market publications.

Legacy datasets stay readable as single CSV files. Only a publication's private
staging directory is migrated or written. Unchanged months are linked into the
next release; a manifest swap exposes all rows of one source update together.
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pandas as pd


PARTITION_DIR = ".raw-months-v1"


def _directory(path: Path) -> Path:
    directory = path.parent / PARTITION_DIR / path.stem
    if os.name == "nt":
        # A private generation can already be close to MAX_PATH before the
        # monthly file name is appended. Use Win32's long absolute path form.
        absolute = os.path.abspath(directory)
        if not absolute.startswith("\\\\?\\"):
            if absolute.startswith("\\\\"):
                return Path("\\\\?\\UNC\\" + absolute[2:])
            return Path("\\\\?\\" + absolute)
    return directory


def _manifest(path: Path) -> Path:
    return _directory(path) / "manifest.json"


def uses_partitions(path: Path) -> bool:
    return _manifest(path).is_file()


def _load(path: Path) -> dict:
    store = json.loads(_manifest(path).read_text(encoding="utf8"))
    for month, entry in store["months"].items():
        if not re.fullmatch(r"[0-9]{6}", month) or not re.fullmatch(month + r"(?:-[0-9a-f]{32})?\.csv", entry["file"]):
            raise ValueError("invalid_tushare_partition_manifest")
    return store


def source_exists(path: Path) -> bool:
    if uses_partitions(path):
        return bool(_load(path)["months"])
    return path.is_file() and path.stat().st_size > 0


def source_revision(path: Path) -> int:
    candidate = _manifest(path) if uses_partitions(path) else path
    return candidate.stat().st_mtime_ns


def trade_dates(path: Path) -> set[str]:
    if uses_partitions(path):
        return {day for month in _load(path)["months"].values() for day in month["dates"]}
    if not source_exists(path):
        return set()
    days = set()
    with pd.read_csv(path, usecols=["trade_date"], dtype=str, chunksize=32_000) as chunks:
        for chunk in chunks:
            days.update(chunk["trade_date"].dropna().str.replace("-", "", regex=False).str[:8].unique())
    return days


def cached_codes(path: Path) -> set[str]:
    return {code for month in _load(path)["months"].values() for code in month["codes"]}


def _compact_date(value: object) -> str:
    text = str(value).replace("-", "")
    if not re.fullmatch(r"[0-9]{8}", text):
        raise ValueError("invalid_tushare_cache_date")
    return text


def read_partition_window(path: Path, *, start_date=None, end_date=None, usecols=None, dtype=None) -> pd.DataFrame:
    store = _load(path)
    low = _compact_date(start_date) if start_date is not None else ""
    high = _compact_date(end_date) if end_date is not None else "99999999"
    all_columns = store["columns"]
    if usecols is not None:
        missing = set(usecols) - set(all_columns)
        if missing:
            raise ValueError(f"Missing input columns in {path.name}: {sorted(missing)}")
    columns = [col for col in all_columns if usecols is None or col in usecols]
    frames = []
    for month, entry in sorted(store["months"].items()):
        if month < low[:6] or month > high[:6]:
            continue
        filename = _directory(path) / entry["file"]
        selected = set(columns) | {"trade_date"}
        frame = pd.read_csv(filename, usecols=lambda col: col in selected, dtype=dtype)
        days = frame["trade_date"].astype(str)
        frames.append(frame.loc[days.between(low, high)].reindex(columns=columns))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=columns)


def _write_manifest(directory: Path, store: dict) -> None:
    temporary = directory / "manifest.tmp"
    temporary.write_text(json.dumps(store, separators=(",", ":")), encoding="utf8")
    os.replace(temporary, directory / "manifest.json")


def _normalize_days(frame: pd.DataFrame) -> pd.Series:
    days = frame["trade_date"].astype(str).str.replace("-", "", regex=False)
    if not days.str.fullmatch("[0-9]{8}").all():
        raise ValueError("invalid_tushare_cache_date")
    return days


def _month_entry(filename: str, dates, codes) -> dict:
    return {"file": filename, "dates": sorted(dates), "codes": sorted(codes)}


def iter_source_chunks(path: Path, *, start_date=None, end_date=None, chunksize=16_000):
    """Stream decimal text from overlapping immutable months or a legacy CSV."""
    low = _compact_date(start_date) if start_date is not None else ""
    high = _compact_date(end_date) if end_date is not None else "99999999"
    if uses_partitions(path):
        store = _load(path)
        columns = store["columns"]
        files = [_directory(path) / entry["file"] for month, entry in sorted(store["months"].items())
                 if low[:6] <= month <= high[:6]]
    else:
        columns = None
        files = [path] if source_exists(path) else []
    for filename in files:
        with pd.read_csv(filename, dtype=str, keep_default_na=False, chunksize=chunksize) as chunks:
            for chunk in chunks:
                days = _normalize_days(chunk)
                selected = chunk.assign(trade_date=days).loc[days.between(low, high)]
                if not selected.empty:
                    yield selected if columns is None else selected.reindex(columns=columns, fill_value="")


def seed_partitions(source: Path, target: Path) -> None:
    """Initialize once with an atomic rename. Interrupted imports are safe to repeat."""
    destination = _directory(target)
    prefix = f".migrate-{target.stem}-"
    # The shared publisher has the exclusive publication lock. Reclaim incomplete
    # bootstrap writes left by a killed process before sealing this private stage.
    for stale in destination.parent.glob(prefix + "*"):
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
    if uses_partitions(target):
        referenced = {entry["file"] for entry in _load(target)["months"].values()}
        for part in destination.glob("*.csv"):
            if part.name not in referenced:
                part.unlink()
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix=prefix) as temporary:
        stage = Path(temporary)
        if uses_partitions(source):
            store = _load(source)
            for entry in store["months"].values():
                original = _directory(source) / entry["file"]
                copied = stage / entry["file"]
                try:
                    os.link(original, copied)
                except OSError:
                    shutil.copy2(original, copied)
        else:
            store = {"columns": [], "months": {}}
            if source.is_file() and source.stat().st_size:
                dates, codes = {}, {}
                with pd.read_csv(source, dtype=str, keep_default_na=False, chunksize=16_000) as chunks:
                    for chunk in chunks:
                        store["columns"] = list(chunk)
                        chunk["trade_date"] = _normalize_days(chunk)
                        for month, group in chunk.groupby(chunk["trade_date"].str[:6], sort=False):
                            filename = stage / f"{month}.csv"
                            group.to_csv(filename, mode="a", index=False, header=not filename.exists())
                            dates.setdefault(month, set()).update(group["trade_date"].unique())
                            stocks = codes.setdefault(month, set())
                            if "ts_code" in group:
                                stocks.update(group["ts_code"].dropna().unique())
                store["months"] = {month: _month_entry(f"{month}.csv", days, codes[month])
                                   for month, days in dates.items()}
        _write_manifest(stage, store)
        stage.rename(destination)


def upsert_partitions(path: Path, current: pd.DataFrame, keys: list[str], *, replace_date=None) -> int:
    """Copy-on-write affected months; no file in the preceding release is mutated."""
    if current.empty and replace_date is None:
        return 0
    directory = _directory(path)
    store = _load(path)
    store["columns"] = list(dict.fromkeys([*store["columns"], *current.columns]))
    frame = current.assign(trade_date=_normalize_days(current)) if not current.empty else current
    if replace_date is None:
        groups = frame.groupby(frame["trade_date"].str[:6], sort=False)
    else:
        replace_date = _compact_date(replace_date)
        if not frame.empty and set(frame["trade_date"]) != {replace_date}:
            raise ValueError("replacement_contains_other_trade_dates")
        groups = [(replace_date[:6], frame)]
    old_paths = []
    new_paths = []
    try:
        for month, incoming in groups:
            entry = store["months"].get(month)
            if replace_date is not None and incoming.empty and (not entry or replace_date not in entry["dates"]):
                continue
            if entry:
                old = directory / entry["file"]
                old_paths.append(old)
                if replace_date is not None and replace_date > max(entry["dates"]):
                    # Ordinary next-day publication: keep all historical bytes and
                    # serialize just this cross-section. The previous release is immutable.
                    with old.open(encoding="utf-8-sig", newline="") as stream:
                        header = next(csv.reader(stream))
                    if set(header) == set(incoming.columns):
                        fresh = directory / f"{month}-{uuid4().hex}.csv"
                        new_paths.append(fresh)
                        shutil.copyfile(old, fresh)
                        incoming.drop_duplicates(keys, keep="last").sort_values(keys, kind="stable").to_csv(
                            fresh, mode="a", index=False, header=False, columns=header,
                        )
                        stocks = set(entry["codes"])
                        if "ts_code" in incoming:
                            stocks.update(incoming["ts_code"].dropna())
                        store["months"][month] = _month_entry(fresh.name, [*entry["dates"], replace_date], stocks)
                        continue
                existing = pd.read_csv(old, dtype=str, keep_default_na=False)
                if replace_date is not None:
                    existing = existing.loc[existing["trade_date"].ne(replace_date)]
                combined = pd.concat([existing, incoming], ignore_index=True, sort=False)
            else:
                combined = incoming
            if combined.empty:
                store["months"].pop(month, None)
                continue
            order = ["trade_date", *(name for name in keys if name != "trade_date")]
            combined = combined.drop_duplicates(keys, keep="last").sort_values(order, kind="stable")
            fresh = directory / f"{month}-{uuid4().hex}.csv"
            new_paths.append(fresh)
            combined.to_csv(fresh, index=False)
            stocks = set(combined["ts_code"].dropna()) if "ts_code" in combined else set()
            store["months"][month] = _month_entry(fresh.name, set(combined["trade_date"]), stocks)
        _write_manifest(directory, store)
    except Exception:
        for new in new_paths:
            new.unlink(missing_ok=True)
        raise
    for old in old_paths:
        old.unlink(missing_ok=True)
    return len(current)
