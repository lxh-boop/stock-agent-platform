import json
from types import SimpleNamespace

import pytest

from agent_graph.runtime.harness import select_names
from agent_graph.tools.stock_announcement_tools import build_stock_announcement_tools
from application import security_lookup as lookup
from core.user_scope import user_scope


def test_brief_resolves_once_and_returns_partial_evidence(monkeypatch):
    seen = []
    issuer = {"stock_code": "002916", "stock_name": "深南电路", "priority": 1}
    def candidates(mention, cutoff, **kwargs):
        seen.append(("resolve", mention, cutoff))
        return [issuer]
    def ranking(code, cutoff):
        seen.append(("ranking", code, cutoff))
        return {"status":"ok", "prediction_id":"rank-id", "rank":3}
    def notices(code, since, cutoff, limit):
        seen.append(("news", code, cutoff))
        raise OSError("upstream unavailable")
    monkeypatch.setattr(lookup, "security_candidates", candidates)
    monkeypatch.setattr(lookup, "published_stock_ranking", ranking)
    monkeypatch.setattr(lookup, "announcement_chunks", notices)
    brief = next(t for t in build_stock_announcement_tools({"user_id": "one"}) if t.name == "get_stock_research_brief")
    args = {"security": "公司曾用名", "as_of": "2025-11-27T07:00:00Z"}
    data = json.loads(brief.invoke(args))["data"]
    assert data["status"] == "partial" and data["ranking"]["prediction_id"] == "rank-id"
    assert data["evidence"]["status"] == "unavailable"
    assert [s[:2] for s in seen] == [("resolve", "公司曾用名"), ("ranking", "002916"), ("news", "002916")]
    assert {s[2] for s in seen} == {"2025-11-27 15:00:00"}
    with user_scope("two"):
        assert not json.loads(brief.invoke(args))["success"]
    assert len(seen) == 3


@pytest.mark.parametrize("rows,state", [
    ([], "not_found"),
    ([{"stock_code": "000001", "stock_name":"平安银行", "priority": 2},
      {"stock_code": "601318", "stock_name":"中国平安", "priority": 2}], "ambiguous"),
])
def test_brief_does_not_guess_an_issuer(monkeypatch, rows, state):
    monkeypatch.setattr(lookup, "security_candidates", lambda *a, **k: rows)
    monkeypatch.setattr(lookup, "published_stock_ranking", lambda *a: pytest.fail("unexpected ranking"))
    monkeypatch.setattr(lookup, "announcement_chunks", lambda *a: pytest.fail("unexpected news"))
    result = lookup.stock_research_brief("平安")
    assert result["status"] == state and len(result["candidates"]) == len(rows)


def test_overview_exposure_preserves_specialist_tools():
    catalog = [SimpleNamespace(name=n) for n in (
        "internal_ranking_get_latest", "internal_ranking_lookup", "get_stock_research_brief",
        "save_factor_strategy", "search_stock_announcements", "preview_adjust_position",
    )]
    for query in ("你觉得深南电路这只股票怎么样？", "请分析一下招商银行", "002916 怎么看"):
        assert select_names(query, catalog, 1) == ["get_stock_research_brief"]
    for query in ("比较两只股票的名次", "帮我买入深南电路股票", "帮我保存策略", "查询公司公告"):
        assert "get_stock_research_brief" not in select_names(query, catalog, 1)
