import json

import pytest

from agent_graph.tools.stock_announcement_tools import build_stock_announcement_tools
from application import security_lookup
from core.user_scope import current_owner, user_scope


def candidate(code="600196", name="复星医药", priority=0):
    return {"stock_code": code, "stock_name": name, "source": "model_prediction", "priority": priority}


def material(ident, *, name="复星医药", code="600196", labels='["600196"]', announced=1,
             published="2025-11-27 14:59:00", text="注射用药品注册申请获受理"):
    return {"chunk_id": ident, "news_id": ident + "_doc", "stock_code": code, "stock_codes_json": labels,
            "title": name + "：" + text, "chunk_text": name + "：" + text, "trade_date": "2025-11-27",
            "publish_time": published, "is_announcement": announced, "source": "测试公告源"}


def test_issuer_and_exchange_and_asof_resolution(monkeypatch):
    calls = []
    def candidates(mention, cutoff, *, current_master):
        calls.append((mention, cutoff, current_master))
        return [candidate()]
    monkeypatch.setattr(security_lookup, "security_candidates", candidates)
    result = security_lookup.resolve_security("600196.SH", "2025-11-27T07:00:00Z")
    assert result["status"] == "resolved"
    assert result["candidates"][0]["stock_code"] == "600196"
    assert calls == [("600196", "2025-11-27 15:00:00", False)]
    assert result["as_of"] == "2025-11-27 15:00:00"
    with pytest.raises(ValueError):
        security_lookup.resolve_security("600196.SZ")


@pytest.mark.parametrize("rows,status", [
    ([], "not_found"), ([candidate(priority=2)], "ambiguous"),
    ([candidate("601318","中国平安",1),candidate("000001","平安银行",2)], "ambiguous"),
])
def test_ambiguous_and_missing_never_search_another_company(monkeypatch, rows, status):
    monkeypatch.setattr(security_lookup, "security_candidates", lambda *args, **kwargs: rows)
    monkeypatch.setattr(security_lookup, "announcement_chunks", lambda *args: pytest.fail("unresolved issuer queried"))
    result = security_lookup.search_announcements("平安", as_of="2025-11-27")
    assert result["status"] == status
    assert not result["announcements"] and not result["related_reports"]
    assert [s["stock_code"] for s in result["candidates"]] == [s["stock_code"] for s in rows]


def test_announcements_disambiguate_issuer_publication_time_and_source_type(monkeypatch):
    monkeypatch.setattr(security_lookup, "security_candidates", lambda *args, **kwargs: [candidate()])
    rows = [material("a"), material("s", announced=0), material("other", code="601988"),
            material("mis-tagged-issuer", name="其他公司"), material("bad-label", labels="bad"),
            material("counterparty-report", name="其他公司", announced=0, text="与复星医药签约"),
            material("conflicting",labels='["601988"]'), material("joint",labels='["600196","601988"]'),
            material("unknown-time", published="unknown"), material("same-day-date-only", published="2025-11-27"),
            material("earlier",published="2025-11-25T23:00:00+08:00"),
            material("later",published="2025-11-27T07:01:00Z")]
    def chunks(code, start, end, limit):
        assert (code, start, end) == ("600196", "2025-11-26", "2025-11-27 15:00:00")
        return rows
    monkeypatch.setattr(security_lookup, "announcement_chunks", chunks)
    tool = {t.name:t for t in build_stock_announcement_tools({"user_id": "account_one"})}["search_stock_announcements"]
    inputs = {"security": "复星医药", "query": "注册申请", "as_of":"2025-11-27T07:00:00Z", "start_date": "20251126"}
    response = json.loads(tool.invoke(inputs))
    assert response["success"] and response["data"]["status"] == "evidence_found"
    assert [x["chunk_id"] for x in response["data"]["announcements"]] == ["a"]
    assert [x["chunk_id"] for x in response["data"]["related_reports"]] == ["s"]
    assert not current_owner()
    with user_scope("account_two"):
        assert not json.loads(tool.invoke(inputs))["success"]
