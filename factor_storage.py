"""日更 Alpha158 增量计算与数据库读取；纯计算训练接口仍由 factor_provider 提供。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
from pathlib import Path
import numpy as np
import pandas as pd

from alpha158 import add_alpha158_for_one_stock, add_future_score_label
from core.alpha158_contract import (
    FEATURE_COLUMNS, RAW_COLUMNS, CONTEXT_COLUMNS, LOOKBACK_ROWS,
    as_date, retention_cutoff,
)
from config import PRED_HORIZON
from database.alpha158_store import Alpha158Store


@dataclass
class StockQuoteWindow:
    """Raw warmup observations plus the first date eligible to write."""
    quotes: pd.DataFrame
    first_output: date


def dependency_hashes(group: pd.DataFrame, *, since: date | None = None) -> dict:
    """指纹包含本行及前 60 行；历史修订会使受影响的后续窗口失效。"""
    columns = ['date', 'code', *RAW_COLUMNS]
    values = pd.util.hash_pandas_object(group[columns], index=False).to_numpy(dtype='<u8')
    metadata = [name for name in CONTEXT_COLUMNS if name in group and name not in ('ret_5', 'ret_20', 'vol_20', 'drawdown_20')]
    meta_frame = group[metadata].copy()
    for key in metadata:
        if key != 'name':
            meta_frame[key] = pd.to_numeric(meta_frame[key], errors='coerce').astype('float64')
    row_meta = pd.util.hash_pandas_object(meta_frame, index=False).to_numpy(dtype='<u8')
    return {as_date(day): hashlib.sha256(
        values[max(0, index - LOOKBACK_ROWS):index + 1].tobytes() + row_meta[index:index + 1].tobytes()
    ).hexdigest() for index, day in enumerate(group['date']) if since is None or day.date() >= since}


def refresh_alpha158(raw_data: pd.DataFrame, *, as_of: object, store=None) -> dict:
    """Compatibility entry for callers that already hold a complete frame."""
    from factor_provider import _normalise_raw
    raw = _normalise_raw(raw_data)
    return refresh_alpha158_stocks((group for _, group in raw.groupby('code', sort=True)),
                                   as_of=as_of, store=store)


def refresh_alpha158_stocks(stock_frames, *, as_of: object, store=None) -> dict:
    """Consume stock frames or an indexed raw cache under the factor writer's watermark lock."""
    from factor_provider import _normalise_raw
    if len(FEATURE_COLUMNS) != 158:
        raise ValueError('alpha158_contract_requires_158_columns')
    day = as_date(as_of)
    cutoff = retention_cutoff(day)
    repository = store if store is not None else Alpha158Store()
    input_rows, calculated_rows, reused_rows, quote_rows = 0, 0, 0, 0
    seen, target_present = set(), False
    with repository.update(day) as writer:
        if isinstance(stock_frames, Path):
            from raw_history_index import quote_windows
            windows = quote_windows(stock_frames, day, writer.previous_signal)
            stock_frames = (StockQuoteWindow(group, dirty) if dirty else group for group, dirty in windows)
        for item in stock_frames:
            first_output = item.first_output if isinstance(item, StockQuoteWindow) else None
            frame = item.quotes if isinstance(item, StockQuoteWindow) else item
            quote_rows += len(frame)
            group = _normalise_raw(frame)
            group = group.loc[group['date'].dt.date <= day].drop_duplicates(['code', 'date'], keep='last').copy()
            if group.empty:
                continue
            codes = group['code'].unique()
            if len(codes) != 1 or str(codes[0]) in seen:
                raise ValueError('alpha158_requires_unique_stock_partitions')
            code = str(codes[0])
            seen.add(code)
            group = group.sort_values('date').reset_index(drop=True)
            group[list(RAW_COLUMNS)] = group[list(RAW_COLUMNS)].astype('float64')
            if not np.isfinite(group[list(RAW_COLUMNS)].to_numpy()).all():
                raise ValueError('alpha158_nonfinite_raw_input')
            target_present = target_present or group['date'].max().date() == day
            fingerprints = dependency_hashes(group, since=first_output)
            stored = writer.fingerprints(code, since=first_output) if first_output else writer.fingerprints(code)
            group_dates = list(group['date'].dt.date)
            eligible_from = max(cutoff, first_output) if first_output else cutoff
            eligible = [index for index, day_value in enumerate(group_dates) if day_value >= eligible_from]
            dirty = [index for index in eligible if stored.get(group_dates[index]) != fingerprints[group_dates[index]]]
            reused_rows += len(eligible) - len(dirty)
            if not dirty:
                continue
            # 相邻依赖区间合并，既不遗漏修订影响，也不每日重算五年历史。
            ranges = []
            for index in dirty:
                left = max(0, index - LOOKBACK_ROWS)
                if ranges and left <= ranges[-1][1] + 1:
                    ranges[-1][1] = index
                    ranges[-1][2].append(index)
                else:
                    ranges.append([left, index, [index]])
            for left, right, indices in ranges:
                part = group.iloc[left:right + 1].copy()
                input_rows += len(part)
                computed = add_alpha158_for_one_stock(part).replace([np.inf, -np.inf], np.nan)
                dates = set(group.iloc[indices]['date'])
                changed = computed.loc[computed['date'].isin(dates)]
                writer.stage(changed, fingerprints)
                calculated_rows += len(changed)
        if not target_present:
            raise RuntimeError('alpha158_target_date_missing_no_prune')
        stats = writer.finish()
    return {**stats, 'calculated_rows': calculated_rows, 'calculation_input_rows': input_rows,
            'raw_quote_rows_read': quote_rows, 'reused_rows': reused_rows}


