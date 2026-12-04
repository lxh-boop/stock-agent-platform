"""Today's authoritative prices and bounded SQL windows for Alpha158."""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
import json
from pathlib import Path

import numpy as np
import pandas as pd
from psycopg import sql

from core.alpha158_contract import LOOKBACK_ROWS, RAW_COLUMNS, as_date, feature_version
from core.market_scope import validate_source_schema


_COLUMNS = ('date', 'code', 'name', *RAW_COLUMNS, 'amount', 'pct_chg', 'turnover', 'adj_factor')
_NUMERIC = _COLUMNS[3:]
_SEED = 'alpha158_quote_warmup'
_MIGRATED = 'alpha158_quote_warmup_stock'


def _ensure_schema(conn, schema):
    validate_source_schema(schema)
    if conn.execute('SELECT to_regclass(%s) AS name', (schema + '.' + _MIGRATED,)).fetchone()['name']:
        return
    prices = sql.Identifier(schema, 'market_data_daily')
    conn.execute(sql.SQL('''ALTER TABLE {} ADD COLUMN IF NOT EXISTS vwap double precision,
        ADD COLUMN IF NOT EXISTS adj_factor double precision, ADD COLUMN IF NOT EXISTS stock_name text,
        ADD COLUMN IF NOT EXISTS pct_chg double precision''').format(prices))
    conn.execute(sql.SQL('''CREATE INDEX IF NOT EXISTS market_daily_alpha_window_idx
        ON {} (stock_code, trade_date) WHERE vwap IS NOT NULL''').format(prices))
    conn.execute(sql.SQL('''CREATE TABLE IF NOT EXISTS {} (
        stock_code text NOT NULL, trade_date date NOT NULL, open double precision NOT NULL,
        high double precision NOT NULL, low double precision NOT NULL, close double precision NOT NULL,
        volume double precision NOT NULL, vwap double precision NOT NULL,
        PRIMARY KEY (stock_code, trade_date))''').format(sql.Identifier(schema, _SEED)))
    conn.execute(sql.SQL('''CREATE TABLE IF NOT EXISTS {} (
        stock_code text PRIMARY KEY, first_signal date NOT NULL)''').format(sql.Identifier(schema, _MIGRATED)))


def initialize_quote_schema(conn, schema):
    """Release the initial ALTER TABLE lock before importing and calculating a market day."""
    with conn.transaction():
        conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', ('daily-quotes:' + schema,))
        _ensure_schema(conn, schema)


