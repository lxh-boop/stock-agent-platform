from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest

from application.support import ranking_ohlc
from application.web_read_service import WebReadApplicationService


@pytest.fixture(autouse=True)
def empty_cache():
    ranking_ohlc._CACHE.clear()
    yield
    ranking_ohlc._CACHE.clear()


def write_market(path, close=10):
    pd.DataFrame([
        dict(code='000001.SZ', date='20261126', open=9, high=11, low=8, close=99),
        dict(code='000001.SZ', date='2026-11-27', open=9, high=11, low=8, close=close),
        dict(code='600519', date='20261127', open=19, high=21, low=18, close=20),
    ]).to_csv(path, index=False)


def test_slice_matches_legacy_join_and_reloads_replaced_snapshot(tmp_path):
    path = tmp_path / 'market.csv'
    write_market(path)
    frame = pd.DataFrame([dict(code='000001', date='20261127'),
                          dict(code='600519.SH', date='2026-11-27'),
                          dict(code='000002', date='2026-11-27', close=7)])
    old = WebReadApplicationService()
    old.load_signal_ohlc_data = lambda dates=None: pd.read_csv(path, dtype={'code': str})
    new = WebReadApplicationService()
    new.load_signal_ohlc_data = lambda dates=None: ranking_ohlc.load_ohlc_slice(path, dates)
    pd.testing.assert_frame_equal(old._attach_signal_date_ohlc(frame), new._attach_signal_date_ohlc(frame))
    result = ranking_ohlc.load_ohlc_slice(path, ('2026-11-27',))
    assert len(result) == 2
    result.loc[:, 'close'] = -1
    assert ranking_ohlc.load_ohlc_slice(path, ('2026-11-27',)).iloc[0]['close'] == 10
    replacement = tmp_path / 'new.csv'
    write_market(replacement, close=12)
    replacement.replace(path)
    assert ranking_ohlc.load_ohlc_slice(path, ('2026-11-27',)).iloc[0]['close'] == 12


def test_eight_cold_readers_share_one_read_and_paths_stay_isolated(tmp_path, monkeypatch):
    path = tmp_path / 'shared.csv'
    private = tmp_path / 'private.csv'
    write_market(path)
    write_market(private, close=42)
    original = pd.read_csv
    calls = []

    def read(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(pd, 'read_csv', read)
    with ThreadPoolExecutor(max_workers=8) as pool:
        frames = list(pool.map(lambda _: ranking_ohlc.load_ohlc_slice(path, ('2026-11-27',)), range(8)))
    assert len(calls) == 1
    assert all(f.iloc[0]['close'] == 10 for f in frames)
    assert ranking_ohlc.load_ohlc_slice(private, ('2026-11-27',)).iloc[0]['close'] == 42
    assert len(calls) == 2


def test_cache_is_bounded_and_absent_columns_keep_fallback(tmp_path):
    for i in range(7):
        path = tmp_path / f'{i}.csv'
        write_market(path)
        ranking_ohlc.load_ohlc_slice(path, ('2026-11-27',))
    assert len(ranking_ohlc._CACHE) == 4
    path = tmp_path / 'missing.csv'
    assert ranking_ohlc.load_ohlc_slice(path, ('2026-11-27',)).empty
    pd.DataFrame([{'code': '000001', 'date': '20261127', 'close': 10}]).to_csv(path, index=False)
    assert ranking_ohlc.load_ohlc_slice(path, ('2026-11-27',)).empty
