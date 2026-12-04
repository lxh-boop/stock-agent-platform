"""Target-day provider requests and compatible local market exports."""
from pathlib import Path
import time

import numpy as np
import pandas as pd

from config import EPS
from core import tushare_cache
from core.alpha158_contract import as_date
from data_tushare import to_ts_code
from factor_history_stream import RAW_CACHE_COLUMNS
from portfolio.paper_market_data import append_paper_day
from raw_history_index import append_quote_day
from ranking_runtime.tushare_features import _model_universe, _request_error_category, fetch_target_feature_inputs


def load_daily_stock_pool(pool_path, *, pro, signal_date):
    from universe import (
        CSI300_INDEX_CODES, CSI300_POOL_CACHE_MAX_AGE_DAYS,
        _atomic_write_csv, _normalize_pool_frame, load_cached_csi300_pool,
    )

    path = Path(pool_path)
    cache = None
    for candidate in (path, path.with_name("csi300_stock_pool.last_good.csv")):
        try:
            cache = load_cached_csi300_pool(str(candidate))
        except (ValueError, KeyError, OSError):
            continue
        if time.time() - candidate.stat().st_mtime <= CSI300_POOL_CACHE_MAX_AGE_DAYS * 86400:
            if candidate != path:
                from shutil import copy2
                from factor_history import _replace_file
                _replace_file(path, lambda temporary: copy2(candidate, temporary))
            return cache
        break
    day = as_date(signal_date)
    target = day.strftime("%Y%m%d")
    for index in CSI300_INDEX_CODES:
        try:
            weight = pd.DataFrame(pro.index_weight(index_code=index, start_date=target, end_date=target))
            if weight.empty or set(weight["trade_date"].astype(str)) != {target}:
                continue
            stocks = weight.rename(columns={"con_code": "code"})
            frame = _normalize_pool_frame(stocks, source="tushare_index_weight", effective_date=day.isoformat())
        except Exception as error:
            if cache:
                return cache
            raise RuntimeError("target_stock_pool_unavailable:" + _request_error_category(error)) from None
        if cache:
            frame["name"] = frame["code"].map(cache).fillna(frame["name"])
        _atomic_write_csv(frame, str(path))
        return dict(zip(frame["code"], frame["name"]))
    if cache:
        return cache
    raise RuntimeError("target_stock_pool_unavailable")


def _quotes_for_day(pro, target, pool, basic, flow):
    stocks = {to_ts_code(code) for code in pool}
    basic = basic.loc[basic["ts_code"].isin(stocks)]
    expected = set(basic["ts_code"])
    if not expected or not pd.to_numeric(basic["close"], errors="coerce").gt(0).all():
        raise ValueError("target_traded_universe_invalid_prices")
    if not expected.issubset(flow["ts_code"]):
        raise ValueError("target_feature_incomplete:moneyflow")
    def fetch(name, fields):
        try:
            frame = pd.DataFrame(getattr(pro, name)(trade_date=target, fields=fields))
        except Exception as error:
            raise RuntimeError(f"target_input_request_failed:{name}:{_request_error_category(error)}") from None
        if not set(fields.split(",")) <= set(frame) or set(frame["trade_date"].astype(str)) != {target}:
            raise ValueError(f"incomplete_target_input:{name}")
        selected = frame.loc[frame["ts_code"].isin(stocks)].copy()
        if selected["ts_code"].duplicated().any():
            raise ValueError(f"duplicate_target_input:{name}")
        return selected

    daily = fetch("daily", "ts_code,trade_date,open,high,low,close,pct_chg,vol,amount")
    adjustment = fetch("adj_factor", "ts_code,trade_date,adj_factor")
    if set(daily["ts_code"]) != expected:
        raise ValueError("incomplete_target_price_universe")
    data = daily.merge(basic[["ts_code", "turnover_rate"]], on="ts_code", validate="one_to_one")
    data = data.merge(adjustment[["ts_code", "adj_factor"]], on="ts_code", how="left", validate="one_to_one")
    prices = ["open", "close", "high", "low", "adj_factor"]
    for col in [*prices, "vol", "amount", "pct_chg", "turnover_rate"]:
        data[col] = pd.to_numeric(data[col], errors="coerce")
    if not np.isfinite(data[prices]).all().all() or not data[prices].gt(0).all().all():
        raise ValueError("invalid_target_prices_or_adjustment")
    if not np.isfinite(data[["vol", "amount", "pct_chg"]]).all().all():
        raise ValueError("invalid_target_volume_or_return")
    data = data.rename(columns={"vol": "volume", "turnover_rate": "turnover"})
    data["turnover"] = data["turnover"].fillna(0.0)
    data["date"] = pd.to_datetime(target, format="%Y%m%d")
    data["code"] = data["ts_code"].str[:6]
    data["name"] = data["code"].map(pool)
    data["vwap"] = data["amount"] * 1000.0 / (data["volume"] * 100.0 + EPS)
    data.loc[~np.isfinite(data["vwap"]) | data["volume"].le(0), "vwap"] = data["close"]
    return data.loc[:, RAW_CACHE_COLUMNS].sort_values("code").reset_index(drop=True)


def download_market_day(*, pro, signal_date, stock_pool, feature_dir, raw_path, paper_path, source="daily_update"):
    """Return traded codes, OHLC and five source frames for the same target day's DB transaction."""
    day = as_date(signal_date)
    target = day.strftime("%Y%m%d")
    directory = Path(feature_dir)
    sources = ("daily_basic", "moneyflow", "index_daily", "margin_detail", "moneyflow_hsgt")
    for name in sources:
        path = directory / f"{name}.csv"
        if not tushare_cache.uses_partitions(path):
            tushare_cache.seed_partitions(path, path)
    universe = _model_universe(directory, set(stock_pool))
    frames = fetch_target_feature_inputs(pro, target, universe)
    quotes = _quotes_for_day(pro, target, stock_pool, frames["daily_basic"], frames["moneyflow"])
    for name, frame in frames.items():
        keys = ["trade_date"] if name == "moneyflow_hsgt" else ["ts_code", "trade_date"]
        tushare_cache.upsert_partitions(directory / f"{name}.csv", frame, keys, replace_date=target)
    append_quote_day(Path(raw_path), quotes, stock_pool, day)
    append_paper_day(Path(paper_path), quotes, day.isoformat(), source=source)
    return set(quotes["code"]), quotes, frames
