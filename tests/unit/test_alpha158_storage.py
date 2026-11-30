"""无需网络/数据库的因子算法、窗口、补数与失败保护测试。"""
from __future__ import annotations
from contextlib import contextmanager
from copy import deepcopy
from datetime import date
import json
import numpy as np
import pandas as pd
import pytest

from core.alpha158_contract import FEATURE_COLUMNS, LOOKBACK_ROWS, retention_cutoff
from factor_storage import refresh_alpha158, load_stored_alpha158
from factor_provider import build_alpha158
from factor_history import sync_factor_raw_history


def raw_frame(n=180, start='2025-01-01', codes=('000001',)):
    frames = []
    for index, code in enumerate(codes):
        rng = np.random.default_rng(42 + index)
        close = 10 + rng.normal(0, .1, n).cumsum()
        frames.append(pd.DataFrame({'date': pd.bdate_range(start, periods=n), 'code': code, 'name': code,
            'open': close * .99, 'high': close * 1.02, 'low': close * .98, 'close': close,
            'volume': rng.integers(1000, 9000, n).astype(float), 'vwap': close * 1.001, 'amount': close * 5000}))
    return pd.concat(frames, ignore_index=True)


class MemoryStore:
    def __init__(self):
        self.rows, self.asof, self.cutoff = {}, None, None
        self.fail_finish = False
    @contextmanager
    def update(self, asof):
        before = deepcopy((self.rows, self.asof, self.cutoff))
        if self.asof and asof < self.asof:
            raise ValueError('alpha158_stale_signal_date')
        self.day, self.cutoff, self.written = asof, retention_cutoff(asof), 0
        try:
            yield self
        except Exception:
            self.rows, self.asof, self.cutoff = before
            raise
    def fingerprints(self, code):
        return {day: row['hash'] for (stock, day), row in self.rows.items() if stock == code}
    def stage(self, features, hashes):
        for row in features.to_dict('records'):
            day = row['date'].date()
            self.rows[(row['code'], day)] = {'hash': hashes[day], 'row': row}
            self.written += 1
    def finish(self):
        if self.fail_finish:
            raise RuntimeError('injected_failure')
        old = [key for key in self.rows if key[1] < self.cutoff]
        for key in old:
            del self.rows[key]
        self.asof = self.day
        return {'rows_written': self.written, 'rows_deleted': len(old), 'retention_cutoff': str(self.cutoff)}
    def read(self, **kwargs):
        return pd.DataFrame([x['row'] for x in self.rows.values()])


def test_contract_and_calendar_years():
    assert len(FEATURE_COLUMNS) == len(set(FEATURE_COLUMNS)) == 158
    assert retention_cutoff('2026-11-13') == date(2021, 11, 13)
    assert retention_cutoff('2024-02-29') == date(2019, 2, 28)
    assert retention_cutoff('2025-03-01') == date(2020, 3, 1)


def test_incremental_matches_full_and_only_computes_new_rows():
    raw = raw_frame(codes=('000001','000002'))
    day = raw['date'].max()
    store = MemoryStore()
    refresh_alpha158(raw[raw.date < day], as_of=raw[raw.date < day].date.max(), store=store)
    stats = refresh_alpha158(raw, as_of=day, store=store)
    assert stats['rows_written'] == 2
    assert stats['calculation_input_rows'] == 2 * (LOOKBACK_ROWS + 1)
    expected = build_alpha158(raw)
    actual = load_stored_alpha158(store=store)
    expected = expected.sort_values(['code','date']).reset_index(drop=True)
    np.testing.assert_allclose(actual[list(FEATURE_COLUMNS)], expected[list(FEATURE_COLUMNS)], rtol=1e-8, atol=1e-8, equal_nan=True)
    assert refresh_alpha158(raw, as_of=day, store=store)['rows_written'] == 0


def test_historical_correction_invalidates_only_dependent_windows():
    raw = raw_frame(n=180)
    store = MemoryStore()
    refresh_alpha158(raw, as_of=raw.date.max(), store=store)
    corrected = raw.copy()
    corrected.loc[80, 'close'] += 1
    stats = refresh_alpha158(corrected, as_of=raw.date.max(), store=store)
    assert stats['rows_written'] == LOOKBACK_ROWS + 1
    expected = build_alpha158(corrected)
    actual = load_stored_alpha158(store=store)
    np.testing.assert_allclose(actual[list(FEATURE_COLUMNS)], expected[list(FEATURE_COLUMNS)], rtol=1e-7, atol=1e-7, equal_nan=True)


