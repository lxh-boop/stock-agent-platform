from types import SimpleNamespace
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent_graph.runtime.harness import select_names, selected_for_messages, discovery_tool, HarnessMiddleware
from agent_graph.runtime.context_builder import history_text
from agent_graph.tools.artifact_tools import page_result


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
    output = history_text(rows,user_id="alice",session_id="one",query="当前问题")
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
