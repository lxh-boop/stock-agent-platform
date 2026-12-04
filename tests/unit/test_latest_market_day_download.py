from __future__ import annotations

import os

import pandas as pd
import pytest

from core import tushare_cache
from core.market_release import FEATURES, PAPER, POOL, RAW
from ranking_runtime.daily_market_inputs import download_market_day, load_daily_stock_pool
from ranking_runtime.tushare_features import INDEX_CODES


class DayProvider:
    """Records the exact request window of every quote, factor and universe call."""
    def __init__(self, target):
        self.target = target
        self.calls = []
        self.suspended = set()
        self.bad_flow = False

    def __getattr__(self, name):
        def fetch(**kwargs):
            self.calls.append((name, kwargs))
            if name == "index_daily":
                assert kwargs["start_date"] == kwargs["end_date"] == self.target
                codes = [kwargs["ts_code"]]
            else:
                assert kwargs["trade_date"] == self.target
                codes = [code for code in ("000001.SZ", "600000.SH") if code not in self.suspended]
            if name == "moneyflow_hsgt":
                return pd.DataFrame([{"trade_date": self.target, "north_money": 1}])
            if name == "moneyflow" and self.bad_flow:
                codes = codes[:1]
            rows = []
            for code in codes:
                row = dict.fromkeys(kwargs["fields"].split(","), 10.0)
                row.update(ts_code=code, trade_date=self.target)
                rows.append(row)
            return pd.DataFrame(rows)
        return fetch


POOL_MAP = {"000001": "甲", "600000": "乙"}


def fetch(root, provider):
    return download_market_day(pro=provider, signal_date=provider.target, stock_pool=POOL_MAP,
                               feature_dir=root / FEATURES, raw_path=root / RAW, paper_path=root / PAPER)


def test_published_raw_and_paper_only_append_this_day_and_retry_idempotently(tmp_path, monkeypatch):
    from application.shared_market_publication import prepare_stage

    first = tmp_path / "initial"
    first.mkdir()
    # Older imported RAW may have unpadded symbols, a BOM, and arbitrary row order.
    pd.DataFrame([{"code": "600000", "date": "2026-11-27", "name": "旧,名称", "close": 2, "open": 2, "high": 2, "low": 2},
                  {"code": "1", "date": "2026-11-27", "name": "旧名称", "close": 1, "open": 1, "high": 1, "low": 1}]
                 ).to_csv(first / RAW, index=False, encoding="utf-8-sig")
    pro = DayProvider("20261201")
    assert fetch(first, pro)[0] == set(POOL_MAP)
    assert sum(name == "daily_basic" for name, _ in pro.calls) == 1
    assert sum(name == "index_daily" for name, _ in pro.calls) == len(INDEX_CODES)
    assert {name for name, _ in pro.calls} == {"daily", "adj_factor", "daily_basic", "moneyflow",
                                               "index_daily", "margin_detail", "moneyflow_hsgt"}
    raw_snapshot = (first / RAW).read_bytes()
    paper_snapshot = (first / PAPER).read_bytes()
    stage = prepare_stage(tmp_path, first, "2026-12-02", "test_source")
    import raw_history_index
    from database.daily_quote_store import _file_tails
    read_indexed = raw_history_index._frame
    monkeypatch.setattr(raw_history_index, "_index_legacy_export", lambda *_: pytest.fail("full RAW reindex"))
    monkeypatch.setattr(raw_history_index, "_frame", lambda *_: pytest.fail("decoded historical RAW"))
    pro.target = "20261202"
    with monkeypatch.context() as normal_day:
        normal_day.setattr(pd, "read_csv", lambda *_a, **_kw: pytest.fail("decoded CSV history on next day"))
        codes, frame, inputs = fetch(stage, pro)
    assert set(POOL_MAP) == codes and frame["date"].eq(pd.Timestamp("2026-12-02")).all()
    assert set(inputs) == {"daily_basic", "index_daily", "moneyflow", "margin_detail", "moneyflow_hsgt"}
    assert all(set(part["trade_date"]) == {pro.target} for part in inputs.values())
    assert (first / RAW).read_bytes() == raw_snapshot
    assert (first / PAPER).read_bytes() == paper_snapshot
    # A resumed day's fresh authoritative response can include a suspension.
    pro.suspended = {"600000.SH"}
    fetch(stage, pro)
    for path, day_column in [(stage / RAW, "date"), (stage / PAPER, "date")]:
        data = pd.read_csv(path, dtype={"code": str})
        assert not data.duplicated(["code", day_column]).any()
        assert data.loc[data[day_column].eq("2026-12-02"), "code"].tolist() == ["000001"]
        assert len(data.loc[data[day_column].eq("2026-12-01")]) == 2
    old = pd.read_csv(stage / RAW, dtype={"code": str})
    assert old.loc[old["date"].eq("2026-11-27"), "name"].tolist() == ["旧名称", "旧,名称"]
    monkeypatch.setattr(raw_history_index, "_frame", read_indexed)
    tails, seen = _file_tails(stage / RAW, POOL_MAP, pd.Timestamp("2026-12-02").date(),
                              {code: {"2026-12-01"} for code in POOL_MAP})
    assert all(list(frame["date"]) == [pd.Timestamp("2026-12-01")] for frame in tails.values())
    assert set(tails) == set(POOL_MAP) and all(days == {"2026-12-01"} for days in seen.values())
    rows = list(tushare_cache.iter_source_chunks(stage / FEATURES / "daily_basic.csv",
                                                 start_date=pro.target, end_date=pro.target, chunksize=1))
    assert [x for part in rows for x in part["ts_code"]] == ["000001.SZ"]


def test_partial_required_inputs_never_advance_quote_exports(tmp_path):
    provider = DayProvider("20261201")
    fetch(tmp_path, provider)
    before = (tmp_path / RAW).read_bytes(), (tmp_path / PAPER).read_bytes()
    provider.target = "20261202"
    provider.bad_flow = True
    with pytest.raises(ValueError, match="target_feature_incomplete"):
        fetch(tmp_path, provider)
    assert before == ((tmp_path / RAW).read_bytes(), (tmp_path / PAPER).read_bytes())
    assert provider.target not in tushare_cache.trade_dates(tmp_path / FEATURES / "daily_basic.csv")


def test_valid_old_pool_falls_back_without_looking_at_previous_months(tmp_path):
    path = tmp_path / POOL
    pd.DataFrame({"code": [str(n).zfill(6) for n in range(1, 301)]}).to_csv(path, index=False)
    os.utime(path, (1, 1))
    class PoolProvider:
        def index_weight(self, **kw):
            assert kw["start_date"] == kw["end_date"] == "20261202"
            return pd.DataFrame()
    assert len(load_daily_stock_pool(path, pro=PoolProvider(), signal_date="2026-12-02")) == 300