def test_prune_boundary_and_failed_write_preserve_previous_data():
    raw = raw_frame(n=180, start='2021-01-01')
    store = MemoryStore()
    refresh_alpha158(raw, as_of=raw.date.max(), store=store)
    latest = raw.iloc[[-1]].assign(date=pd.Timestamp('2026-11-13'))
    next_raw = pd.concat([raw, latest], ignore_index=True)
    before = deepcopy(store.rows)
    store.fail_finish = True
    with pytest.raises(RuntimeError, match='injected_failure'):
        refresh_alpha158(next_raw, as_of='2026-11-13', store=store)
    assert set(before) == set(store.rows)
    store.fail_finish = False
    stats = refresh_alpha158(next_raw, as_of='2026-11-13', store=store)
    assert stats['rows_deleted'] == len(raw)
    assert min(day for _, day in store.rows) >= date(2021,11,13)


def test_invalid_or_missing_latest_data_never_prunes():
    raw = raw_frame()
    store = MemoryStore()
    refresh_alpha158(raw, as_of=raw.date.max(), store=store)
    before = set(store.rows)
    with pytest.raises(RuntimeError, match='missing_no_prune'):
        refresh_alpha158(raw, as_of=raw.date.max() + pd.Timedelta(days=1), store=store)
    assert set(store.rows) == before
    with pytest.raises(ValueError, match='stale_signal'):
        refresh_alpha158(raw, as_of=raw.date.iloc[-2], store=store)


def test_changed_future_data_cannot_change_past_factors():
    raw = raw_frame()
    one, two = MemoryStore(), MemoryStore()
    day = raw.date.iloc[120]
    refresh_alpha158(raw, as_of=day, store=one)
    raw.loc[raw.date > day, 'close'] *= 10
    refresh_alpha158(raw, as_of=day, store=two)
    np.testing.assert_allclose(load_stored_alpha158(store=one)[list(FEATURE_COLUMNS)],
                               load_stored_alpha158(store=two)[list(FEATURE_COLUMNS)], equal_nan=True)


def test_gap_dates_are_inserted_and_database_read_does_not_recompute(monkeypatch):
    raw, store = raw_frame(), MemoryStore()
    refresh_alpha158(raw.drop(index=100), as_of=raw.date.max(), store=store)
    stats = refresh_alpha158(raw, as_of=raw.date.max(), store=store)
    assert stats['rows_written'] == 61  # 新增行及其后 60 行依赖窗口。
    import alpha158
    monkeypatch.setattr(alpha158, 'add_alpha158_features', lambda *a: pytest.fail('unexpected recompute'))
    assert len(load_stored_alpha158(store=store)) == len(raw)


def test_history_checkpoint_and_missing_batch_protection(tmp_path):
    raw = raw_frame(n=20)
    days = list(raw.date.dt.strftime('%Y%m%d'))
    class Pro:
        def trade_cal(self, **kwargs):
            return pd.DataFrame({'cal_date':days,'is_open':1})
    calls = []
    def fetcher(**kwargs):
        calls.append(kwargs['trade_dates'])
        assert kwargs['require_complete']
        result = raw[raw.date.dt.strftime('%Y%m%d').isin(kwargs['trade_dates'])].copy()
        result.attrs['completed_trade_dates'] = kwargs['trade_dates']
        return result
    def merge(old, new, pool):
        return pd.concat([old,new]).drop_duplicates(['date','code'],keep='last').sort_values(['code','date'])
    args = dict(pro=Pro(), token='test-token', stock_pool={'000001':'test'}, as_of=raw.date.max(),
                raw_path=tmp_path/'raw.csv', fetcher=fetcher, normalize=lambda f,p:f, merge=merge, batch_size=7)
    result, stats = sync_factor_raw_history(old_raw=pd.DataFrame(), **args)
    assert stats['requested_dates'] == 20
    assert len(calls) == 3
    assert 'test-token' not in (tmp_path/'raw.alpha158-coverage.json').read_text()
    calls.clear()
    result, stats = sync_factor_raw_history(old_raw=result, **args)
    assert stats['requested_dates'] == 10
    args['fetcher'] = lambda **kwargs: pd.DataFrame()
    with pytest.raises(RuntimeError, match='incomplete_batch'):
        sync_factor_raw_history(old_raw=result, **args)


