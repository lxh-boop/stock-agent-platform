"""Unit tests for the single-agent (agent-as-tool) engine.

Offline: structured specialist loops use ``GenericFakeChatModel``, approval
uses ``InMemorySaver``, and the graph registry is a minimal real ToolRegistry.
"""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

import agent_graph.graph as graph_module
from agent_graph.messages_utils import summarize_messages
from agent_graph.tools.main_tools import _trim_tool_result, build_read_tools
from agent_graph.tools.runtime import AgentResources


class _ToolAwareFakeChatModel(GenericFakeChatModel):
    """GenericFakeChatModel without bind_tools; create_agent requires it."""

    def bind_tools(self, tools, **kwargs):  # noqa: ANN001, ANN003 - test stub
        return self


def _fake_model(script: str = "好的，任务完成。") -> GenericFakeChatModel:
    return _ToolAwareFakeChatModel(messages=iter([AIMessage(content=script)] * 10000))


def _tool_loop_model(messages: list[AIMessage]) -> GenericFakeChatModel:
    # No cycling: replaying the same tool_call id would trip create_agent's
    # synthetic-tool-message branch (returns 'model', not a legal destination).
    return _ToolAwareFakeChatModel(messages=iter(list(messages)))


def _resources(registry=None, provider=None) -> AgentResources:
    return AgentResources(
        store=None, provider=provider, impact_service=None, tool_registry=registry,
        context={"user_id": "tester", "session_id": "sess_test", "run_id": "run_test"}
    )


def _initial_state(query: str = "帮我看看最新排名") -> dict[str, Any]:
    return {
        "query": query,
        "user_id": "tester",
        "session_id": "sess_test",
        "reply_language": "zh",
        "run_id": "run_test",
    }


def _read_tool_definition(name: str, payload: dict[str, Any]):
    from agent_graph.toolbox.contracts import ToolDefinition
    from agent_graph.toolbox.validation import result_schema, schema

    def handler(arguments, context):
        return {"success": True, "message": "ok", "data": payload}

    return ToolDefinition(
        name=name,
        display_name=name,
        description="Function: test read\nApplies when: needed\nNot for: writes\nPreconditions: none\nMain inputs: none\nMain outputs: payload\nSide effects: none",
        input_schema=schema({"top_k": {"type": "integer"}}),
        output_schema=result_schema(["payload"]),
        execution_handler=handler,
    )


def _gated_write_tool_definition(name: str):
    from agent_graph.toolbox.contracts import OP_WRITE, ToolDefinition
    from agent_graph.toolbox.validation import result_schema, schema

    def handler(arguments, context):
        return {"success": True, "message": "已写入", "data": {"written": True}}

    return ToolDefinition(
        name=name,
        display_name=name,
        description="Function: test write\nApplies when: needed\nNot for: reads\nPreconditions: approved\nMain inputs: none\nMain outputs: flag\nSide effects: write",
        input_schema=schema({}),
        output_schema=result_schema(["written"]),
        execution_handler=handler,
        operation_type=OP_WRITE,
        requires_approval=True,
    )


# --------------------------------------------------------------------------
# tool layer
# --------------------------------------------------------------------------


def test_read_tools_built_from_registry():
    from agent_graph.toolbox.registry import ToolRegistry

    registry = ToolRegistry(
        [
            _read_tool_definition("evidence.search_news", {"records": [1]}),
            _read_tool_definition("internal.ranking.get_latest", {"records": []}),
        ]
    )
    tools = build_read_tools(registry, {"user_id": "tester"})
    names = {tool.name for tool in tools}
    assert "evidence_search_news" in names
    assert "internal_ranking_get_latest" in names
    assert "risk_analyzer" not in names  # provider rides the run context, absent in stubs


def test_trim_tool_result_strips_secrets():
    trimmed = _trim_tool_result(
        {"success": True, "message": "ok", "confirmation_token": "secret", "data": {"plan_id": "p1", "confirmation_token": "x"}}
    )
    assert "secret" not in trimmed
    assert "p1" in trimmed


