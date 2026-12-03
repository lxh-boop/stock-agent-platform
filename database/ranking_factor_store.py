"""Daily model inputs, scoped to the same PostgreSQL data source as its rankings."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date

import numpy as np
import pandas as pd
from psycopg import sql
from psycopg.types.json import Jsonb

from core.market_scope import shared_market_enabled, validate_source_schema


class RankingFactorStore:
    def __init__(self, connection, schema):
        self.conn = connection
        self.schema = validate_source_schema(schema)
        self.days = sql.Identifier(schema, "ranking_factor_snapshot")
        self.rows = sql.Identifier(schema, "ranking_factor_row")

    def _installed(self):
        return self.conn.execute(
            "SELECT to_regclass(%s) IS NOT NULL AS present", (self.days.as_string(self.conn),),
        ).fetchone()["present"]

    def _install(self):
        if self._installed():
            return
        self.conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                          ("ranking-factor-schema:" + self.schema,))
        self.conn.execute(sql.SQL("""CREATE TABLE IF NOT EXISTS {} (
            signal_date date NOT NULL, contract text NOT NULL, feature_names text[] NOT NULL,
            feature_dtypes text[] NOT NULL, row_count integer NOT NULL CHECK (row_count > 0),
            audit jsonb NOT NULL, PRIMARY KEY (signal_date, contract))""").format(self.days))
        self.conn.execute(sql.SQL("""CREATE TABLE IF NOT EXISTS {} (
            signal_date date NOT NULL, contract text NOT NULL, stock_code text NOT NULL,
            feature_values double precision[] NOT NULL, PRIMARY KEY (signal_date, contract, stock_code),
            FOREIGN KEY (signal_date, contract) REFERENCES {} ON DELETE CASCADE)""").format(self.rows, self.days))

    def has_day(self, signal_date, contract):
        if not self._installed():
            return False
        return bool(self.conn.execute(sql.SQL("SELECT 1 FROM {} WHERE signal_date=%s AND contract=%s")
                                      .format(self.days), (signal_date, contract)).fetchone())

    def replace_day(self, signal_date, contract, panel, names, audit):
        day = date.fromisoformat(signal_date)
        codes = panel["code"].tolist()
        if (not codes or panel["code"].isna().any() or len(set(codes)) != len(codes)
                or not panel["date"].eq(pd.Timestamp(day)).all() or not names or len(set(names)) != len(names)):
            raise ValueError("invalid_daily_ranking_factor_keys")
        numeric = panel.loc[:, names]
        dtypes = [str(dtype) for dtype in numeric.dtypes]
        if not all(dtype.kind in "fiu" for dtype in numeric.dtypes):
            raise ValueError("non_numeric_ranking_factor")
        matrix = numeric.to_numpy(dtype=np.float64)
        if np.isinf(matrix).any():
            raise ValueError("infinite_ranking_factor")
        with self.conn.transaction():
            self._install()
            self.conn.execute(sql.SQL("""INSERT INTO {}
                (signal_date,contract,feature_names,feature_dtypes,row_count,audit)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (signal_date,contract) DO UPDATE SET
                feature_names=excluded.feature_names, feature_dtypes=excluded.feature_dtypes,
                row_count=excluded.row_count, audit=excluded.audit""").format(self.days),
                (day, contract, names, dtypes, len(codes), Jsonb(audit)))
            self.conn.execute(sql.SQL("DELETE FROM {} WHERE signal_date=%s AND contract=%s").format(self.rows),
                              (day, contract))
            with self.conn.cursor().copy(sql.SQL("""COPY {}
                (signal_date,contract,stock_code,feature_values) FROM STDIN (FORMAT BINARY)""").format(self.rows)) as writer:
                writer.set_types(["date", "text", "text", "float8[]"])
                for code, values in zip(codes, matrix):
                    writer.write_row((day, contract, code, values.tolist()))

    def read_day(self, signal_date, contract, expected_features):
        if not self._installed():
            raise RuntimeError("ranking_factors_not_materialized:" + signal_date)
        # One statement reads the header and the entire cross-section at the same MVCC snapshot.
        row = self.conn.execute(sql.SQL("""SELECT d.feature_names,d.feature_dtypes,d.audit,d.row_count,
                batch.codes,batch.matrix
            FROM {days} d CROSS JOIN LATERAL (
                SELECT array_agg(r.stock_code ORDER BY r.stock_code) AS codes,
                       array_agg(r.feature_values ORDER BY r.stock_code) AS matrix
                FROM {rows} r WHERE (r.signal_date,r.contract)=(d.signal_date,d.contract)
            ) batch WHERE d.signal_date=%s AND d.contract=%s""").format(rows=self.rows, days=self.days),
            (signal_date, contract), binary=True).fetchone()
        if not row:
            raise RuntimeError("ranking_factors_not_materialized:" + signal_date)
        names, codes = row["feature_names"], row["codes"] or []
        if (names != list(expected_features) or len(codes) != row["row_count"]
                or len(row["feature_dtypes"]) != len(names)):
            raise RuntimeError("ranking_factor_snapshot_contract_mismatch")
        values = np.asarray(row["matrix"], dtype=np.float64)
        if values.shape != (len(codes), len(names)):
            raise RuntimeError("ranking_factor_snapshot_contract_mismatch")
        panel = pd.DataFrame({
            name: column.astype(dtype, copy=False)
            for name, dtype, column in zip(names, row["feature_dtypes"], values.T)
        })
        panel.insert(0, "code", pd.Series(codes, dtype=object))
        panel.insert(0, "date", pd.Timestamp(signal_date))
        return panel, names, row["audit"]


@contextmanager
def open_ranking_factor_store():
    from core.market_release import published_generation
    from database.connection import transaction

    with transaction() as conn:
        if shared_market_enabled():
            state = published_generation(conn)
            if not state:
                raise RuntimeError("shared_ranking_factors_not_published")
            schema = state["source_schema"]
        else:
            schema = conn.execute("SELECT current_schema() AS name").fetchone()["name"]
        yield RankingFactorStore(conn, schema)