def test_live_store_requires_authenticated_scope():
    from core.user_scope import user_scope, system_scope
    from database.alpha158_store import Alpha158Store
    with system_scope(), pytest.raises(ValueError, match='authenticated_user'):
        Alpha158Store()
    with user_scope('alice'):
        store = Alpha158Store()
    with user_scope('bob'), pytest.raises(ValueError, match='owner_mismatch'):
        store.read()


def test_strict_downloader_rejects_partial_dates(monkeypatch):
    import data_tushare as module
    monkeypatch.setattr(module, 'init_tushare_pro', lambda _: object())
    monkeypatch.setattr(module, 'resolve_daily_data_end_date', lambda **kwargs: ('20261113','test'))
    monkeypatch.setattr(module, '_fetch_one_trade_date_daily_fast', lambda **kwargs: (kwargs['trade_date'],pd.DataFrame(),'empty_daily'))
    with pytest.raises(RuntimeError, match='下载不完整'):
        module.fetch_stock_pool_recent_daily_fast('test',stock_pool={'000001':'test'},
            end_date='20261113', trade_dates=['20261113'], require_complete=True,
            max_workers=1, sleep_seconds=0)
    monkeypatch.setattr(module, '_fetch_one_trade_date_daily_fast', lambda **kwargs: (kwargs['trade_date'],pd.DataFrame(),'empty_stock_pool'))
    result = module.fetch_stock_pool_recent_daily_fast('test',stock_pool={'000001':'test'},
        end_date='20261113', trade_dates=['20261113'], require_complete=True,
        max_workers=1, sleep_seconds=0)
    assert result.empty and result.attrs['completed_trade_dates'] == ['20261113']


def test_oldest_retained_day_uses_pre_window_raw_history():
    raw, store = raw_frame(n=1600, start='2020-01-01'), MemoryStore()
    day = raw.date.max()
    cutoff = pd.Timestamp(retention_cutoff(day))
    refresh_alpha158(raw, as_of=day, store=store)
    actual = load_stored_alpha158(store=store)
    assert actual.date.min() >= cutoff
    expected = build_alpha158(raw).loc[lambda f:f.date >= cutoff].reset_index(drop=True)
    assert actual.MA60.iloc[0] == pytest.approx(expected.MA60.iloc[0])
    assert not pd.isna(actual.MA60.iloc[0])
    np.testing.assert_allclose(actual[list(FEATURE_COLUMNS)],expected[list(FEATURE_COLUMNS)], rtol=1e-7, atol=1e-7,equal_nan=True)


def test_history_resume_does_not_redownload_committed_batches(tmp_path):
    raw = raw_frame(n=30)
    days = list(raw.date.dt.strftime('%Y%m%d'))
    class Pro:
        def trade_cal(self, **kwargs):
            return pd.DataFrame({'cal_date':days,'is_open':'1'})
    attempts = []
    failed = [False]
    def fetcher(**kwargs):
        attempts.append(kwargs['trade_dates'])
        if len(attempts) == 2 and not failed[0]:
            failed[0] = True
            raise RuntimeError('network_unavailable')
        result = raw[raw.date.dt.strftime('%Y%m%d').isin(kwargs['trade_dates'])].copy()
        result.attrs['completed_trade_dates'] = kwargs['trade_dates']
        return result
    def merge(old,new,pool):
        return pd.concat([old,new]).drop_duplicates(['date','code'],keep='last')
    args=dict(pro=Pro(),token='x',stock_pool={'000001':'x'},as_of=raw.date.max(),
              raw_path=tmp_path/'raw.csv',fetcher=fetcher, normalize=lambda f,p:f,merge=merge,batch_size=10)
    with pytest.raises(RuntimeError,match='network_unavailable'):
        sync_factor_raw_history(old_raw=pd.DataFrame(),**args)
    cached = pd.read_csv(tmp_path/'raw.csv',dtype={'code':str},parse_dates=['date'])
    assert len(cached)==10
    attempts.clear()
    result, stats = sync_factor_raw_history(old_raw=cached,**args)
    assert stats['requested_dates']==20
    assert not set(days[:10]).intersection(day for batch in attempts for day in batch)
    assert len(result)==30


def test_provider_database_error_does_not_silently_recompute(monkeypatch):
    import factor_storage as storage
    from factor_provider import latest_alpha158
    def unavailable():
        raise RuntimeError('database_unavailable')
    monkeypatch.setattr(storage,'Alpha158Store',unavailable)
    with pytest.raises(RuntimeError,match='database_unavailable'):
        latest_alpha158()


