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


def test_overview_keeps_disclosures_and_media_claims_apart(monkeypatch):
    issuer = {"stock_code": "002916", "stock_name": "深南电路", "priority": 0}
    title = "深南电路：投资者关系活动记录表"
    fields = {"stock_code": "002916", "publish_time": "2025-11-20 10:00", "content_level": "full_text"}
    notice = dict(fields, chunk_id="n", news_id="notice", title=title, source="公告资料库", is_announcement=1,
                  chunk_text=title + " 数据来源：东方财富Choice数据 郑重声明：本站不保证资料完整性。")
    release = dict(notice, chunk_id="n2", news_id="notice2", chunk_text=title + " 本次调研在深圳举行。")
    media = dict(fields, chunk_id="m", news_id="media", title="深南电路：机构调研", source="媒体甲",
                 is_announcement=0, chunk_text="媒体甲转述订单饱满，整体设备利用率九成。")
    unrelated = dict(media, chunk_id="m2", source="媒体乙", chunk_text="记者估计今年订单增长。")
    rows = [notice, release, media, unrelated]
    monkeypatch.setattr(lookup, "security_candidates", lambda *a, **k: [issuer])
    monkeypatch.setattr(lookup, "published_stock_ranking", lambda *a: {"status": "ok", "rank": 1})
    monkeypatch.setattr(lookup, "announcement_chunks", lambda *a: rows)

    data = lookup.stock_research_brief("深南电路")
    evidence = data["evidence"]
    assert evidence["source_mode"] == "issuer_disclosures" and evidence["related_reports"] == []
    first, second = evidence["announcements"]
    assert (first["title"], first["content_level"], first["citation_scope"], first["excerpt"]) == (
        title, "title_only", "title_and_date", "")
    assert second["citation_scope"] == "quoted_excerpt" and "深圳" in second["excerpt"]
    output = json.dumps(data, ensure_ascii=False)
    assert all(v not in output for v in ("设备利用率", "记者估计", "媒体甲", "媒体乙", "Choice", "九成"))
    assert len(lookup.search_announcements("深南电路")["related_reports"]) == 2

    rows[:] = [media, unrelated]
    evidence = lookup.stock_research_brief("002916")["evidence"]
    assert evidence["source_mode"] == "media_only" and evidence["announcements"] == []
    assert [m["source"] for m in evidence["related_reports"]] == ["媒体甲"]
    assert "设备利用率" in evidence["related_reports"][0]["excerpt"] and "不能称为" in evidence["citation_rule"]
