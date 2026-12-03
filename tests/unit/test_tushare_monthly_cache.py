from __future__ import annotations

import os
import shutil

import pandas as pd
import pytest

from core import tushare_cache
from ranking_runtime.tushare_features import _fetch_missing_dates, _target_codes


def test_deep_release_path_can_seed_empty_cache_and_replace_month(tmp_path):
    parent = tmp_path / ("p" * max(16, 215 - len(str(tmp_path))))
    path = parent / "moneyflow_hsgt.csv"
    tushare_cache.seed_partitions(tmp_path / "absent.csv", path)
    assert tushare_cache.uses_partitions(path)
    try:
        for value in (17, 42):
            tushare_cache.upsert_partitions(
                path, pd.DataFrame([{"trade_date": "20261201", "net_inflow": value}]), ["trade_date"]
            )
        assert tushare_cache.read_partition_window(path).iloc[0]["net_inflow"] == 42
    finally:
        # pytest's own cleanup on Windows can encounter the same MAX_PATH limit.
        shutil.rmtree(tushare_cache._directory(path))


def test_raw_input_migration_and_retry_preserve_published_and_unrelated_months(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.csv"
    legacy.write_text(
        "ts_code,trade_date,close\n000001.SZ,20260120,7.123456789012345\n"
        "000001.SZ,20260202,8.123456789012345\n", encoding="utf8",
    )
    first = tmp_path / "first" / "daily_basic.csv"
    pending = tmp_path / "pending" / "daily_basic.csv"
    tushare_cache.seed_partitions(legacy, first)
    legacy.unlink()
    tushare_cache.seed_partitions(first, pending)
    original_files = {p.name: p for p in first.parent.rglob("*.csv")}
    new_files = {p.name: p for p in pending.parent.rglob("*.csv")}
    assert all(os.path.samefile(p, new_files[name]) for name, p in original_files.items())
    seen_reads = []
    read_csv = pd.read_csv

    def traced_read(path, *args, **kwargs):
        seen_reads.append(path.name)
        return read_csv(path, *args, **kwargs)

    monkeypatch.setattr(pd, "read_csv", traced_read)
    requests = []
    def fetch(day):
        requests.append(day)
        return pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "trade_date": [day, day], "close": [9.0, 10.0]})

    for _ in range(2):
        _fetch_missing_dates(
            report={"endpoints": {}, "ready": True}, name="daily_basic", path=pending,
            trade_dates=["20260120", "20260202"], fetch=fetch, keys=["trade_date", "ts_code"],
            required=True, required_target_codes={"000001", "000002"},
        )
    assert requests == ["20260202"]
    assert not any(name.startswith("202601") for name in seen_reads)
    assert tushare_cache.trade_dates(pending) == {"20260120", "20260202"}
    assert _target_codes(first, "20260202") == {"000001"}
    assert _target_codes(pending, "20260202") == {"000001", "000002"}
    assert os.path.samefile(original_files["202601.csv"], new_files["202601.csv"])


def test_failed_month_manifest_swap_keeps_previous_data_available(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.csv"
    legacy.write_text("trade_date,net_inflow\n20260203,11\n", encoding="utf8")
    path = tmp_path / "source" / "moneyflow_hsgt.csv"
    tushare_cache.seed_partitions(legacy, path)
    old_files = sorted(p.name for p in path.parent.rglob("*.csv"))
    def fail_manifest(*args):
        raise OSError("simulated out of space")

    monkeypatch.setattr(tushare_cache, "_write_manifest", fail_manifest)
    with pytest.raises(OSError, match="simulated"):
        tushare_cache.upsert_partitions(
            path, pd.DataFrame([{"trade_date": "20260203", "net_inflow": 42}]), ["trade_date"]
        )
    assert sorted(p.name for p in path.parent.rglob("*.csv")) == old_files
    assert tushare_cache.read_partition_window(path).iloc[0]["net_inflow"] == 11