def test_streamed_stock_refresh_matches_full_increment_and_revision(tmp_path):
    from factor_history_stream import iter_stock_history
    from factor_storage import refresh_alpha158_stocks
    raw = raw_frame(n=150, codes=('000001', '000002'))
    path = tmp_path / 'sorted.csv'
    raw.sort_values(['code', 'date']).to_csv(path, index=False)
    # Both updates originate from the persisted CSV, as they do in production.
    raw = pd.read_csv(path, dtype={'code': str}, float_precision='round_trip')
    raw['date'] = pd.to_datetime(raw['date'])
    day = raw.date.max()
    store = MemoryStore()
    refresh_alpha158(raw[raw.date < day], as_of=raw[raw.date < day].date.max(), store=store)
    raw.loc[(raw.code == '000001') & (raw.date == raw.date.iloc[80]), 'close'] += .5
    raw.sort_values(['code', 'date']).to_csv(path, index=False)
    groups = list(iter_stock_history(path, chunksize=17))
    assert [g.code.nunique() for g in groups] == [1, 1]
    stats = refresh_alpha158_stocks(iter_stock_history(path, chunksize=17), as_of=day, store=store)
    assert stats['calculated_rows'] == 63  # 61 revision dependents and two new rows.
    expected = build_alpha158(raw).sort_values(['code', 'date']).reset_index(drop=True)
    actual = load_stored_alpha158(store=store)
    np.testing.assert_allclose(actual[list(FEATURE_COLUMNS)], expected[list(FEATURE_COLUMNS)],
                               rtol=1e-7, atol=1e-7, equal_nan=True)
    assert refresh_alpha158_stocks(iter_stock_history(path), as_of=day, store=store)['rows_written'] == 0


def test_stream_failure_rolls_back_earlier_stock_and_rejects_duplicate_partitions():
    from factor_storage import refresh_alpha158_stocks
    raw = raw_frame(n=80, codes=('000001', '000002'))
    store = MemoryStore()
    refresh_alpha158(raw, as_of=raw.date.max(), store=store)
    before = deepcopy(store.rows)

    def broken():
        yield raw[raw.code == '000001'].assign(close=lambda f: f.close + 1)
        raise RuntimeError('stock_read_failed')

    with pytest.raises(RuntimeError, match='stock_read_failed'):
        refresh_alpha158_stocks(broken(), as_of=raw.date.max(), store=store)
    assert {k: v['hash'] for k, v in store.rows.items()} == {k: v['hash'] for k, v in before.items()}
    one = raw[raw.code == '000001']
    with pytest.raises(ValueError, match='unique_stock_partitions'):
        refresh_alpha158_stocks(iter([one, one]), as_of=raw.date.max(), store=store)


def test_streamed_history_checkpoints_resume_and_only_returns_target_day(tmp_path):
    from factor_history_stream import sync_factor_history_streamed, iter_stock_history
    raw = raw_frame(n=30, codes=('000001', '000002'))
    days = sorted(raw.date.dt.strftime('%Y%m%d').unique())

    class Pro:
        def trade_cal(self, **kwargs):
            return pd.DataFrame({'cal_date': days, 'is_open': '1'})

    calls, failed = [], [False]

    def fetcher(**kwargs):
        calls.append(kwargs['trade_dates'])
        if len(calls) == 2 and not failed[0]:
            failed[0] = True
            raise RuntimeError('download_failed')
        result = raw[raw.date.dt.strftime('%Y%m%d').isin(kwargs['trade_dates'])].copy()
        result.attrs['completed_trade_dates'] = kwargs['trade_dates']
        return result

    def normalize(frame, pool):
        frame = frame.copy()
        frame['date'] = pd.to_datetime(frame['date'])
        return frame

    def merge(old, new, pool):
        return normalize(pd.concat([old, new]).drop_duplicates(['date', 'code'], keep='last'), pool).sort_values(['code', 'date'])

    args = dict(pro=Pro(), token='private-test-token', stock_pool={'000001': 'a', '000002': 'b'},
                as_of=raw.date.max(), raw_path=tmp_path/'raw.csv', source_paths=[],
                fetcher=fetcher, normalize=normalize, merge=merge, batch_size=10, chunksize=7)
    with pytest.raises(RuntimeError, match='download_failed'):
        sync_factor_history_streamed(**args)
    assert len(pd.read_csv(args['raw_path'])) == 20
    calls.clear()
    current, stats = sync_factor_history_streamed(**args)
    assert len(current) == 2 and current.date.nunique() == 1
    assert stats['requested_dates'] == 20
    assert not set(days[:10]).intersection(day for batch in calls for day in batch)
    groups = list(iter_stock_history(args['raw_path'], chunksize=7))
    assert len(groups) == 2 and all(len(g) == 30 for g in groups)
    assert not list(tmp_path.glob('.stock-history-*'))
    assert 'private-test-token' not in args['raw_path'].with_suffix('.alpha158-coverage.json').read_text()
    calls.clear()
    _, stats = sync_factor_history_streamed(**args)
    assert stats['requested_dates'] == 10
    previous = args['raw_path'].read_bytes()
    args['fetcher'] = lambda **kw: pd.DataFrame()
    with pytest.raises(RuntimeError, match='incomplete_batch'):
        sync_factor_history_streamed(**args)
    assert args['raw_path'].read_bytes() == previous


