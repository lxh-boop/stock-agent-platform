import pandas as pd
import pytest

from application.shared_market_publication import PublicationError, _verify_traded_universe
from ranking_runtime.tushare_features import _fetch_missing_dates


def test_provider_omission_of_one_traded_stock_and_stale_cached_quote_are_rejected():
    target = "20261127"
    pool = {"000001", "000002", "000003"}  # third stock is suspended
    verified = {"000001", "000002"}
    basics = pd.DataFrame(
        {"ts_code": ["000001.SZ", "000002.SZ", "600999.SH"], "trade_date": [target] * 3, "close": [10, 15, 11]}
    )
    assert _verify_traded_universe(pool, target, basics, verified, verified) == verified
    with pytest.raises(PublicationError, match="incomplete_target_price_universe"):
        _verify_traded_universe(pool, target, basics, {"000001"}, verified)
    with pytest.raises(PublicationError, match="incomplete_target_price_universe"):
        _verify_traded_universe(pool, target, basics, verified, pool)


def test_target_date_with_missing_stock_is_fetched_again(tmp_path):
    path = tmp_path / "moneyflow.csv"
    old = pd.DataFrame({"trade_date": ["20261127"], "ts_code": ["000001.SZ"]})
    old.to_csv(path, index=False)
    calls = []

    def fetch(day):
        calls.append(day)
        return pd.DataFrame({"trade_date": [day, day], "ts_code": ["000001.SZ", "000002.SZ"]})

    for _ in range(2):
        _fetch_missing_dates(
            report={"endpoints": {}, "ready": True},
            name="moneyflow",
            path=path,
            trade_dates=["20261127"],
            fetch=fetch,
            keys=["ts_code", "trade_date"],
            required=True,
            required_target_codes={"000001", "000002"},
        )
    assert calls == ["20261127"]
    assert set(pd.read_csv(path).ts_code) == {"000001.SZ", "000002.SZ"}
