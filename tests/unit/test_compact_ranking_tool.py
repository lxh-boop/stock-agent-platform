import json
from unittest.mock import Mock

import pytest

from agent_graph.tools.ranking_tools import RankingArgs, build_ranking_tool, lookup_ranking
from core.user_scope import user_scope


SNAPSHOT = {"trade_date": "2026-05-08", "prediction_for_date": "2026-05-11",
            "model_name": "ranker", "model_version": "v1", "universe_size": 300}
ROWS = [{"stock_code": "600111", "stock_name": "甲公司", "rank": 18, "score": 0.7},
        {"stock_code": "000111", "stock_name": "乙公司", "rank": 19, "score": 0.7}]


def with_rows(rows):
    return {"snapshot_count": 1, "snapshots": [SNAPSHOT], "records": rows}


def test_dates_and_names_take_one_compact_read_and_preserve_original_ranks(monkeypatch):
    repo = Mock()
    repo.lookup_ranking.return_value = with_rows(ROWS)
    monkeypatch.setattr("agent_graph.tools.ranking_tools.PredictionRepository", lambda: repo)
    tool = build_ranking_tool({"user_id": "researcher"})
    answer = json.loads(tool.invoke({"prediction_for_date": "20260511", "securities": ["乙公司", "600111.SH"]}))
    query = repo.lookup_ranking.call_args.kwargs
    assert query["trade_date"] is None and query["prediction_for_date"] == "2026-05-11"
    assert query["securities"] == ["乙公司", "600111"] and query["rank_from"] is None
    assert repo.lookup_ranking.call_count == 1
    assert answer["records"] == ROWS
    assert answer["comparison"] == {"rank_gap": 1, "higher_ranked_code": "600111"}
    assert answer["equal_scores"] is True


def test_ambiguous_alias_requests_clarification_and_does_not_read_more_pages(monkeypatch):
    repo = Mock()
    repo.lookup_ranking.return_value = with_rows([])
    resolve = Mock(return_value={"status": "ambiguous", "candidates": ROWS})
    monkeypatch.setattr("application.security_lookup.resolve_security", resolve)
    result = lookup_ranking(repo, RankingArgs(securities=["平安"]))
    assert result["status"] == "security_ambiguous" and result["candidates"] == ROWS
    assert "comparison" not in result
    resolve.assert_called_once_with("平安", as_of="2026-05-08")
    assert repo.lookup_ranking.call_count == 1


def test_verified_alias_lookup_pins_second_read_to_original_snapshot(monkeypatch):
    repo = Mock()
    repo.lookup_ranking.side_effect = [with_rows([ROWS[1]]), with_rows(ROWS)]
    monkeypatch.setattr("application.security_lookup.resolve_security", lambda *args, **kwargs: {
        "status": "resolved", "candidates": [ROWS[0]]})
    result = lookup_ranking(repo, RankingArgs(securities=["甲方旧称", "000111"]))
    assert result["success"] and result["comparison"]["rank_gap"] == 1
    args = repo.lookup_ranking.call_args.kwargs
    assert args["securities"] == ["600111", "000111"]
    assert all(args[k] == SNAPSHOT[k] for k in ("trade_date", "prediction_for_date", "model_name", "model_version"))


def test_missing_stock_or_date_never_substitutes_a_different_snapshot():
    repo = Mock()
    repo.lookup_ranking.return_value = with_rows([ROWS[0]])
    result = lookup_ranking(repo, RankingArgs(securities=["600111", "600999"]))
    assert result["missing_securities"] == ["600999"] and not result["success"]
    assert "comparison" not in result
    repo.lookup_ranking.return_value = {"snapshot_count": 0}
    repo.ranking_date_range.return_value = {"latest_signal_date": "2026-05-08"}
    result = lookup_ranking(repo, RankingArgs(trade_date="2026-05-10"))
    assert result["status"] == "snapshot_missing" and "records" not in result


def test_scoped_owner_and_bounded_queries_are_enforced():
    tool = build_ranking_tool({"user_id": "researcher"})
    with user_scope("someone_else"):
        assert json.loads(tool.invoke({}))["status"] == "invalid_query"
    for args in (RankingArgs(rank_from=5, rank_to=60), RankingArgs(securities=["甲公司"], rank_to=6)):
        with pytest.raises(ValueError):
            lookup_ranking(Mock(), args)