@pytest.mark.parametrize('layout', ['sorted', 'date_order', 'empty'])
def test_stream_merge_matches_full_merge_with_revisions_and_universe_changes(tmp_path, layout):
    from factor_history_stream import sync_factor_history_streamed, iter_stock_history
    raw = raw_frame(n=25, codes=('000001', '000002', '000003'))
    days = sorted(raw.date.dt.strftime('%Y%m%d').unique())
    pool = {'000001': 'renamed', '000003': 'third'}  # Drop 000002, add 000003.
    old = raw.loc[(raw.code != '000003') & (raw.date < raw.date.max())].copy()
    cache = tmp_path / 'raw.csv'
    if layout == 'date_order':
        old = old.sort_values(['date', 'code'])
    if layout == 'empty':
        old = old.iloc[:0]
    old.to_csv(cache, index=False)
    revised = raw.copy()
    revised.loc[(revised.code == '000001') & (revised.date == raw.date.iloc[-3]), 'close'] += .75

    class Pro:
        def trade_cal(self, **kwargs):
            return pd.DataFrame({'cal_date': days, 'is_open': '1'})

    def normalize(frame, stock_pool):
        frame = frame.loc[frame.code.isin(stock_pool)].copy()
        frame['date'] = pd.to_datetime(frame['date'])
        frame['name'] = frame.code.map(stock_pool)
        return frame.sort_values(['code', 'date']).reset_index(drop=True)

    def merge(previous, incoming, stock_pool):
        combined = pd.concat([previous, incoming], ignore_index=True)
        combined['date'] = pd.to_datetime(combined['date'])
        return normalize(combined.drop_duplicates(['code', 'date'], keep='last'), stock_pool)

    def fetcher(**kwargs):
        result = revised.loc[revised.date.dt.strftime('%Y%m%d').isin(kwargs['trade_dates'])].copy()
        result.attrs['completed_trade_dates'] = kwargs['trade_dates']
        return result

    args = dict(pro=Pro(), token='offline', stock_pool=pool, as_of=raw.date.max(), raw_path=cache,
                source_paths=[], fetcher=fetcher, normalize=normalize, merge=merge, chunksize=9, batch_size=7)
    current, stats = sync_factor_history_streamed(**args)
    actual = pd.concat(list(iter_stock_history(cache, chunksize=9)), ignore_index=True)
    expected = normalize(revised, pool)
    actual['date'] = pd.to_datetime(actual['date'])
    pd.testing.assert_frame_equal(actual[expected.columns], expected, check_dtype=False, rtol=1e-12)
    assert len(current) == 2
    assert stats['history_merge_mode'] == ('legacy_partition' if layout == 'date_order' else 'sorted_stream')
    before = cache.read_bytes()
    _, repeated = sync_factor_history_streamed(**args)
    assert repeated['history_merge_mode'] == 'sorted_stream'
    assert repeated['requested_dates'] == 10
    assert cache.read_bytes() == before

    # A later stock failing must not publish a half-written cache or advance coverage.
    coverage = cache.with_suffix('.alpha158-coverage.json').read_bytes()
    def fail_second(previous, incoming, stock_pool):
        frame = merge(previous, incoming, stock_pool)
        if frame.code.iloc[0] == '000003':
            raise RuntimeError('stock_merge_failed')
        return frame
    with pytest.raises(RuntimeError, match='stock_merge_failed'):
        sync_factor_history_streamed(**{**args, 'merge': fail_second})
    assert cache.read_bytes() == before
    assert cache.with_suffix('.alpha158-coverage.json').read_bytes() == coverage
    assert not list(tmp_path.glob('.stock-history-*'))
