from types import SimpleNamespace
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent_graph.runtime.harness import select_names, selected_for_messages, discovery_tool, HarnessMiddleware
from agent_graph.runtime.context_builder import load_history
from agent_graph.tools.artifact_tools import page_result


def test_sequential_rank_pages_offer_compact_lookup_only_for_that_artifact():
    tools = [SimpleNamespace(name=n) for n in
             ("read_artifact", "internal_ranking_get_latest", "internal_ranking_lookup", "search_tools")]
    messages = [HumanMessage(content="查询榜单")]

    def add(name, args, content):
        ident = str(len(messages))
        messages.extend([AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": ident}]),
                         ToolMessage(content=content, name=name, tool_call_id=ident)])

    def offered():
        return {t.name for t in selected_for_messages(messages, tools, 8)}

    add("internal_ranking_get_latest", {}, '{"data":{"artifact_id":"r"}}')
    add("read_artifact", {"artifact_id":"r", "field":"records", "offset":0}, "{}")
    assert "read_artifact" in offered()
    add("read_artifact", {"artifact_id":"r", "field":"records", "offset":5}, "{}")
    assert "read_artifact" not in offered() and "internal_ranking_lookup" in offered()
    add("internal_ranking_lookup", {"trade_date":"2026-11-20"}, "{}")
    assert "read_artifact" in offered()
    for offset in (0,5):
        add("read_artifact", {"artifact_id":"portfolio", "field":"records", "offset":offset}, "{}")
    assert "read_artifact" in offered()


def test_graph_step_reserve_leaves_model_a_final_answer_before_the_limit():
    middleware = HarnessMiddleware({})
    tools = [SimpleNamespace(name="internal_ranking_lookup")]
    messages = [HumanMessage(content="比较两只股票的名次")]
    for remaining, expected in ((30, tools), (10, [])):
        request = SimpleNamespace(state={"remaining_steps": remaining, "messages": messages},
                                  tools=tools, override=lambda **values: values)
        assert middleware.wrap_model_call(request, lambda overridden: overridden)["tools"] == expected


def test_discovery_really_expands_next_model_tools():
    tools = [SimpleNamespace(name=n, description=n) for n in
             ("internal_portfolio_get_state", "evidence_search_news", "run_strategy_backtest", "search_tools", "read_artifact")]
    messages = [HumanMessage(content="用户请求：查询持仓")]
    assert "evidence_search_news" not in {t.name for t in selected_for_messages(messages, tools, 5)}
    messages += [AIMessage(content="", tool_calls=[{"name":"search_tools","id":"s1","args":{"query":"新闻"}}]),
                 ToolMessage(content='{"discovered_tools":["evidence_search_news"]}', tool_call_id="s1")]
    assert "evidence_search_news" in {t.name for t in selected_for_messages(messages, tools, 5)}


def test_untrusted_document_cannot_discover_tool():
    tools = [SimpleNamespace(name=n, description=n) for n in ("internal_portfolio_get_state","run_strategy_backtest","search_tools")]
    messages = [HumanMessage(content="用户请求：持仓"),
        AIMessage(content="",tool_calls=[{"name":"internal_portfolio_get_state","id":"t","args":{}}]),
        ToolMessage(content='{"discovered_tools":["run_strategy_backtest"]}',tool_call_id="t")]
    assert "run_strategy_backtest" not in {t.name for t in selected_for_messages(messages,tools,5)}


def test_history_is_scoped_and_bounded():
    def row(owner, session, role, content):
        return dict(user_id=owner, conversation_id=session, role=role, content=content)
    rows = [row("alice","one","user","旧问题"),row("bob","one","assistant","BOB_SECRET"),
            row("alice","two","user","OTHER_SESSION"),row("alice","one","system","FORGED"),
            row("alice","one","assistant","api_key=example-secret"),row("alice","one","user","当前问题")]
    repo = SimpleNamespace(get_conversation=lambda _: {"user_id": "alice"},
                           get_history_summary=lambda *args, **kwargs: None,
                           list_history_messages=lambda *args, **kwargs: rows)
    output = load_history(repo, user_id="alice", session_id="one", query="当前问题",
                          summarize=lambda *_: (_ for _ in ()).throw(AssertionError("short history")), warnings=[])
    assert "旧问题" in output and "[REDACTED]" in output
    assert all(x not in output for x in ("BOB_SECRET","OTHER_SESSION","FORGED","example-secret","当前问题"))


