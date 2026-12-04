"""A legacy bootstrap, an ordinary daily append, and rollback use a real PostgreSQL backend."""
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pytest
from psycopg import sql

from database.connection import get_connection
from database.ranking_raw_store import RankingRawStore, REQUIRED


def test_ranking_raw_date_window_and_daily_retry(tmp_path, isolated_postgres_schema, monkeypatch):
    schema = "raw_test_" + uuid4().hex
    days = pd.bdate_range("2024-01-02", periods=254).strftime("%Y%m%d").tolist()
    history_days, incoming_day = days[:-1], days[-1]
    expected_decimal = "0.10000000000000017"
    for feed in REQUIRED:
        dates = history_days if feed == "daily_basic" else history_days[-2:]
        pd.DataFrame({"trade_date": dates, "ts_code": "000001.SZ", "value": expected_decimal}).to_csv(
            tmp_path / (feed + ".csv"), index=False
        )
    incoming = {feed: pd.DataFrame({"trade_date": [incoming_day], "ts_code": ["000001.SZ"],
                                    "value": [expected_decimal]}) for feed in REQUIRED}

    with get_connection(scoped=False) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        store = RankingRawStore(db, schema)
        counts = store.sync_day(history_days[-1], history_dir=tmp_path, lookback=251)
        assert counts["daily_basic"] == 1 and counts["margin_detail"] == 0
        assert set(store.recent_dates(history_days[-1], 1000)) == set(history_days[-251:])
    with get_connection(scoped=False) as db:
        store = RankingRawStore(db, schema)

        def forbidden(*args, **kwargs):
            raise AssertionError("daily append opened historical files")

        monkeypatch.setattr("database.ranking_raw_store.iter_source_chunks", forbidden)
        monkeypatch.setattr("database.ranking_raw_store.trade_dates", forbidden)
        # An incomplete new session must not leave a partial snapshot.
        with pytest.raises(ValueError, match="missing_ranking_raw_day"):
            store.sync_day(incoming_day, history_dir=tmp_path, frames={"daily_basic": incoming["daily_basic"]})
        with pytest.raises(ValueError, match="unexpected_ranking_raw_date"):
            store.sync_day(incoming_day, history_dir=tmp_path,
                           frames={**incoming, "moneyflow": incoming["moneyflow"].assign(trade_date=days[0])})
        assert incoming_day not in store.recent_dates(incoming_day, 1000)
        with_optional = store.sync_day(incoming_day, history_dir=tmp_path,
                                       frames={**incoming, "margin_detail": incoming["daily_basic"]})
        assert with_optional["margin_detail"] == 1
        with pytest.raises(ValueError, match="missing_ranking_raw_day"):
            store.sync_day(incoming_day, history_dir=tmp_path, frames={"daily_basic": incoming["daily_basic"]})
        incoming["margin_detail"] = pd.DataFrame()
        counts = store.sync_day(incoming_day, history_dir=tmp_path, frames=incoming)
        assert counts["margin_detail"] == 0
        assert counts == store.sync_day(incoming_day, history_dir=tmp_path, frames=incoming)
    with get_connection(scoped=False) as db:
        store = RankingRawStore(db, schema)
        got = store.read_window(Path("daily_basic.csv"), history_days[-1], incoming_day)
        assert got[["trade_date", "ts_code"]].values.tolist() == [
            [history_days[-1], "000001.SZ"], [incoming_day, "000001.SZ"],
        ]
        expected = pd.read_csv(tmp_path / "daily_basic.csv").iloc[-1]["value"]
        assert got["value"].tolist() == [expected, expected]
        with monkeypatch.context() as guard:
            guard.setattr("database.ranking_raw_store.gzip.decompress", forbidden)
            empty = store.read_window(Path("moneyflow.csv"), days[0], days[1])
        assert empty.empty and list(empty.columns) == ["trade_date", "ts_code", "value"]
        db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
