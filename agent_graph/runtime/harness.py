"""Single-agent middleware: tool discovery, bounded execution, and real telemetry.

The full admitted tool registry is still registered with LangChain. Dynamic
selection changes the schemas exposed to the model, not the approval policy.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import os
import re
from time import perf_counter
from typing import Annotated, Any

from langchain.agents.middleware import AgentMiddleware, AgentState, ModelCallLimitMiddleware, ToolCallLimitMiddleware
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphBubbleUp
from langgraph.managed.is_last_step import RemainingStepsManager
from pydantic import BaseModel, Field

GROUPS = (
    (("公告", "披露", "受理", "发行事项", "注册进展", "交易进展"), ("search_stock_announcements", "resolve_stock_security")),
    (("榜", "名次", "名次差", "排名", "排第", "前十", "前两名", "模型分", "并列", "信号日期"), ("internal_ranking_lookup",)),
    (("简称", "证券代码不确定", "哪家公司"), ("resolve_stock_security",)),
    (("持仓", "仓位", "组合", "账户", "资金", "余额", "风险", "portfolio", "position", "cash", "risk"),
     ("portfolio", "account", "risk_analyzer", "profile", "preview_", "confirm_pending")),
    (("新闻", "公告", "舆情", "证据", "rag", "news", "公告", "研报"),
     ("evidence_", "entity_resolve", "research_docs_")),
    (("回测", "因子", "策略", "收益", "回撤", "backtest", "factor", "strategy"),
     ("backtest", "factor", "strategy", "screen_stock_pool", "model_get_metrics")),
    (("预测", "推荐", "排名", "股票", "行情", "prediction", "ranking", "stock"),
     ("prediction", "ranking", "entity_resolve", "model_get_metrics")),
    (("供应链", "关系", "图谱", "路径", "供应商", "relationship", "graph"),
     ("graph_relations", "entity_resolve", "evidence_")),
    (("记住", "忘记", "笔记", "偏好", "memory", "note"),
     ("research_notes", "save_memory", "profile")),
    (("文档", "研报", "文件", "pdf", "document", "research_docs"),
     ("research_docs_", "evidence_search_rag")),
    (("审批", "确认", "批准", "交易", "买入", "卖出", "调仓", "approve", "trade"),
     ("preview_", "confirm_pending", "portfolio", "account")),
)
ALWAYS = {"search_tools", "read_artifact"}
HARNESS_VERSION = 2
GRAPH_STEP_LIMIT = 96
# A legacy round can use nine supersteps before the next model call; its final
# answer then needs six after-model nodes. Keep room for both plus graph exit.
FINAL_ANSWER_RESERVE = 16


def configured_int(name: str, default: int, upper: int) -> int:
    try:
        return max(1, min(upper, int(os.getenv(name, str(default)))))
    except (ValueError, TypeError):
        return default


def _stock_overview_query(query: str) -> bool:
    # This only orders the offered schemas. The model still chooses the tool
    # and passes the user's actual company mention through identity resolution.
    if any(term in query for term in (
        "组合", "持仓", "账户", "策略", "回测", "因子", "图谱", "供应链", "关系", "记住", "保存", "删除",
        "买入", "卖出", "下单", "调仓", "比较", "对比", "分别", "两只", "哪些", "筛选", "市场走势", "大盘", "板块",
    )):
        return False
    return any(term in query for term in (
        "个股", "这只股", "这支股", "这家公司", "怎么样", "怎么看", "表现如何", "如何看待", "分析一下",
        "分析下", "点评", "stock analysis", "stock overview",
    )) or bool(re.search(r"分析\s*[\u4e00-\u9fff0-9]{2,}", query))


def select_names(query: str, tools: list[Any], limit: int = 10) -> list[str]:
    q = str(query or "").lower()
    scores: dict[str, int] = {}
    for tool in tools:
        name = str(tool.name)
        if name in ALWAYS:
            continue
        score = 100 if name.lower() in q else 0
        if name == "get_stock_research_brief" and _stock_overview_query(q):
            score += 40
        for words, prefixes in GROUPS:
            if any(word in q for word in words) and any(p in name for p in prefixes):
                score += 10
        # Exact English tool-name components are useful when a model searches.
        score += sum(1 for word in re.findall(r"[a-z0-9]{3,}", q)
                     if word in name.lower().split("_"))
        if score:
            scores[name] = score
    return sorted(scores, key=lambda name: (-scores[name], name))[:limit]


def message_payload(message: Any) -> dict[str, Any]:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, TypeError):
            content = None
    if isinstance(content, dict):
        return content
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                try:
                    candidate = json.loads(part["text"])
                    if isinstance(candidate, dict):
                        return candidate
                except ValueError:
                    continue
    return {}


def discovery_tool(catalog: list[Any]) -> StructuredTool:
    class SearchArgs(BaseModel):
        query: str = Field(description="需要的业务能力、工具名或领域关键词")

    def search(query: str) -> dict:
        names = select_names(query, catalog, 12)
        # No match is not proof that no tool exists. Return the registered names,
        # then let the next request choose from a bounded set of names.
        if not names:
            names = [t.name for t in catalog if t.name not in ALWAYS][:12]
        return {"success": True, "discovered_tools": names,
                "catalog": [{"name": t.name, "description": str(t.description)[:180]}
                            for t in catalog if t.name in names],
                "note": "下一轮将提供这些工具的完整参数定义；写操作仍需原审批。"}

    return StructuredTool.from_function(func=search, name="search_tools",
        description="按业务需求发现当前系统已注册工具；所需工具未加载时先搜索，不授予任何权限。",
        args_schema=SearchArgs)


def selected_for_messages(messages: list[Any], tools: list[Any], limit: int) -> list[Any]:
    query = next((str(m.content) for m in reversed(messages) if isinstance(m, HumanMessage)), "")
    query = query.split("用户请求：")[-1]
    names = {t.name for t in tools}
    requested = {str(c.get("id")): str(c.get("name")) for m in messages
                 if isinstance(m, AIMessage) for c in m.tool_calls}
    # Trust discovery output only if tied to an actual search_tools request;
    # a news document cannot nominate a tool by embedding a JSON instruction.
    latest_discovered: list[str] = []
    for m in messages:
        if isinstance(m, ToolMessage) and requested.get(str(m.tool_call_id)) == "search_tools":
            latest_discovered = [str(n) for n in message_payload(m).get("discovered_tools", [])
                                 if str(n) in names]
    recent = [n for n in requested.values() if n in names and n not in ALWAYS]
    chosen = list(dict.fromkeys(latest_discovered + select_names(query, tools, limit) + recent[-4:]))
    if not chosen and not re.fullmatch(r"(?:用户请求：)?(?:你好|您好|hi|hello|谢谢|感谢)[！!。.\s]*", query.strip(), re.I):
        # Low-confidence requests retain a small useful entry set; search_tools
        # remains available for any omitted capability.
        chosen = [t.name for t in tools if any(s in t.name for s in
                  ("entity_resolve", "portfolio_get_state", "ranking_get_latest", "backtest_catalog"))]
    allowed = set(chosen[:limit]) | ALWAYS
    if "internal_ranking_lookup" in names and _scanning_rank_pages(messages):
        allowed -= {"read_artifact", "internal_ranking_get_latest"}
        allowed.add("internal_ranking_lookup")
    return [t for t in tools if t.name in allowed]


def _scanning_rank_pages(messages: list[Any]) -> bool:
    """After two consecutive broad reads of the same ranking, offer the indexed lookup."""
    calls = {}
    rank_artifacts = set()
    recent_pages = []
    for message in messages:
        if isinstance(message, HumanMessage):
            calls.clear()
            rank_artifacts.clear()
            recent_pages.clear()
        elif isinstance(message, AIMessage):
            calls.update((call["id"], call) for call in message.tool_calls)
        elif isinstance(message, ToolMessage):
            call = calls.get(message.tool_call_id, {})
            name = call.get("name")
            args = call.get("args") or {}
            if name == "internal_ranking_get_latest":
                data = message_payload(message).get("data") or {}
                if isinstance(data, dict) and data.get("artifact_id"):
                    rank_artifacts.add(data["artifact_id"])
            artifact = args.get("artifact_id")
            if name == "read_artifact" and isinstance(artifact, str) and artifact in rank_artifacts and args.get("field") == "records":
                recent_pages.append(artifact)
            else:
                recent_pages.clear()
    return len(recent_pages) >= 2 and recent_pages[-1] == recent_pages[-2]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class _BudgetState(AgentState):
    remaining_steps: Annotated[int, PrivateStateAttr, RemainingStepsManager]


class HarnessMiddleware(AgentMiddleware):
    state_schema = _BudgetState
    def __init__(self, context: dict[str, Any], *, dynamic: bool = True, telemetry_only: bool = False):
        super().__init__()
        self.context = context
        self.dynamic = dynamic
        self.telemetry_only = telemetry_only
        self.limit = configured_int("STOCK_AGENT_TOOL_CANDIDATES", 10, 40)
        self.model_limit = configured_int("STOCK_AGENT_MODEL_LIMIT", 20, 80)
        self.tool_limit = configured_int("STOCK_AGENT_TOOL_LIMIT", 30, 100)

    def wrap_model_call(self, request, handler):
        messages = list(request.state.get("messages") or [])
        ai = [m for m in messages if isinstance(m, AIMessage)]
        count = sum(len(m.tool_calls) for m in ai)
        # Reserve the final model call for a no-tools answer. The framework's
        # checkpoint-backed limits below remain the hard guard.
        # Leave room for the after-model and limit middleware to finish the graph.
        closing = not self.telemetry_only and (
            count >= self.tool_limit or len(ai) >= self.model_limit - 1
            or request.state.get("remaining_steps", GRAPH_STEP_LIMIT) <= FINAL_ANSWER_RESERVE
        )
        tools = list(request.tools)
        overrides = {}
        if closing:
            tools = []
            instruction = "现在是本轮最后一次模型调用。请直接依据已取得的结果答复用户，明确说明缺失的资料。"
            system_message = getattr(request, "system_message", None)
            if system_message is None:
                overrides["system_message"] = SystemMessage(content=instruction)
            else:
                content = system_message.content
                if isinstance(content, str):
                    content = content + "\n\n" + instruction
                else:
                    content = [*content, {"type": "text", "text": instruction}]
                overrides["system_message"] = system_message.model_copy(update={"content": content})
            warnings = self.context.get("_harness_warnings")
            message = "已到达本轮调用预算边界，停止新增工具；请核对仍缺失的证据。"
            if isinstance(warnings, list) and message not in warnings:
                warnings.append(message)
        elif self.dynamic:
            tools = selected_for_messages(messages, tools, self.limit)
        tracer = self.context.get("_tracer")
        nodes = getattr(tracer, 'nodes', None)
        node_id = nodes.start('model', '模型分析') if nodes else ''
        start = perf_counter()
        try:
            response = handler(request.override(tools=tools, **overrides))
        except Exception as exc:
            if nodes:
                from core.llm.failures import quota_failure
                failure = quota_failure(exc)
                nodes.emit(node_id, kind='model', label='模型分析', status='failed',
                           duration_ms=(perf_counter()-start)*1000,
                           message=failure['message'] if failure else '模型调用失败，请查看本次运行结果。')
            if tracer is not None:
                tracer.record_model_call(duration_ms=(perf_counter()-start)*1000,
                    usage=None, success=False, offered=len(tools), error_type=type(exc).__name__,
                    model_name=str(getattr(request.model, "model_name", "") or ""))
            raise
        tool_count = sum(len(m.tool_calls) for m in getattr(response, 'result', []) if isinstance(m, AIMessage))
        if nodes:
            nodes.emit(node_id, kind='model', label='模型分析', status='succeeded',
                       duration_ms=(perf_counter()-start)*1000,
                       message=f'已提出 {tool_count} 个工具调用' if tool_count else '本次模型调用已完成')
        if tracer is not None:
            usage = next((getattr(m, "usage_metadata", None) for m in getattr(response, "result", [])
                          if isinstance(m, AIMessage)), None)
            tracer.record_model_call(duration_ms=(perf_counter()-start)*1000,
                usage=usage, success=True, offered=len(tools),
                model_name=str(getattr(request.model, "model_name", "") or ""))
        # A nonconforming provider can request a tool even when offered none.
        # Never route that request to a registered tool or another model turn.
        if closing and tool_count:
            raise RuntimeError("本轮调用预算已到，模型仍在请求工具，未能生成最终答复。")
        return response

    def wrap_tool_call(self, request, handler):
        call = request.tool_call
        name, ident = str(call.get("name") or ""), str(call.get("id") or "")
        args = dict(call.get("args") or {})
        owner = str(self.context.get("user_id") or "")
        tracer = self.context.get("_tracer")
        nodes = getattr(tracer, 'nodes', None)
        node_id = nodes.start('tool', name) if nodes else ''
        started, tick = _now(), perf_counter()
        if "user_id" in args and str(args["user_id"]) != owner:
            if nodes:
                nodes.emit(node_id, kind='tool', label=name, status='failed',
                           duration_ms=(perf_counter()-tick)*1000, message='账号权限校验未通过，工具未执行')
            if tracer is not None:
                tracer.record_live_tool(name, ident, args, {"success": False, "errors": ["owner_mismatch"]}, started, _now(), perf_counter()-tick)
            return ToolMessage(content=json.dumps({"success": False, "error_type": "owner_mismatch"}),
                               tool_call_id=ident, name=name, status="error")
        try:
            result = handler(request)
        except GraphBubbleUp:
            if nodes:
                nodes.emit(node_id, kind='tool', label=name, status='waiting',
                           duration_ms=(perf_counter()-tick)*1000, message='执行已暂停，等待确认')
            # An interrupt is not a failed or executed business operation.
            raise
        except Exception as exc:
            if nodes:
                nodes.emit(node_id, kind='tool', label=name, status='failed',
                           duration_ms=(perf_counter()-tick)*1000, message='工具执行失败，请查看本次运行结果')
            if tracer is not None:
                tracer.record_live_tool(name, ident, args, {"success": False, "errors": [type(exc).__name__]},
                                        started, _now(), perf_counter()-tick)
            raise
        if tracer is not None:
            payload = message_payload(result)
            status = getattr(result, "status", None)
            # Transport success is not proof of business success.
            if status == "error":
                payload = {**payload, "success": False}
            if "success" not in payload:
                payload = {"success": None, "message": "business_status_unavailable"}
            if nodes:
                outcome = payload['success']
                nodes.emit(node_id, kind='tool', label=name,
                           status='failed' if outcome is False else 'succeeded' if outcome is True else 'completed',
                           duration_ms=(perf_counter()-tick)*1000,
                           message='工具执行失败' if outcome is False else '工具执行完成' if outcome is True else '工具已返回，业务状态未确认')
            # Only structured summary fields are recorded; never persist raw
            # external document text or personal notes a second time.
            tracer.record_live_tool(name, ident, args, payload, started, _now(), perf_counter()-tick)
        return result


class _ToolBudgetsMiddleware(AgentMiddleware):
    """Run the framework's independent limits in one checkpointed graph node."""

    state_schema = ToolCallLimitMiddleware.state_schema

    def __init__(self, limits: list[ToolCallLimitMiddleware]):
        super().__init__()
        self.limits = limits

    def after_model(self, state, runtime):
        messages = state.get("messages", [])
        if not messages or not isinstance(messages[-1], AIMessage) or not messages[-1].tool_calls:
            return None
        # Each framework limit owns one key in the same two counter maps.
        # Sequentially fold the updates just as separate nodes would. A request
        # blocked by both the per-tool and total cap gets a single ToolMessage.
        counts = {}
        blocked = {}
        for limit in self.limits:
            update = limit.after_model({**state, **counts}, runtime)
            if update:
                for key in ("thread_tool_call_count", "run_tool_call_count"):
                    counts[key] = update[key]
                for message in update.get("messages", []):
                    blocked.setdefault(message.tool_call_id, message)
        if blocked:
            counts["messages"] = list(blocked.values())
        return counts or None


