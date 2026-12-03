"""Run the quote-to-Alpha158 release path against an isolated PostgreSQL instance."""
import pandas as pd
from psycopg import sql

import daily_incremental_update as daily
from application.shared_market_publication import _quotes_and_histories, _ReleaseFactorStore
from core.user_scope import user_schema, user_scope
from daily_incremental_update import merge_raw_data, normalize_raw_data
from database.alpha158_store import Alpha158Store
from database.connection import get_connection
from factor_history_stream import sync_factor_history_streamed
from factor_storage import refresh_alpha158_stocks


def test_release_bounds_alpha_and_backfills_when_watermark_missing(
    isolated_postgres_schema, monkeypatch, tmp_path,
):
    owner = 'inc_quotes_fixture'
    schema = user_schema(owner)
    pool = {'000001': '样本股'}
    code, name = next(iter(pool.items()))
    days = pd.bdate_range('2026-01-01', periods=122)
    prices = pd.Series(range(10, 10 + len(days)), dtype=float)
    source = pd.DataFrame({
        'date': days, 'code': code, 'name': name, 'open': prices, 'close': prices,
        'low': prices - 1, 'high': prices + 1, 'volume': 1000., 'amount': 10000.,
        'pct_chg': 1., 'vwap': prices, 'turnover': .1, 'adj_factor': 1.,
    })
    path = tmp_path / 'raw.csv'
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'personal')

    class Calendar:
        def trade_cal(self, *, end_date, **_):
            dates = days[days <= pd.Timestamp(end_date)].strftime('%Y%m%d')
            return pd.DataFrame({'cal_date': dates, 'is_open': '1'})

    def fetch(*, trade_dates, **_):
        rows = source[source.date.dt.strftime('%Y%m%d').isin(trade_dates)].copy()
        rows.attrs['completed_trade_dates'] = trade_dates
        return rows

    monkeypatch.setattr(daily, 'get_stock_pool', lambda **_: pool)
    monkeypatch.setattr(daily, 'init_tushare_pro', lambda _: Calendar())
    monkeypatch.setattr(daily, 'fetch_stock_pool_recent_daily_fast', fetch)
    for attr in ('LATEST_RAW_DATA_PATH', 'RAW_DATA_PATH', 'TRAIN_RAW_DATA_PATH'):
        monkeypatch.setattr(daily, attr, tmp_path / (attr + '.csv'))

    def publish(day):
        signal = day.date().isoformat()
        sync_factor_history_streamed(
            pro=Calendar(), token='fixture', stock_pool=pool, as_of=signal, raw_path=path,
            source_paths=[], fetcher=fetch, normalize=normalize_raw_data, merge=merge_raw_data,
            indexed=True,
        )
        with get_connection(scoped=False) as conn:
            shared = refresh_alpha158_stocks(
                _quotes_and_histories(conn, schema, path, signal), as_of=day,
                store=_ReleaseFactorStore(conn, schema),
            )
        with user_scope(owner + '_personal'):
            context, _, _, _ = daily.prepare_incremental_ranking_data('fixture', signal_date=signal)
            personal = context.attrs['alpha158_storage']
        return shared, personal

    for account in (owner, owner + '_personal'):
        with user_scope(account):
            Alpha158Store().read()
            with get_connection() as conn:
                for table in ('alpha158_state', 'alpha158_daily', 'market_data_daily'):
                    conn.execute(sql.SQL('TRUNCATE {}').format(sql.Identifier(user_schema(account), table)))

    assert all(stats['raw_quote_rows_read'] == 120 for stats in publish(days[-3]))
    for stats in publish(days[-2]):
        assert stats['raw_quote_rows_read'] == 61
        assert stats['rows_written'] == 1

    # A lost or formula-incompatible state must reconcile the full source and recover
    # any old price missing from the release, including far behind the last 30 days.
    with get_connection(scoped=False) as conn:
        for account in (owner, owner + '_personal'):
            conn.execute(sql.SQL('DELETE FROM {}').format(sql.Identifier(user_schema(account), 'alpha158_state')))
        conn.execute(sql.SQL('DELETE FROM {} WHERE trade_date=%s').format(
            sql.Identifier(schema, 'market_data_daily')), (str(days[0].date()),))
    assert all(stats['raw_quote_rows_read'] == 122 for stats in publish(days[-1]))
    with get_connection(scoped=False) as conn:
        for table in ('market_data_daily', 'alpha158_daily'):
            assert conn.execute(sql.SQL('SELECT count(*) AS n FROM {}').format(
                sql.Identifier(schema, table))).fetchone()['n'] == 122