def refresh_daily_alpha158(conn, schema, signal_date, stock_codes):
    """Read one SQL raw-quote window per stock and persist only its signal-day factors."""
    from psycopg import sql
    from database.alpha158_store import _Writer
    from database.daily_quote_store import daily_quote_windows

    day = as_date(signal_date)
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', ('alpha158:' + schema,))
    table, state = (sql.Identifier(schema, name) for name in ('alpha158_daily', 'alpha158_state'))
    if not conn.execute('SELECT to_regclass(%s) AS name', (schema + '.alpha158_state',)).fetchone()['name']:
        table, state = Alpha158Store.ensure_source_tables(conn, schema)
    writer = _Writer(conn, table, state, day)
    read = 0
    for group in daily_quote_windows(conn, schema, day, stock_codes):
        if not np.isfinite(group[list(RAW_COLUMNS)].to_numpy()).all():
            raise ValueError('alpha158_nonfinite_raw_input')
        read += len(group)
        row = add_alpha158_for_one_stock(group).tail(1).replace([np.inf, -np.inf], np.nan)
        writer.stage(row, dependency_hashes(group, since=day))
    result = writer.finish()
    return {**result, 'calculated_rows': writer.written, 'calculation_input_rows': read,
            'raw_quote_rows_read': read, 'reused_rows': 0}


def load_stored_alpha158(*, recent_trading_days: int | None = 120, end_date: object | None = None,
                         stock_codes: list[str] | None = None, store=None) -> pd.DataFrame:
    """因子值只从数据库读取；需要的未来标签在返回时计算，不写进因子表。"""
    repository = store if store is not None else Alpha158Store()
    data = repository.read(recent_trading_days=recent_trading_days, end_date=end_date, stock_codes=stock_codes)
    if data.empty:
        raise RuntimeError('alpha158_not_initialized_run_daily_update_first')
    data = data.sort_values(['code', 'date']).reset_index(drop=True)
    close = pd.to_numeric(data['close'], errors='coerce')
    data['future_5d_ret'] = close.groupby(data['code']).shift(-PRED_HORIZON) / close - 1
    data['future_5d_up'] = (data['future_5d_ret'] > 0).astype(int)
    return add_future_score_label(data)