def persist_daily_quotes(conn, schema, signal_date, quotes):
    """Store a single provider cross-section and retain its exact percent figures alongside returns."""
    day = as_date(signal_date)
    if quotes.empty or not set(_COLUMNS).issubset(quotes):
        raise ValueError('daily_quote_fields_missing')
    frame = quotes.loc[:, _COLUMNS].copy()
    if not pd.to_datetime(frame.date, errors='coerce').dt.date.eq(day).all():
        raise ValueError('daily_quote_wrong_trade_date')
    codes = frame.code.astype(str)
    if not codes.str.fullmatch(r'\d{6}').all() or codes.duplicated().any():
        raise ValueError('daily_quote_invalid_or_duplicate_code')
    for key in _NUMERIC:
        frame[key] = pd.to_numeric(frame[key], errors='raise').astype('float64')
    if (not np.isfinite(frame[list(RAW_COLUMNS) + ['adj_factor']]).all().all()
            or not frame.adj_factor.gt(0).all() or np.isinf(frame[list(_NUMERIC)]).any().any()):
        raise ValueError('daily_quote_invalid_numeric_value')
    if frame.name.isna().any():
        raise ValueError('daily_quote_missing_name')
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', ('daily-quotes:' + schema,))
    _ensure_schema(conn, schema)
    table = sql.Identifier(schema, 'market_data_daily')
    iso, compact = day.isoformat(), day.strftime('%Y%m%d')
    # Old releases may have compact text keys. A rerun may normalize today's key only.
    if conn.execute(sql.SQL('''SELECT 1 FROM {} WHERE
        (length(trade_date)=10 AND trade_date>%s) OR (length(trade_date)=8 AND trade_date>%s)
        LIMIT 1''').format(table), (iso, compact)).fetchone():
        raise ValueError('market_prices_ahead_of_target')
    if conn.execute(sql.SQL('''SELECT 1 FROM {} a JOIN {} b USING (stock_code)
        WHERE a.trade_date=%s AND b.trade_date=%s LIMIT 1''').format(table, table), (compact, iso)).fetchone():
        raise ValueError('ambiguous_legacy_market_price_dates')
    conn.execute(sql.SQL('UPDATE {} SET trade_date=%s WHERE trade_date=%s AND stock_code=ANY(%s)').format(table),
                 (iso, compact, list(codes)))
    frame['date'] = iso
    frame['return_1d'] = frame.pct_chg / 100
    columns = ('trade_date', 'stock_code', 'stock_name', *RAW_COLUMNS, 'amount', 'pct_chg',
               'turnover_rate', 'adj_factor', 'return_1d')
    names = list(map(sql.Identifier, columns))
    assignments = sql.SQL(', ').join(sql.SQL('{0}=EXCLUDED.{0}').format(n) for n in names[2:])
    frame = frame.astype(object).where(frame.notna(), None)
    with conn.cursor() as cursor:
        cursor.executemany(sql.SQL('''INSERT INTO {} ({}) VALUES ({})
            ON CONFLICT (trade_date,stock_code) DO UPDATE SET {}, updated_at=CURRENT_TIMESTAMP''').format(
                table, sql.SQL(', ').join(names), sql.SQL(', ').join(sql.Placeholder() for _ in names),
                assignments), frame.itertuples(index=False, name=None))
    return len(frame)


def _valid_tail(frame, day):
    frame = frame.copy()
    frame['date'] = pd.to_datetime(frame['date'], errors='coerce')
    for key in RAW_COLUMNS:
        frame[key] = pd.to_numeric(frame[key], errors='coerce')
    valid = frame.date.lt(pd.Timestamp(day)) & np.isfinite(frame[list(RAW_COLUMNS)]).all(axis=1)
    return frame.loc[valid].sort_values('date').drop_duplicates('date', keep='last').tail(LOOKBACK_ROWS)


def _file_tails(path, codes, day, expected):
    """Seek indexed archives. A legacy unindexed CSV is streamed once with bounded per-stock state."""
    from raw_history_index import read_index, _frame
    fields = ['date', 'code', *RAW_COLUMNS]
    seen = defaultdict(set)
    with read_index(path) as (index, _):
        if index:
            tails = {}
            with path.open('rb') as stream:
                header = stream.readline()
                for code in codes:
                    record = index.execute('SELECT start,entries FROM stocks WHERE code=?', (code,)).fetchone()
                    if not record:
                        continue
                    start, entries = record[0], json.loads(record[1])
                    dates = [e[0] for e in entries]
                    seen[code].update(expected[code].intersection(dates))
                    stop = bisect_left(dates, str(day))
                    offset = start + sum(size for _, size in entries[:stop])
                    parts, needed = [], LOOKBACK_ROWS
                    while needed and stop:
                        left = max(0, stop - needed)
                        length = sum(size for _, size in entries[left:stop])
                        offset -= length
                        part = _valid_tail(_frame(stream, header, offset, length)[fields], day)
                        parts.append(part)
                        needed -= len(part)
                        stop = left
                    if parts:
                        tails[code] = pd.concat(reversed(parts), ignore_index=True)
            return tails, seen
    tails = {}
    with pd.read_csv(path, dtype={'code': str}, usecols=fields, chunksize=10000,
                     float_precision='round_trip') as reader:
        for chunk in reader:
            for code, group in chunk.loc[chunk.code.isin(codes)].groupby('code', sort=False):
                seen[code].update(expected[code].intersection(group.date.astype(str).str[:10]))
                if code in tails:
                    group = pd.concat([tails[code], group], ignore_index=True)
                tails[code] = _valid_tail(group, day)
    return tails, seen