# --------------------------------------------------------------------------
# graph flow
# --------------------------------------------------------------------------


def test_general_question_answered_without_tools():
    resources = _resources()
    graph = graph_module.build_agent_graph(_fake_model("你好！有什么可以帮你？"), resources, {}, checkpointer=InMemorySaver())
    result = graph.invoke(_initial_state("你好"), {"configurable": {"thread_id": "t1"}})
    answer, _calls, _refs = summarize_messages(result.get("messages") or [])
    assert answer
    assert result.get("pending_approval") is None


def test_domain_tool_invocation_inside_agent_loop():
    from agent_graph.toolbox.registry import ToolRegistry

    registry = ToolRegistry([_read_tool_definition("evidence.search_news", {"records": [{"news_id": "n1"}]})])
    model = _tool_loop_model(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "evidence_search_news", "args": {"object_refs": [{"node_id": "n1", "kind": "OBJECT"}]}, "id": "c1"}],
            ),
            AIMessage(content="根据证据：有 1 条新闻。"),
        ]
    )
    graph = graph_module.build_agent_graph(model, _resources(registry), {}, checkpointer=InMemorySaver())
    result = graph.invoke(_initial_state(), {"configurable": {"thread_id": "t2"}})
    answer, calls, _refs = summarize_messages(result.get("messages") or [])
    assert answer
    assert any(call["tool"] == "evidence_search_news" for call in calls)


