"""Real PostgreSQL checks for the daily quote, SQL window, and target-only factor contract."""
import numpy as np
import pandas as pd
import pytest
from psycopg import sql

from alpha158 import add_alpha158_for_one_stock
from core.alpha158_contract import FEATURE_COLUMNS, RAW_COLUMNS, feature_version
from core.user_scope import user_schema, user_scope
from database.alpha158_store import Alpha158Store, _Writer
from database.connection import get_connection
from database.daily_quote_store import ensure_alpha_warmup, persist_daily_quotes
from factor_storage import dependency_hashes, refresh_alpha158, refresh_daily_alpha158


@pytest.mark.parametrize('indexed', [False, True], ids=['legacy-csv', 'indexed-export'])
def test_sql_scope_and_exact_daily_parity(isolated_postgres_schema, monkeypatch, tmp_path, indexed):
    owner = 'daily_quotes_fixture'
    schema = user_schema(owner)
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'personal')
    days = pd.bdate_range('2026-03-01', periods=87)
    codes = ['000001', '000002', '000003']
    rows = []
    for i, code in enumerate(codes):
        for j, d in enumerate(days):
            if (i == 1 and j % 9 == 0) or (i == 2 and j < 84):
                continue
            close = 10 + 3 * np.sin(j) + j / 29
            rows.append(dict(date=d, code=code, name='公司' + code, open=close - .4, high=close + .8,
                             low=close - 1, close=close, volume=1123.45 + j * 13, amount=90980.123 + j,
                             vwap=close + .11112321, pct_chg=5.8929843121, turnover=.5544, adj_factor=1.1234))
    source = pd.DataFrame(rows)
    source.loc[(source.code == codes[1]) & (source.date == days[-15]), 'vwap'] = np.nan
    old = source[source.date < days[-2]]
    raw = tmp_path / 'quotes.csv'
    old.to_csv(raw, index=False)
    if indexed:
        from raw_history_index import build_index
        build_index(raw, {c: '公司' + c for c in codes}, days[-3].date())
    price, factors = (sql.Identifier(schema, t) for t in ('market_data_daily', 'alpha158_daily'))
    with user_scope(owner):
        Alpha158Store().read()
        with get_connection() as conn:
            for name in ('alpha158_quote_warmup', 'alpha158_quote_warmup_stock'):
                conn.execute(sql.SQL('DROP TABLE IF EXISTS {}').format(sql.Identifier(schema, name)))
            for name in ('market_data_daily', 'alpha158_state', 'alpha158_daily'):
                conn.execute(sql.SQL('TRUNCATE {}').format(sql.Identifier(schema, name)))
        # The first stock has complete pre-upgrade Alpha payloads in PG. The second
        # stock needs the migrated raw CSV. The third has only one pre-IPO warmup row.
        refresh_alpha158(old[old.code == codes[0]], as_of=days[-3])
        with get_connection() as conn:
            conn.execute(sql.SQL('''INSERT INTO {} (trade_date,stock_code,open,high,low,close,volume,updated_at)
                VALUES (%s,%s,9,10,8,9,999,'old')''').format(price), (days[-3].strftime('%Y%m%d'), codes[1]))
            before = conn.execute(sql.SQL('SELECT trade_date,input_hash,computed_at FROM {} '
                'ORDER BY stock_code,trade_date').format(factors)).fetchall()
            # The same atomic factor write enforces the five-calendar-year retention policy.
            conn.execute(sql.SQL('''INSERT INTO {} (feature_version,trade_date,stock_code,input_hash,source_payload)
                VALUES (%s,'2010-01-01',%s,'historical','{{}}')''').format(factors), (feature_version(), codes[1]))

    def forbid(*_args, **_kwargs):
        raise AssertionError('daily calculation must not compare archived factors')
    monkeypatch.setattr(_Writer, 'fingerprints', forbid)
    for index, day in enumerate(days[-2:]):
        new = source[source.date.eq(day)]
        with get_connection(scoped=False) as conn:
            assert persist_daily_quotes(conn, schema, day, new) == len(codes)
            seed = ensure_alpha_warmup(conn, schema, day, codes, legacy_raw_path=raw)
            assert seed['seeded_stocks'] == (3 if index == 0 else 0)
            if not index:
                assert seed['seeded_quote_rows'] == 121
            result = refresh_daily_alpha158(conn, schema, day, codes)
            assert result['rows_written'] == 3 and result['rows_deleted'] == int(index == 0)
            assert result['raw_quote_rows_read'] == 61 + 61 + 2 + index
            stored = conn.execute(sql.SQL('SELECT * FROM {} WHERE trade_date=%s ORDER BY stock_code').format(
                factors), (day.date(),)).fetchall()
            for code, actual in zip(codes, stored, strict=True):
                history = source[(source.code == code) & (source.date <= day)].dropna(subset=list(RAW_COLUMNS))
                window = history.tail(61)
                expected = add_alpha158_for_one_stock(window).iloc[-1]
                assert actual['input_hash'] == dependency_hashes(window, since=day.date())[day.date()]
                values = np.array([actual[key] for key in FEATURE_COLUMNS], dtype=float)
                np.testing.assert_array_equal(values, expected[list(FEATURE_COLUMNS)].to_numpy(dtype=float))
                full = add_alpha158_for_one_stock(history).iloc[-1]
                np.testing.assert_allclose(values, full[list(FEATURE_COLUMNS)].to_numpy(dtype=float),
                                           rtol=1e-7, atol=1e-7, equal_nan=True)
                for field in ('name','vwap','pct_chg','adj_factor','turnover','amount'):
                    assert actual['source_payload'][field] == expected[field]
            rows = conn.execute(sql.SQL('SELECT trade_date,input_hash,computed_at FROM {} '
                'WHERE trade_date BETWEEN %s AND %s ORDER BY stock_code,trade_date').format(factors),
                (days[0].date(), days[-3].date())).fetchall()
            assert rows == before
            assert conn.execute(sql.SQL('SELECT updated_at FROM {} WHERE trade_date=%s').format(price),
                                (days[-3].strftime('%Y%m%d'),)).fetchone()['updated_at'] == 'old'
            assert not conn.execute(sql.SQL("SELECT 1 FROM {} WHERE trade_date='2010-01-01'").format(factors)).fetchone()
        if not index:
            raw.unlink()

    with get_connection(scoped=False) as conn:
        with pytest.raises(ValueError, match='market_prices_ahead_of_target'):
            persist_daily_quotes(conn, schema, days[-2], source[source.date.eq(days[-2])])
        with pytest.raises(ValueError, match='wrong_trade_date'):
            persist_daily_quotes(conn, schema, days[-1], source.tail(2))
        # An export predating a known historical price cannot certify a complete
        # legacy warmup, even if the export has some valid quotes for that stock.
        missing_code = '000004'
        conn.execute(sql.SQL('''INSERT INTO {} (trade_date,stock_code,open,high,low,close,volume)
            VALUES (%s,%s,9,10,8,9,999)''').format(price), (days[-3].strftime('%Y%m%d'), missing_code))
        stale = tmp_path / 'stale.csv'
        source.iloc[:2].assign(code=missing_code).to_csv(stale, index=False)
        with pytest.raises(RuntimeError, match='legacy_raw_history_unavailable'):
            ensure_alpha_warmup(conn, schema, days[-1], [missing_code], legacy_raw_path=stale)