def ensure_alpha_warmup(conn, schema, signal_date, stock_codes, *, legacy_raw_path=None):
    """Seed at most sixty raw observations once for each pre-upgrade stock; never update an old price."""
    _ensure_schema(conn, schema)
    day = as_date(signal_date)
    codes = sorted(set(stock_codes))
    migrated = sql.Identifier(schema, _MIGRATED)
    done = conn.execute(sql.SQL('SELECT stock_code FROM {} WHERE stock_code=ANY(%s)').format(migrated),
                        (codes,)).fetchall()
    pending = sorted(set(codes).difference(row['stock_code'] for row in done))
    if not pending:
        return {'seeded_stocks': 0, 'seeded_quote_rows': 0}

    alpha, state = (sql.Identifier(schema, n) for n in ('alpha158_daily', 'alpha158_state'))
    fields = sql.SQL(', ').join(sql.SQL('(a.source_payload->>{})::double precision AS {}').format(
        sql.Literal(k), sql.Identifier(k)) for k in RAW_COLUMNS)
    valid = sql.SQL(' AND ').join(sql.SQL('a.source_payload->>{} IS NOT NULL').format(
        sql.Literal(k)) for k in RAW_COLUMNS)
    tails = {}
    exists = conn.execute('SELECT to_regclass(%s) AS name', (schema + '.alpha158_daily',)).fetchone()['name']
    if exists:
        latest = conn.execute(sql.SQL('SELECT feature_version FROM {} ORDER BY latest_signal_date DESC, '
                                      '(feature_version=%s) DESC LIMIT 1').format(state), (feature_version(),)).fetchone()
        version = latest['feature_version'] if latest else feature_version()
        for code in pending:
            rows = conn.execute(sql.SQL('''SELECT a.trade_date AS date, {}
                FROM {} a WHERE feature_version=%s AND stock_code=%s AND trade_date<%s AND {}
                ORDER BY trade_date DESC LIMIT %s''').format(fields, alpha, valid),
                (version, code, day, LOOKBACK_ROWS)).fetchall()
            if rows:
                tails[code] = _valid_tail(pd.DataFrame(rows), day)

    # Check the bounded date roster too: an earlier Alpha snapshot can be missing a
    # trade in the middle, even when it already contains sixty valid observations.
    prices = sql.Identifier(schema, 'market_data_daily')
    observed = conn.execute(sql.SQL('''SELECT stock_code, d FROM (
        SELECT stock_code, trade_date::date AS d,
            row_number() OVER (PARTITION BY stock_code ORDER BY trade_date::date DESC) AS n
        FROM {} WHERE stock_code=ANY(%s) AND vwap IS NULL AND volume IS NOT NULL
            AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
            AND trade_date::date<%s) AS prior WHERE n<=%s''').format(prices),
        (pending, day, LOOKBACK_ROWS)).fetchall()
    expected = defaultdict(set)
    for record in observed:
        expected[record['stock_code']].add(str(record['d']))
    missing = {}
    for code in pending:
        known = set() if code not in tails else set(tails[code].date.dt.strftime('%Y-%m-%d'))
        relevant = {d for d in expected[code] if len(known) < LOOKBACK_ROWS or d >= min(known)}
        missing[code] = relevant - known
    incomplete = {code for code, absent in missing.items() if absent}
    raw = Path(legacy_raw_path) if legacy_raw_path else None
    if raw is not None and raw.is_file():
        need_file = incomplete | {c for c in pending if c not in tails or len(tails[c]) < LOOKBACK_ROWS}
        if need_file:
            file_tails, seen = _file_tails(raw, need_file, day, expected)
            for code, tail in file_tails.items():
                if not tail.empty:
                    parts = [tails[code], tail] if code in tails else [tail]
                    tails[code] = _valid_tail(pd.concat(parts, ignore_index=True), day)
                # A source record with absent volume/VWAP legitimately does not
                # enter the rolling window. An absent source record cannot prove that.
                if missing[code] <= seen[code]:
                    incomplete.discard(code)
    if incomplete:
        raise RuntimeError('alpha158_legacy_raw_history_unavailable:' + ','.join(sorted(incomplete)))
    seed = sql.Identifier(schema, _SEED)
    total = 0
    with conn.cursor() as cursor:
        for code, frame in tails.items():
            rows = [(code, row.date(), *values) for row, *values in
                    frame[['date', *RAW_COLUMNS]].itertuples(index=False, name=None)]
            cursor.executemany(sql.SQL('''INSERT INTO {} (stock_code,trade_date,open,high,low,close,volume,vwap)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''').format(seed), rows)
            total += len(rows)
        cursor.executemany(sql.SQL('INSERT INTO {} VALUES (%s,%s) ON CONFLICT DO NOTHING').format(migrated),
                           [(code, day) for code in pending])
    return {'seeded_stocks': len(pending), 'seeded_quote_rows': total}