def test_write_tool_interrupts_then_executes_after_approval():
    from agent_graph.toolbox.registry import ToolRegistry

    write_name = "database.write_portfolio_graph_context"
    registry = ToolRegistry([_gated_write_tool_definition(write_name)])
    model = _tool_loop_model(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "database_write_portfolio_graph_context", "args": {}, "id": "c1"}],
            ),
            AIMessage(content="写入完成。"),
        ]
    )
    graph = graph_module.build_agent_graph(model, _resources(registry), {}, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t3"}}
    result = graph.invoke(_initial_state("写入组合上下文"), config)
    assert result.get("__interrupt__") or result.get("pending_approval")
    answers = {
        getattr(intr, "id"): {"type": "approve"}
        for intr in result.get("__interrupt__") or ()
    }
    resumed = graph.invoke(Command(resume=answers), config=config)
    answer, calls, _refs = summarize_messages(resumed.get("messages") or [])
    assert answer
    assert any(call["tool"] == "database_write_portfolio_graph_context" for call in calls)


def test_write_tool_rejection_ends_run_with_cancel_answer():
    from agent_graph.toolbox.registry import ToolRegistry

    write_name = "database.write_evidence_graph_context"
    registry = ToolRegistry([_gated_write_tool_definition(write_name)])
    model = _tool_loop_model(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "database_write_evidence_graph_context", "args": {}, "id": "c1"}],
            ),
            AIMessage(content="已按用户要求取消该操作。"),
        ]
    )
    graph = graph_module.build_agent_graph(model, _resources(registry), {}, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t4"}}
    result = graph.invoke(_initial_state("写入证据上下文"), config)
    answers = {
        getattr(intr, "id"): {"type": "reject", "message": "用户拒绝了该操作"}
        for intr in result.get("__interrupt__") or ()
    }
    resumed = graph.invoke(Command(resume=answers), config=config)
    answer, _calls, _refs = summarize_messages(resumed.get("messages") or [])
    # middleware rejection feeds a synthetic ToolMessage; the model closes the loop
    assert answer


@pytest.mark.parametrize("tool_name", ["run_strategy_backtest", "analyze_factors", "screen_factor_strategy", "save_factor_strategy"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_research_tools_wait_for_user_approval(monkeypatch, tool_name, decision):
    from application.backtest_service import BacktestService
    from application.strategy_service import StrategyService
    seen = []
    monkeypatch.setattr(BacktestService, "submit", lambda spec, **kw: seen.append((tool_name, spec)) or {"task_id":"test", "task_type":"backtest.run", "owner_id":"tester", "status":"queued"})
    monkeypatch.setattr(StrategyService, "save", lambda ident, spec, **kw: seen.append((tool_name, spec)) or {"strategy_id":ident})
    monkeypatch.setattr(graph_module, "build_research_docs_tools", lambda warnings: [])
    spec = {"start_date":"2026-01-05", "end_date":"2026-01-05" if tool_name=="screen_factor_strategy" else "2026-02-05", "factors":[{"field":"MA5"}]}
    model = _tool_loop_model([AIMessage(content="",tool_calls=[{"name":tool_name,"args":{"spec":spec},"id":"research"}]),AIMessage(content="研究操作已处理。")])
    graph = graph_module.build_agent_graph(model, _resources(), {}, checkpointer=InMemorySaver())
    config = {"configurable":{"thread_id":tool_name+decision}}
    result = graph.invoke(_initial_state("研究策略"),config)
    assert result.get("__interrupt__") and not seen
    answers = {getattr(intr,"id"):{"type":decision} for intr in result["__interrupt__"]}
    graph.invoke(Command(resume=answers),config=config)
    assert len(seen)==(1 if decision=="approve" else 0)


@pytest.mark.parametrize('tool_name,args', [
    ('save_strategy_from_report', {'run_id':'11111111-1111-4111-8111-111111111111'}),
    ('rerun_factor_strategy', {'strategy_id':'11111111-1111-4111-8111-111111111111','expected_version':2}),
    ('delete_factor_strategy', {'strategy_id':'11111111-1111-4111-8111-111111111111','expected_version':2}),
    ('save_memory', {'op':'add','slug':'research-cost','title':'研究费率','content':'回测费率假设万分之三',
        'request_id':'11111111-1111-4111-8111-111111111111','explicit_user_request':True}),
])
@pytest.mark.parametrize('decision',['approve','reject'])
def test_new_strategy_and_note_tools_use_real_interrupt_gate(monkeypatch,tool_name,args,decision):
    from application.strategy_service import StrategyService
    from application.research_notes_service import ResearchNotesService
    seen=[]
    monkeypatch.setattr(StrategyService,'from_report',lambda *a,**k: seen.append(tool_name) or {'strategy_id':a[0]})
    monkeypatch.setattr(StrategyService,'rerun',lambda *a,**k: seen.append(tool_name) or {'task_id':'t','owner_id':'tester','task_type':'backtest.run'})
    monkeypatch.setattr(StrategyService,'delete',lambda *a,**k: seen.append(tool_name) or {'deleted':True})
    monkeypatch.setattr(ResearchNotesService,'save',lambda *a,**k: seen.append(tool_name) or {'saved':True})
    monkeypatch.setattr(graph_module,'build_research_docs_tools',lambda warnings:[])
    model=_tool_loop_model([AIMessage(content='',tool_calls=[{'name':tool_name,'args':args,'id':'gated-new'}]),AIMessage(content='已处理研究请求。')])
    graph=graph_module.build_agent_graph(model,_resources(),{},checkpointer=InMemorySaver())
    config={'configurable':{'thread_id':'new:'+tool_name+decision}}
    result=graph.invoke(_initial_state('研究策略'),config)
    assert result.get('__interrupt__') and not seen
    answers={getattr(item,'id'):{'type':decision} for item in result['__interrupt__']}
    graph.invoke(Command(resume=answers),config=config)
    assert len(seen)==(1 if decision=='approve' else 0)


def _day7_state(query):
    state = _initial_state(query)
    state["messages"] = graph_module.build_initial_messages(state)
    return state


def test_day7_enabled_discovery_binds_real_model_schema(monkeypatch):
    from unittest.mock import Mock
    from agent_graph.toolbox.registry import ToolRegistry

    offered = []
    def bind(self, tools, **kwargs):
        offered.append({t.name if hasattr(t, "name") else t.get("function", {}).get("name")
                        for t in tools})
        return self
    monkeypatch.setattr(_ToolAwareFakeChatModel, "bind_tools", bind)
    monkeypatch.setattr(graph_module, "build_research_docs_tools", lambda warnings: [])
    monkeypatch.setenv("STOCK_AGENT_DYNAMIC_TOOLS", "1")
    resources = _resources(ToolRegistry([_read_tool_definition("evidence.search_news", {"records": [1]})]))
    tracer = Mock()
    resources.context.update(_harness_enabled=True, _tracer=tracer)
    model = _tool_loop_model([
        AIMessage(content="", tool_calls=[{"name": "search_tools", "args": {"query": "新闻"}, "id": "d1"}]),
        AIMessage(content="", tool_calls=[{"name": "evidence_search_news", "args": {"top_k": 1}, "id": "d2"}]),
        AIMessage(content="证据已返回。"),
    ])
    graph = graph_module.build_agent_graph(model, resources, {}, checkpointer=InMemorySaver())
    result = graph.invoke(_day7_state("查询我的持仓"), {"configurable": {"thread_id": "day7-discovery"}})
    answer, calls, _ = summarize_messages(result["messages"])
    assert answer == "证据已返回。"
    assert any("search_tools" in row and "evidence_search_news" not in row for row in offered)
    assert any("evidence_search_news" in row for row in offered)
    assert {c["tool"] for c in calls} >= {"search_tools", "evidence_search_news"}
    assert tracer.record_model_call.call_count == 3
    assert any(c.args[0] == "evidence_search_news" and c.args[3]["success"] is True
               for c in tracer.record_live_tool.call_args_list)


@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("version", [1, 2])
def test_day7_enabled_hitl_keeps_real_side_effect_gate(monkeypatch, decision, version):
    from dataclasses import replace
    from agent_graph.toolbox.registry import ToolRegistry

    seen = []
    name = "database.write_portfolio_graph_context"
    definition = replace(_gated_write_tool_definition(name), execution_handler=lambda arguments, context:
                         seen.append(arguments) or {"success": True, "data": {"written": True}})
    monkeypatch.setattr(graph_module, "build_research_docs_tools", lambda warnings: [])
    monkeypatch.setenv("STOCK_AGENT_DYNAMIC_TOOLS", "0")
    resources = _resources(ToolRegistry([definition]))
    resources.context.update(_harness_enabled=True, _harness_version=version)
    model = _tool_loop_model([
        AIMessage(content="", tool_calls=[{"name": "database_write_portfolio_graph_context", "args": {}, "id": "w1"}]),
        AIMessage(content="审批已处理。"),
    ])
    saver = InMemorySaver()
    graph = graph_module.build_agent_graph(model, resources, {}, checkpointer=saver)
    config = {"configurable": {"thread_id": "day7-hitl-" + decision}}
    result = graph.invoke(_day7_state("写入组合图谱"), config)
    assert result.get("__interrupt__") and not seen
    answers = {getattr(i, "id"): {"type": decision} for i in result["__interrupt__"]}
    resumed_graph = graph_module.build_agent_graph(model, resources, {}, checkpointer=saver)
    result = resumed_graph.invoke(Command(resume=answers), config)
    assert summarize_messages(result["messages"])[0]
    assert len(seen) == int(decision == "approve")


def test_day7_enabled_parallel_calls_respect_run_budget(monkeypatch):
    from dataclasses import replace
    from agent_graph.toolbox.registry import ToolRegistry

    seen = []
    name = "evidence.search_news"
    definition = replace(_read_tool_definition(name, {"records": []}),
                         execution_handler=lambda arguments, context:
                         seen.append(arguments) or {"success": True, "data": {"records": []}})
    monkeypatch.setattr(graph_module, "build_research_docs_tools", lambda warnings: [])
    monkeypatch.setenv("STOCK_AGENT_DYNAMIC_TOOLS", "0")
    monkeypatch.setenv("STOCK_AGENT_TOOL_LIMIT", "1")
    resources = _resources(ToolRegistry([definition]))
    resources.context["_harness_enabled"] = True
    model = _tool_loop_model([
        AIMessage(content="", tool_calls=[
            {"name": "evidence_search_news", "args": {"top_k": 1}, "id": "b1"},
            {"name": "evidence_search_news", "args": {"top_k": 2}, "id": "b2"},
        ]),
        AIMessage(content="已根据有限证据回答。"),
    ])
    graph = graph_module.build_agent_graph(model, resources, {}, checkpointer=InMemorySaver())
    graph.invoke(_day7_state("查新闻"), {"configurable": {"thread_id": "day7-budget"}})
    assert len(seen) == 1


def test_eleven_model_calls_deliver_answer_through_normal_graph_exit(monkeypatch):
    from unittest.mock import Mock
    from langchain_core.tools import tool
    from agent_graph.runtime.harness import GRAPH_STEP_LIMIT

    executed = []

    @tool
    def lookup(row: int) -> str:
        """Read one numbered row of the deterministic fixture."""
        executed.append(row)
        return str(row)

    monkeypatch.setattr(graph_module, "build_read_tools", lambda *_: [lookup])
    monkeypatch.setattr(graph_module, "build_research_docs_tools", lambda warnings: [])
    monkeypatch.setenv("STOCK_AGENT_DYNAMIC_TOOLS", "0")
    monkeypatch.setenv("STOCK_AGENT_MODEL_LIMIT", "20")
    monkeypatch.setenv("STOCK_AGENT_TOOL_LIMIT", "30")
    turns = []
    for batch in ([0, 1], *([n] for n in range(2, 11))):
        turns.append(AIMessage(content="", tool_calls=[
            {"name": "lookup", "args": {"row": n}, "id": f"read-{n}"} for n in batch
        ]))
    turns.append(AIMessage(content="依据已取回的评分和公告作答。"))
    resources = _resources()
    tracer = Mock()
    resources.context.update(_harness_enabled=True, _tracer=tracer)
    saver = InMemorySaver()
    graph = graph_module.build_agent_graph(_tool_loop_model(turns), resources, {}, checkpointer=saver)
    config = {"configurable": {"thread_id": "eleven-model-turns"}, "recursion_limit": GRAPH_STEP_LIMIT}
    result = graph.invoke(_day7_state("个股研究"), config)

    answer, calls, _ = summarize_messages(result["messages"])
    assert answer == turns[-1].content
    assert tracer.record_model_call.call_count == len(calls) == 11
    assert sorted(executed) == list(range(11))
    steps = [entry.metadata["step"] for entry in saver.list(config)
             if entry.config["configurable"]["checkpoint_ns"].startswith("agent:")]
    assert 0 < max(steps) < GRAPH_STEP_LIMIT


@pytest.mark.parametrize("complies", [True, False])
def test_terminal_model_call_executes_no_tool(monkeypatch, complies):
    from unittest.mock import Mock

    monkeypatch.setenv("STOCK_AGENT_MODEL_LIMIT", "1")
    monkeypatch.setattr(graph_module, "build_research_docs_tools", lambda warnings: [])
    resources = _resources()
    tracer = Mock()
    resources.context.update(_harness_enabled=True, _tracer=tracer)
    message = AIMessage(content="现有证据不足。") if complies else AIMessage(
        content="", tool_calls=[{"name": "analyze_factors", "args": {}, "id": "unsolicited-write"}],
    )
    model = _tool_loop_model([message])
    graph = graph_module.build_agent_graph(model, resources, {}, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "terminal-model-call"}}
    if complies:
        result = graph.invoke(_day7_state("分析因子"), config)
        assert summarize_messages(result["messages"])[0] == message.content
        assert not result.get("__interrupt__")
    else:
        with pytest.raises(RuntimeError, match="未能生成最终答复"):
            graph.invoke(_day7_state("分析因子"), config)
    assert tracer.record_model_call.call_count == 1
    assert tracer.record_model_call.call_args.kwargs["offered"] == 0
    tracer.record_live_tool.assert_not_called()


def test_graph_budget_reserves_a_text_only_turn_even_if_more_reads_are_possible(monkeypatch):
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.tools import tool
    from agent_graph.runtime.harness import GRAPH_STEP_LIMIT

    reads = []
    turns = []

    @tool
    def lookup() -> str:
        """Read a deterministic fixture."""
        reads.append(True)
        return "read"

    class RepeatWhileToolsAvailable(_ToolAwareFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self.bind(can_read=any(t.name == "lookup" for t in tools))

        def _generate(self, messages, **kwargs):
            can_read = kwargs.get("can_read", False)
            turns.append(can_read)
            if can_read:
                msg = AIMessage(content="", tool_calls=[{
                    "name": "lookup", "args": {}, "id": f"read-{len(turns)}",
                }])
            else:
                assert "最后一次模型调用" in messages[0].content
                msg = AIMessage(content="现有证据有限。")
            return ChatResult(generations=[ChatGeneration(message=msg)])

    monkeypatch.setattr(graph_module, "build_read_tools", lambda *_: [lookup])
    monkeypatch.setattr(graph_module, "build_research_docs_tools", lambda warnings: [])
    monkeypatch.setenv("STOCK_AGENT_DYNAMIC_TOOLS", "0")
    monkeypatch.setenv("STOCK_AGENT_MODEL_LIMIT", "80")
    monkeypatch.setenv("STOCK_AGENT_TOOL_LIMIT", "100")
    resources = _resources()
    resources.context["_harness_enabled"] = True
    saver = InMemorySaver()
    graph = graph_module.build_agent_graph(RepeatWhileToolsAvailable(messages=iter([])),
                                           resources, {}, checkpointer=saver)
    config = {"configurable": {"thread_id": "graph-budget"}, "recursion_limit": GRAPH_STEP_LIMIT}
    result = graph.invoke(_day7_state("研究股票"), config)
    assert summarize_messages(result["messages"])[0] == "现有证据有限。"
    assert 0 < len(reads) < 79
    assert turns == [True] * len(reads) + [False]


def test_overlapping_search_and_global_limits_account_for_each_tool_response_once(monkeypatch):
    from langchain_core.messages import ToolMessage
    from agent_graph.toolbox.registry import ToolRegistry

    monkeypatch.setenv("STOCK_AGENT_SEARCH_LIMIT", "1")
    monkeypatch.setenv("STOCK_AGENT_TOOL_LIMIT", "2")
    monkeypatch.setattr(graph_module, "build_research_docs_tools", lambda warnings: [])
    resources = _resources(ToolRegistry([_read_tool_definition("evidence.search_news", {})]))
    resources.context["_harness_enabled"] = True
    model = _tool_loop_model([
        AIMessage(content="", tool_calls=[{"name": "search_tools", "args": {"query": "新闻"}, "id": "s1"}]),
        AIMessage(content="", tool_calls=[
            {"name": "evidence_search_news", "args": {}, "id": "news"},
            {"name": "search_tools", "args": {"query": "公告"}, "id": "s2"},
        ]),
        AIMessage(content="已标明缺失的资料。"),
    ])
    graph = graph_module.build_agent_graph(model, resources, {}, checkpointer=InMemorySaver())
    result = graph.invoke(_day7_state("查新闻"), {"configurable": {"thread_id": "overlapping-caps"}})
    responses = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert sorted(m.tool_call_id for m in responses) == ["news", "s1", "s2"]
    assert [m.tool_call_id for m in responses if m.status == "error"] == ["s2"]
