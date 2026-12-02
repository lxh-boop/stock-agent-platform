"""The dashboard paginates the whole latest ranking while its chart stays on the first 50."""
import pytest
from application.web_read_service import WebReadApplicationService
from database.connection import get_connection
from database.postgres_store import PostgresStore
from database.repositories import PredictionRepository
from ranking_runtime.settings import ACTIVE_MODEL_NAME


@pytest.fixture
def ranking_database(isolated_postgres_schema, monkeypatch):
    with get_connection(scoped=False) as conn:
        conn.execute("CREATE TEMP TABLE model_prediction (LIKE stock_app.model_prediction INCLUDING ALL)")
        fetch_all = PostgresStore.fetch_all
        monkeypatch.setattr(PostgresStore, "fetch_all", lambda self, query, params: fetch_all(self, query, params, connection=conn))
        yield conn


def test_dashboard_pages_overview_and_snapshot(ranking_database, monkeypatch):
    repo = PredictionRepository()
    ranking = [
        {"date": "2099-01-04", "prediction_date": "2099-01-05", "model_name": ACTIVE_MODEL_NAME,
         "code": f"{i:06d}", "name": f"sample-{i}", "rank": i, "pred_score": 1 / i,
         "model_score": 1 / (i + 1), "close": 5, "unused_field": "detail",
         "top15_daily_average_up_rate": 0.61 if i == 57 else None}
        for i in range(1, 62)
    ]
    repo.replace_snapshot(ranking, connection=ranking_database)
    repo.replace_snapshot([dict(ranking[0], date="2099-01-03", name="previous")], connection=ranking_database)
    repo.replace_snapshot([dict(ranking[0], model_name="different_model", name="out_of_scope")], connection=ranking_database)

    service = WebReadApplicationService()
    monkeypatch.setattr(service, "load_signal_ohlc_data", lambda dates: None)
    monkeypatch.setattr(service, "metrics", lambda: {})
    first = service.ranking_table(offset=0, limit=20)
    second = service.ranking_table(offset=20, limit=20)
    end = service.ranking_table(offset=60, limit=20)
    assert first["total"] == second["total"] == end["total"] == 61
    assert first["records"]["rank"].tolist() == list(range(1, 21))
    assert second["records"]["rank"].tolist() == list(range(21, 41))
    assert end["records"]["rank"].tolist() == [61]
    assert first["records"].iloc[0]["close"] == 5
    assert "unused_field" not in first["records"].columns
    assert service.ranking_table(offset=100, limit=20) == {"records": [], "total": 61, "offset": 100, "limit": 20}
    overview = service.ranking_overview()
    assert overview["points"] == [{"code": row["code"], "model_score": row["model_score"]} for row in ranking[:50]]
    assert overview["top15_statistics"]["daily_average_up_rate"] == 0.61
    snapshot = repo.latest_ranking_snapshot(ACTIVE_MODEL_NAME)
    assert (snapshot["trade_date"], snapshot["prediction_for_date"], snapshot["total"]) == ("2099-01-04", "2099-01-05", 61)
    assert repo.latest_ranking_snapshot("no_such_model") == {}
    assert repo.latest_ranking_table("no_such_model", 0, 20) == (0, [])
    assert repo.latest_ranking_overview("no_such_model") == ([], {})
