from database.connection import get_connection
from database.repositories.prediction_repository import PredictionRepository


def test_rank_queries_use_one_matching_snapshot(isolated_postgres_schema, monkeypatch):
    repo = PredictionRepository()
    with get_connection(scoped=False) as conn:
        conn.execute("""CREATE TEMP TABLE model_prediction (
            trade_date text, prediction_for_date text, model_name text, payload_json text, prediction_id text,
            stock_code text, stock_name text, pred_rank bigint, pred_score double precision, source_kind text)""")
        conn.execute("""INSERT INTO model_prediction VALUES
            ('2026-05-08','2026-05-11','ranker','{"model_version":"v1"}','a','600111','甲',18,0.7,'ranking'),
            ('2026-05-08','2026-05-11','ranker','{"model_version":"v1"}','b','000111','乙',19,0.7,'ranking'),
            ('2026-05-08','2026-05-11','ranker','{"model_version":"v1"}','c','600111','甲',2,0.99,'prediction'),
            ('2026-05-11','2026-05-12','ranker','{"model_version":"v1"}','d','600111','甲',3,0.99,'ranking'),
            ('2026-05-11','2026-05-12','ranker','{"model_version":"v2"}','e','000111','乙',22,0.63,'ranking')""")
        monkeypatch.setattr(repo.store, "fetch_all", lambda q, params: conn.execute(q, params).fetchall())
        base = dict(trade_date=None, prediction_for_date=None, model_name=None, model_version=None,
                    securities=[], rank_from=1, rank_to=50, code_prefix=None)
        cases = [
            (dict(trade_date="2026-05-08", securities=["乙", "600111"], rank_from=None, rank_to=None), 1, ["a", "b"]),
            (dict(prediction_for_date="2026-05-11", code_prefix="000"), 1, ["b"]),
            (dict(trade_date="2026-05-08", rank_from=18, rank_to=18), 1, ["a"]),
            (dict(trade_date="2026-05-11"), 2, []),
            (dict(trade_date="2026-05-11", model_name="ranker", model_version="v2"), 1, ["e"]),
            (dict(trade_date="2026-05-10"), 0, []),
        ]
        for args, count, expected in cases:
            data = repo.lookup_ranking(**(base | args))
            assert data["snapshot_count"] == count
            assert [r["prediction_id"] for r in data["records"] or []] == expected