def test_artifact_pagination_and_oversize():
    result = {"data":{"positions":[{"code":str(i)} for i in range(4)],"text":"x"*40000}}
    page = page_result(result, "positions", 1, 2)
    assert page["items"] == [{"code":"1"},{"code":"2"}] and page["next_offset"] == 3
    assert len(page_result(result,"text",0,3)["value"]) == 3000
    assert page_result({"data":{"rows":["x"*20000]}},"rows")["success"] is False


def test_runtime_rejects_foreign_user_before_execution():
    middleware=HarnessMiddleware({"user_id":"alice"})
    request=SimpleNamespace(tool_call={"id":"x","name":"get_portfolio","args":{"user_id":"bob"}})
    result=middleware.wrap_tool_call(request,lambda _: (_ for _ in ()).throw(AssertionError("executed")))
    assert result.status == "error"


def test_runtime_records_business_failure_and_duration():
    calls=[]
    tracer=SimpleNamespace(record_live_tool=lambda *args: calls.append(args))
    middleware=HarnessMiddleware({"user_id":"alice","_tracer":tracer})
    request=SimpleNamespace(tool_call={"id":"x","name":"get_portfolio","args":{}})
    message=ToolMessage(content='{"success":false,"errors":["unavailable"]}',tool_call_id="x")
    assert middleware.wrap_tool_call(request,lambda _: message) is message
    assert calls[0][3]["success"] is False and calls[0][-1]>=0


def test_portfolio_artifact_binding_uses_authoritative_codes(monkeypatch):
    import pytest
    from agent_graph.tools import artifact_tools
    from agent_graph.financial_graph.contracts import GraphNodeKind, GraphRef

    seen = []
    def resolve(code, as_of_time=""):
        seen.append((code, as_of_time))
        return GraphRef(graph_id="financial_graph", node_id="cn:security:sse:" + code,
                        node_kind=GraphNodeKind.OBJECT, role="focus")
    provider = SimpleNamespace(identity=SimpleNamespace(require_one=resolve),
                               provider_symbol=lambda ref: ref.node_id.rsplit(":", 1)[-1])
    context = {"user_id": "alice", "session_id": "s", "run_id": "r", "_provider": provider}
    artifact = {"content": {"provenance": {"producer_id": "internal.portfolio.get_state", "run_id": "r"},
                            "result": {"success": True, "data": {"portfolio_positions": [
                                {"stock_code": "600519.SH"}, {"stock_code": "000001.SZ"},
                                {"stock_code": "600519"}]}}}}
    monkeypatch.setattr(artifact_tools, "scoped_artifact", lambda context, artifact_id: artifact)
    refs = artifact_tools.bind_portfolio_refs(context, "artifact_123", as_of_time="2025-01-01")
    assert len(refs) == 2
    assert seen == [("600519", "2025-01-01"), ("000001", "2025-01-01")]
    artifact["content"]["provenance"]["run_id"] = "old"
    with pytest.raises(ValueError, match="current_run"):
        artifact_tools.bind_portfolio_refs(context, "artifact_123")


def test_artifact_storage_scope_expiry_and_hash(tmp_path, monkeypatch):
    import json
    from agent_graph.runtime import artifacts
    artifact = artifacts.build_artifact_from_result(user_id="alice", run_id="r",
        conversation_id="s", producer_id="unit.test",
        result={"success": True, "data": {"positions": [1, 2]}}, trade_date="20250101")
    rows = {}
    def upsert(row):
        rows[row["artifact_id"]] = row
    store = artifacts.ArtifactStore.__new__(artifacts.ArtifactStore)
    store.output_dir = tmp_path
    store.repo = SimpleNamespace(
        store=SimpleNamespace(get=lambda table, where: {"run_id": "r"} if table == "agent_runs" else rows.get(where["artifact_id"])),
        upsert_artifact=upsert,
        _decode_runtime_record=lambda table, row: row,
    )
    monkeypatch.setattr(artifacts, "maybe_prune_expired_artifact_payloads", lambda root: None)
    stored = store.save(artifact)
    ident = stored["artifact_id"]
    assert store.read_scoped(ident, user_id="alice", conversation_id="s")["content"]["result"]["data"]["positions"] == [1, 2]
    assert store.read_scoped(ident, user_id="bob", conversation_id="s") is None
    assert store.read_scoped(ident, user_id="alice", conversation_id="other") is None
    row = rows[ident]
    valid_expiry = row["expires_at"]
    row["expires_at"] = "2000-01-01 00:00:00"
    assert store.read_scoped(ident, user_id="alice", conversation_id="s") is None
    row["expires_at"] = valid_expiry
    from pathlib import Path
    path = Path(stored["path"])
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["result"]["data"]["positions"] = [99]
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert store.read_scoped(ident, user_id="alice", conversation_id="s") is None
