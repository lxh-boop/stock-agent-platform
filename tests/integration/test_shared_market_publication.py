"""Only an isolated PostgreSQL database; exercise the real row/file visibility boundary."""

from __future__ import annotations

import pandas as pd
import pytest
from psycopg import sql

from application import shared_market_publication as publication
from core.market_release import FEATURES, RAW, published_generation
from core.user_scope import owned_path, user_scope, user_schema
from database.alpha158_store import Alpha158Store
from database.connection import get_connection
from database.shared_market import install_shared_market_views


@pytest.fixture
def publication_database(isolated_postgres_schema):
    yield
    with get_connection(scoped=False) as conn:
        conn.execute("DROP TABLE IF EXISTS stock_app.shared_market_publication")


def test_failed_model_keeps_old_release_then_retry_commits_all_outputs(
    monkeypatch, tmp_path, publication_database
):
    import data_tushare
    import ranking_runtime
    from core.market_scope import SHARED_SCHEMA
    from database.ranking_factor_store import RankingFactorStore
    from database.ranking_raw_store import FEEDS
    from core import tushare_cache
    from ranking_runtime.settings import load_active_model_manifest, ranking_feature_contract

    owner = "publication_fixture"
    source = user_schema(owner)
    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "personal")
    with user_scope(owner):
        Alpha158Store().read()
    with get_connection(scoped=False) as conn:
        conn.execute("DROP TABLE IF EXISTS stock_app.shared_market_publication")
        conn.execute(
            sql.SQL("TRUNCATE {},{},{},{}").format(
                *(sql.Identifier(source, table) for table in publication._WRITE_TABLES)
            )
        )
        install_shared_market_views(conn, source)
        conn.execute(
            sql.SQL("INSERT INTO {}(trade_date,stock_code,close) VALUES ('20261126','000001',7)").format(
                sql.Identifier(source, "market_data_daily")
            )
        )
        conn.execute(
            sql.SQL("""INSERT INTO {}(prediction_id,trade_date,prediction_for_date,stock_code,model_name,source_kind)
            VALUES ('previous','20261126','20261127','000001','fixture','ranking'),
            ('other_source','20261126','20261127','000001','fixture','prediction')""").format(
                sql.Identifier(source, "model_prediction")
            )
        )
    (tmp_path / FEATURES).mkdir(parents=True)
    for feed in FEEDS:
        pd.DataFrame([{"trade_date": "20261126", "ts_code": "000001.SZ", "close": 7}]).to_csv(
            tmp_path / FEATURES / f"{feed}.csv", index=False,
        )
    fetched_days = []
    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "shared")
    monkeypatch.setenv("STOCK_SHARED_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("TUSHARE_TOKEN", "test-only")
    monkeypatch.delenv("STOCK_TUSHARE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("STOCK_DATA_OWNER_ID", raising=False)
    monkeypatch.setattr(data_tushare, "init_tushare_pro", lambda _: object())
    window = {"expected_signal_date": "2026-11-27", "prediction_target_date": "2026-11-30"}
    monkeypatch.setattr(data_tushare, "build_market_data_window", lambda _, **_kw: window)

    def download(root, stage, signal, *_args):
        fetched_days.append(signal)
        frame = pd.DataFrame(
            {
                "date": [signal],
                "code": ["000001"],
                "name": ["fixture"],
                "open": [9.0],
                "high": [11.0],
                "low": [8.0],
                "close": [10.0],
                "volume": [1.0],
                "amount": [1.0],
                "pct_chg": [1.0],
                "vwap": [10.0],
                "turnover": [1.0],
                "adj_factor": [1.0],
            }
        )
        # As in the production history writer, replace and never truncate a published inode.
        temporary = stage / "raw.tmp"
        frame.to_csv(temporary, index=False)
        temporary.replace(stage / RAW)
        feeds = {name: pd.DataFrame([{"trade_date": signal.replace("-", ""), "ts_code": "000001.SZ", "close": 10}])
                 for name in FEEDS}
        for name, today in feeds.items():
            tushare_cache.upsert_partitions(stage / FEATURES / f"{name}.csv", today, ["ts_code", "trade_date"])
        return {"000001"}, frame, feeds

    fail = False
    contract = ranking_feature_contract(load_active_model_manifest())
    names = ["fixture_price", "optional_feature"]

    def prepare(*, signal_date, store, **kw):
        daily = pd.DataFrame({"date": [pd.Timestamp(signal_date)], "code": ["000001"],
                              names[0]: pd.Series([10.125], dtype="float32"), names[1]: [float("nan")]})
        store.replace_day(signal_date, contract, daily, names, {"end_date": signal_date})
        return len(daily)

    def rank(*, signal_date, prediction_date, **kw):
        daily, features, audit = kw["factor_store"].read_day(signal_date, contract, names)
        assert features == names and audit["end_date"] == signal_date
        assert daily.loc[0, names[0]] == 10.125 and daily[names[0]].dtype == "float32"
        assert pd.isna(daily.loc[0, names[1]])
        assert kw["candidate_codes"] == {"000001"}
        assert kw["feature_data"].loc[0, "close"] == 10.0
        if fail:
            raise RuntimeError("synthetic_model_failure")
        return (
            pd.DataFrame(
                [
                    dict(
                        code="000001",
                        date=signal_date,
                        prediction_for_date=prediction_date,
                        model_name="fixture",
                        rank=1,
                        model_score=0.8,
                        pred_score=0.8,
                    )
                ]
            ),
            {"data_audit": {"duplicate_keys": 0, "end_date": signal_date}},
        )

    monkeypatch.setattr(publication, "_download", download)
    monkeypatch.setattr(ranking_runtime, "ACTIVE_MODEL_NAME", "fixture")
    monkeypatch.setattr(ranking_runtime, "prepare_active_ranking_factors", prepare)
    monkeypatch.setattr(ranking_runtime, "generate_active_ranking", rank)

    def outputs():
        with get_connection(scoped=False) as conn:
            result = {
                table: conn.execute(
                    sql.SQL("SELECT MAX({}) AS d FROM {} {}").format(
                        sql.Identifier(column),
                        sql.Identifier(SHARED_SCHEMA, table),
                        sql.SQL("WHERE source_kind='ranking'" if table == "model_prediction" else ""),
                    )
                ).fetchone()["d"]
                for table, column in (
                    ("alpha158_state", "latest_signal_date"),
                    ("model_prediction", "trade_date"),
                    ("market_data_daily", "trade_date"),
                )
            }
            return [str(result[t]) for t in result], published_generation(conn)["generation"]

    assert publication.publish()["status"] == "published"
    old = outputs()
    assert old[0] == ["2026-11-27"] * 3
    from config import ACTIVE_RANKING_FEATURE_DIR
    from core.market_release import ranking_feature_directory, release_directory

    expected_features = release_directory(tmp_path, old[1]) / FEATURES
    assert ranking_feature_directory(ACTIVE_RANKING_FEATURE_DIR) == expected_features
    with user_scope("reader_a"):
        assert ranking_feature_directory(ACTIVE_RANKING_FEATURE_DIR) == expected_features
        first = owned_path("data/latest_raw_stock_data.csv")
        assert first == owned_path(tmp_path / RAW)
        assert "2026-11-27" in first.read_text()
        with pytest.raises(publication.PublicationError, match="maintenance_process"):
            publication.publish()

    window.update(expected_signal_date="2026-11-30", prediction_target_date="2026-12-01")
    fail = True
    with pytest.raises(RuntimeError, match="synthetic_model_failure"):
        publication.publish()
    with get_connection(scoped=False) as conn:
        assert not RankingFactorStore(conn, source).has_day("2026-11-30", contract)
    assert outputs() == old
    with user_scope("reader_b"):
        assert owned_path("data/latest_raw_stock_data.csv") == first
        assert "2026-11-30" not in first.read_text()

    fail = False
    assert publication.publish()["status"] == "published"
    assert publication.publish()["status"] == "already_published"
    # Upgrade an older already-published date in place. Keep the existing release and scores.
    current = outputs()
    with get_connection(scoped=False) as conn:
        store = RankingFactorStore(conn, source)
        conn.execute(sql.SQL("DELETE FROM {} WHERE signal_date=%s").format(store.days), ("2026-11-30",))
    assert publication.publish()["existing_ranking_verified"]
    assert outputs() == current
    assert "existing_ranking_verified" not in publication.publish()
    assert outputs()[0] == ["2026-11-30"] * 3
    # A published day, including a same-day factor upgrade, never contacts the market endpoints again.
    assert fetched_days == ["2026-11-27", "2026-11-30", "2026-11-30"]
    window.update(expected_signal_date="2026-11-27", prediction_target_date="2026-11-30")
    with pytest.raises(publication.PublicationError, match="publication_date_would_regress"):
        publication.publish()
    with get_connection(scoped=False) as conn:
        assert str(published_generation(conn)["signal_date"]) == "2026-11-30"
    with user_scope("reader_b"):
        assert "2026-11-30" in owned_path("data/latest_raw_stock_data.csv").read_text()
    assert "2026-11-27" in first.read_text()
    with get_connection(scoped=False) as conn:
        rows = conn.execute(
            sql.SQL(
                "SELECT prediction_id,trade_date,prediction_for_date FROM {} WHERE prediction_id IN ('previous','other_source')"
            ).format(sql.Identifier(source, "model_prediction"))
        ).fetchall()
        dates = {r["prediction_id"]: (r["trade_date"], r["prediction_for_date"]) for r in rows}
        assert dates == {"previous": ("2026-11-26", "2026-11-27"), "other_source": ("20261126", "20261127")}