def daily_quote_windows(conn, schema, signal_date, stock_codes):
    """Yield exactly one bounded price frame per traded stock, oldest to newest."""
    day = as_date(signal_date)
    codes = sorted(set(stock_codes))
    if not codes:
        raise ValueError('daily_quote_no_target_codes')
    table, seed, migrated = (sql.Identifier(schema, n) for n in ('market_data_daily', _SEED, _MIGRATED))
    ready = conn.execute(sql.SQL('SELECT count(*) AS n FROM {} WHERE stock_code=ANY(%s)').format(migrated),
                         (codes,)).fetchone()['n']
    if ready != len(codes):
        raise RuntimeError('alpha158_quote_warmup_not_initialized')
    width = LOOKBACK_ROWS + 1
    # Both index scans are bounded. A later native quote takes precedence over the migration copy.
    statement = sql.SQL('''WITH native AS MATERIALIZED (
        SELECT trade_date::date AS date, stock_code AS code, stock_name AS name,
               open,high,low,close,volume,vwap,amount,pct_chg,turnover_rate AS turnover,adj_factor
        FROM {} WHERE stock_code=%s AND trade_date<=%s AND vwap IS NOT NULL
            AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL AND volume IS NOT NULL
            AND least(open,high,low,close,volume,vwap) > '-Infinity'::float8
            AND greatest(open,high,low,close,volume,vwap) < 'Infinity'::float8
        ORDER BY trade_date DESC LIMIT %s
    ), legacy AS (
        SELECT q.trade_date AS date, q.stock_code AS code, NULL::text AS name,
               q.open,q.high,q.low,q.close,q.volume,q.vwap,
               NULL::float8 AS amount,NULL::float8 AS pct_chg,NULL::float8 AS turnover,NULL::float8 AS adj_factor
        FROM {} q WHERE q.stock_code=%s AND q.trade_date<%s
        AND NOT EXISTS (SELECT 1 FROM native n WHERE n.date=q.trade_date)
        ORDER BY q.trade_date DESC
        LIMIT (SELECT CASE WHEN min(date) >= (SELECT first_signal FROM {} WHERE stock_code=%s)
                           THEN %s - count(*) ELSE %s END FROM native)
    ) SELECT * FROM (SELECT * FROM native UNION ALL SELECT * FROM legacy) AS merged
      ORDER BY date DESC LIMIT %s''').format(table, seed, migrated)
    for code in codes:
        rows = conn.execute(statement, (code, day.isoformat(), width, code, day, code,
                                        width, LOOKBACK_ROWS, width)).fetchall()
        if not rows or rows[0]['date'] != day:
            raise RuntimeError('alpha158_target_quote_missing:' + code)
        frame = pd.DataFrame.from_records(reversed(rows), columns=_COLUMNS)
        # Match the timestamp precision of dates parsed by the original ISO quote
        # reader. Some pandas versions give Python date objects second precision.
        frame['date'] = pd.to_datetime(frame.date.astype(str))
        frame[list(_NUMERIC)] = frame[list(_NUMERIC)].astype('float64')
        yield frame