def build_runtime_middleware(context: dict[str, Any], *, persisted: bool) -> list[Any]:
    def bounds(value: int) -> dict:
        # thread_id is per user/session/run, not the multi-turn chat session.
        return {"thread_limit": value, "run_limit": value} if persisted else {"run_limit": value}
    model_limit = configured_int("STOCK_AGENT_MODEL_LIMIT", 20, 80)
    tool_limit = configured_int("STOCK_AGENT_TOOL_LIMIT", 30, 100)
    search_limit = configured_int("STOCK_AGENT_SEARCH_LIMIT", 5, 30)
    tool_limits = [
        ToolCallLimitMiddleware(**bounds(tool_limit), exit_behavior="continue"),
        *[ToolCallLimitMiddleware(tool_name=name, **bounds(search_limit), exit_behavior="continue")
          for name in ("evidence_search_news", "evidence_search_rag", "search_tools")],
    ]
    # LangChain calls after_model hooks in reverse registration order. Keep
    # the original node names when resuming a v1 persisted approval.
    if context.get("_harness_version", HARNESS_VERSION) == HARNESS_VERSION:
        tool_limits = [_ToolBudgetsMiddleware(list(reversed(tool_limits)))]
    return [
        ModelCallLimitMiddleware(**bounds(model_limit), exit_behavior="error"),
        *tool_limits,
        HarnessMiddleware(context, dynamic=os.getenv("STOCK_AGENT_DYNAMIC_TOOLS", "1") != "0"),
    ]
