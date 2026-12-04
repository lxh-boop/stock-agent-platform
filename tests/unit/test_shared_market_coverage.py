import pandas as pd
import pytest

from ranking_runtime.daily_market_inputs import _quotes_for_day
from ranking_runtime.tushare_features import _fetch_missing_dates


def test_provider_omission_of_one_traded_stock_and_stale_cached_quote_are_rejected():
    target = "20261127"
    pool = {"000001", "000002", "000003"}  # third stock is suspended
    basics = pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "close": [10, 15]})

    class MissingStock:
        def __getattr__(self, _endpoint):
            def fetch(trade_date, fields):
                assert trade_date == target
                row = dict.fromkeys(fields.split(","), 1.0)
                return pd.DataFrame([{**row, "ts_code": "000001.SZ", "trade_date": target}])
            return fetch

    with pytest.raises(ValueError, match="incomplete_target_price_universe"):
        _quotes_for_day(MissingStock(), target, pool, basics, basics)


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
