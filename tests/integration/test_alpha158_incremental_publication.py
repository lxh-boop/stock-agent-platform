"""Exercise shared and personal daily authority, including retries after a failed factor stage."""
from contextlib import nullcontext

import numpy as np
import pandas as pd
import pytest
from psycopg import sql

from core.alpha158_contract import feature_version, retention_cutoff
from core.user_scope import user_schema, user_scope
from database.alpha158_store import Alpha158Store
from database.connection import get_connection
from database.ranking_factor_store import RankingFactorStore
from database.ranking_raw_store import FEEDS, RankingRawStore


@pytest.mark.parametrize('mode', ['personal', 'shared'])
def test_daily_authority_retries_without_historical_writes(isolated_postgres_schema, monkeypatch, tmp_path, mode):
    import ranking_runtime
    from application.daily_market_factors import calculate_market_factors, persist_market_inputs

    owner = 'quotes_authority_' + mode
    schema = user_schema(owner)
    prices, alpha, state = [sql.Identifier(schema, table)
                            for table in ('market_data_daily', 'alpha158_daily', 'alpha158_state')]
    days = pd.bdate_range('2026-01-01', periods=78)
    values = 24.0 + np.sin(np.arange(len(days)))
    code = '000001'
    history = pd.DataFrame({
        'date': days, 'code': code, 'name': '示例公司', 'open': values - .5, 'high': values + 1,
        'low': values - 1, 'close': values, 'volume': 1000., 'vwap': values + .123,
        'amount': 50000., 'pct_chg': 1.2345, 'adj_factor': 1.12, 'turnover': .3,
    })
    raw_path = tmp_path / 'legacy-quotes.csv'
    history.iloc[:-2].to_csv(raw_path, index=False)
    historical_date = days[-3].date()
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'personal')
    with user_scope(owner):
        Alpha158Store().read()
        with get_connection() as conn:
            for identifier in (prices, alpha, state):
                conn.execute(sql.SQL('TRUNCATE {}').format(identifier))
            for name in ('alpha158_quote_warmup', 'alpha158_quote_warmup_stock'):
                conn.execute(sql.SQL('DROP TABLE IF EXISTS {}').format(sql.Identifier(schema, name)))
            conn.execute(sql.SQL("""INSERT INTO {} (trade_date,stock_code,open,high,low,close,volume,updated_at)
                VALUES (%s,%s,9,10,8,9,999,'archived')""").format(prices), (str(historical_date), code))
            conn.execute(sql.SQL("""INSERT INTO {} (feature_version,trade_date,stock_code,input_hash,source_payload)
                VALUES (%s,%s,%s,'archived','{{}}')""").format(alpha), (feature_version(), historical_date, code))
            conn.execute(sql.SQL("""INSERT INTO {} (feature_version,trade_date,stock_code,input_hash,source_payload)
                VALUES (%s,%s,%s,'retention-boundary','{{}}')""").format(alpha),
                (feature_version(), retention_cutoff(days[-2]), code))

    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', mode)
    monkeypatch.setattr(RankingRawStore, 'sync_day', lambda self, *args, **kwargs: {key: 1 for key in FEEDS})
    fail = False

    def prepare(*, signal_date, store, candidate_codes, **_):
        assert store.schema == schema and candidate_codes == {code}
        if fail:
            raise RuntimeError('injected_after_alpha')
        daily = pd.DataFrame({'date': [pd.Timestamp(signal_date)], 'code': [code], 'fixture': [3.5]})
        store.replace_day(signal_date, 'fixture', daily, ['fixture'], {'end_date': signal_date})
        return len(daily)

    monkeypatch.setattr(ranking_runtime, 'prepare_active_ranking_factors', prepare)

    def run(day):
        signal = day.strftime('%Y-%m-%d')
        today = history.loc[history.date.eq(day)].copy()
        feeds = {name: pd.DataFrame({'trade_date': [day.strftime('%Y%m%d')], 'ts_code': ['000001.SZ']})
                 for name in FEEDS}
        scope = user_scope(owner) if mode == 'personal' else nullcontext()
        with scope, get_connection(scoped=(mode == 'personal')) as conn:
            store = RankingFactorStore(conn, schema)
            persist_market_inputs(store, signal, today, feeds, tmp_path, raw_path)
            stats, count = calculate_market_factors(store, signal, {code}, tmp_path)
            assert count == 1
            return stats

    def snapshot(through):
        with get_connection(scoped=False) as conn:
            quotes = conn.execute(sql.SQL('SELECT jsonb_strip_nulls(to_jsonb(q)) AS quote FROM {} q '
                'WHERE trade_date<=%s ORDER BY trade_date').format(prices), (str(through.date()),)).fetchall()
            factors = conn.execute(sql.SQL('SELECT * FROM {} WHERE trade_date<=%s '
                'ORDER BY trade_date').format(alpha), (through.date(),)).fetchall()
            return quotes, factors

    old = snapshot(days[-3])
    first = run(days[-2])
    assert first['raw_quote_rows_read'] == 61 and first['rows_written'] == 1
    assert first['rows_deleted'] == 0  # The cutoff itself is still retained.
    raw_path.unlink()
    assert snapshot(days[-3]) == old
    prior = snapshot(days[-2])
    with get_connection(scoped=False) as conn:
        conn.execute(sql.SQL('DELETE FROM {}').format(state))
    fail = True
    with pytest.raises(RuntimeError, match='injected_after_alpha'):
        run(days[-1])
    # The newest factor and the attempted removal of the now-expired row both roll back.
    assert snapshot(days[-1]) == prior
    fail = False
    retained = (prior[0], [r for r in prior[1] if r['trade_date'] >= retention_cutoff(days[-1])])
    for expected_deletes in (1, 0):
        latest = run(days[-1])
        assert latest['raw_quote_rows_read'] == 61 and latest['rows_written'] == 1
        assert latest['rows_deleted'] == expected_deletes
        assert snapshot(days[-2]) == retained
    quotes, factors = snapshot(days[-1])
    assert len(quotes) == len(factors) == 3
