"""Verify the real raw sync and the bounded Alpha158 inputs against the full quote path."""
from contextlib import contextmanager
import os
import numpy as np
import pandas as pd

from core.alpha158_contract import FEATURE_COLUMNS
from daily_incremental_update import merge_raw_data, normalize_raw_data
from factor_history_stream import iter_stock_history, sync_factor_history_streamed
from factor_storage import StockQuoteWindow, refresh_alpha158_stocks
from raw_history_index import build_index, changed_windows, index_path, read_index


class MemoryFactorWriter:
    def __init__(self):
        self.hashes = {}
        self.values = {}
        self.queries = []

    @contextmanager
    def update(self, day):
        yield self

    def fingerprints(self, code, *, since=None):
        self.queries.append((code, since))
        return {day: h for (stock, day), h in self.hashes.items() if stock == code and (since is None or day >= since)}

    def stage(self, frame, hashes):
        for _, row in frame.iterrows():
            day = row.date.date()
            key = row.code, day
            self.hashes[key] = hashes[day]
            self.values[key] = row[list(FEATURE_COLUMNS)].to_numpy(dtype=float)

    def finish(self):
        return {}


def test_indexed_regular_day_and_correction_match_full_refresh(tmp_path):
    pool = {'000001': '示例,证券', '000002': '证券二'}
    days = pd.bdate_range('2025-10-01', periods=154)
    raw = []
    for i, code in enumerate(pool):
        for j, day in enumerate(days):
            price = 15.0 + j / 11.0 + np.sin(j)
            raw.append({'date': day, 'code': code, 'name': pool[code], 'open': price, 'close': price + 1,
                        'high': price + 2, 'low': price - 1, 'volume': 1000. + i + j,
                        'amount': 1e4 + j * 23, 'pct_chg': 1. + j / 24, 'vwap': price + .5,
                        'turnover': 2., 'adj_factor': 1.0})
    quotes = pd.DataFrame(raw)
    class Calendar:
        def trade_cal(self, *, end_date, **kw):
            selected = days[days <= pd.Timestamp(end_date)]
            return pd.DataFrame({'cal_date': selected.strftime('%Y%m%d'), 'is_open': '1'})

    def fetch(*, trade_dates, **kw):
        result = quotes.loc[quotes.date.dt.strftime('%Y%m%d').isin(trade_dates)].copy()
        result.attrs['completed_trade_dates'] = list(trade_dates)
        return result

    def download(path, day):
        return sync_factor_history_streamed(
            pro=Calendar(), token='fixture', stock_pool=pool, as_of=day, raw_path=path,
            source_paths=[], fetcher=fetch, normalize=normalize_raw_data, merge=merge_raw_data,
            indexed=True,
        )[1]

    previous = tmp_path/'old'/'raw.csv'
    initial_day = days[-3]
    download(previous, initial_day)
    old_hash = previous.read_bytes()
    actual, reference = MemoryFactorWriter(), MemoryFactorWriter()
    for store in (actual, reference):
        refresh_alpha158_stocks(iter_stock_history(previous), as_of=initial_day, store=store)
    stage = tmp_path/'next'/'raw.csv'
    stage.parent.mkdir()
    for source in [previous, index_path(previous), previous.with_suffix('.alpha158-coverage.json')]:
        os.link(source, stage.parent/source.name)

    def check_update(day, dirty_day, affected):
        output = download(stage, day)
        assert output['history_merge_mode'] == 'indexed_tail'
        assert output['old_quote_rows_decoded'] == 9 * len(pool)
        with read_index(stage) as (db, meta):
            assert meta['base_signal'] == str(days[days.get_loc(day)-1].date())
            windows = list(changed_windows(stage, db, day.date()))
        short = [StockQuoteWindow(group, earliest) for group, earliest in windows]
        expected_earliest = {code: (dirty_day.date() if code in affected else day.date()) for code in pool}
        assert {w.quotes.code.iloc[0]: w.first_output for w in short} == expected_earliest
        actual.queries.clear()
        stats = refresh_alpha158_stocks(short, as_of=day, store=actual)
        assert all(since == expected_earliest[code] for code, since in actual.queries)
        refresh_alpha158_stocks(iter_stock_history(stage), as_of=day, store=reference)
        assert actual.hashes == reference.hashes
        for key in actual.values:
            np.testing.assert_array_equal(actual.values[key], reference.values[key])
        return stats

    stats = check_update(days[-2], days[-2], set(pool))
    assert stats['raw_quote_rows_read'] == stats['calculation_input_rows'] == 2*61
    assert stats['calculated_rows'] == 2
    assert previous.read_bytes() == old_hash
    # Only one stock is revised three observations before the new output.
    quotes.loc[(quotes.code=='000001') & (quotes.date==days[-4]), 'close'] += .75
    stats = check_update(days[-1], days[-4], {'000001'})
    assert stats['raw_quote_rows_read'] == 64 + 61
    assert stats['calculated_rows'] == 5
    # A failed DB commit can retry the same stage after its files were already written.
    download(stage, days[-1])
    with read_index(stage) as (db, meta):
        assert meta['base_signal'] == str(days[-2].date())
        assert [dirty for _, dirty in changed_windows(stage, db, days[-1].date())] == [days[-4].date(), days[-1].date()]

    expected = normalize_raw_data(quotes, pool)
    saved = pd.concat(list(iter_stock_history(stage)), ignore_index=True)
    saved['date'] = pd.to_datetime(saved.date)
    pd.testing.assert_frame_equal(saved, expected[saved.columns], check_dtype=False, check_exact=True)


def test_warmup_counts_usable_rows_in_legacy_quotes(tmp_path):
    code = '000001'
    days = pd.bdate_range('2026-01-01', periods=70)
    frame = pd.DataFrame({
        'date': days, 'code': code, 'name': '样本', 'open': 10., 'close': 10.,
        'high': 11., 'low': 9., 'volume': 1000., 'vwap': 10.,
    })
    frame.loc[[30, 42], 'volume'] = np.nan
    raw = tmp_path / 'quotes.csv'
    frame.to_csv(raw, index=False)
    target = days[-1].date()
    build_index(raw, {code: '样本'}, target)
    with read_index(raw) as (db, _):
        [(quotes, dirty)] = changed_windows(raw, db, target)
    assert dirty == target
    assert len(quotes) == 63
    assert quotes.volume.notna().sum() == 61
