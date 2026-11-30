"""Wrap legacy worker ``ToolDefinition`` contracts as LangChain tools.

Every legacy handler obeys ``execution_handler(arguments: dict, context: dict)
-> dict``, so one adapter covers the whole registry. Argument schemas are
derived from each definition's JSON Schema. Write-approval for gated tools is
enforced by the official ``HumanInTheLoopMiddleware`` at the agent level, not
here — tool bodies stay pure business logic.
"""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field, create_model

from agent_graph.toolbox.contracts import ToolDefinition, OP_READ
from agent_graph.messages_utils import extract_entity_refs

_NAME_PATTERN = re.compile(r"[^a-zA-Z0-9_-]")
_MAX_TOOL_NAME_LENGTH = 64
_MAX_RESULT_JSON = 24000

_JSON_TYPES: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
}


def sanitize_tool_name(tool_id: str) -> str:
    """Map legacy dotted ids (``evidence.search_news``) to function-name-safe ids."""

    name = _NAME_PATTERN.sub("_", str(tool_id or "tool").strip())
    return name[:_MAX_TOOL_NAME_LENGTH] or "tool"


def _python_type(prop_schema: dict[str, Any]) -> Any:
    prop_type = str(prop_schema.get("type") or "string").lower()
    if prop_type == "array":
        items = prop_schema.get("items")
        if isinstance(items, dict) and str(items.get("type") or "").lower() == "object":
            return list[dict[str, Any]]
        if isinstance(items, dict) and str(items.get("type") or "").lower() == "string":
            return list[str]
        return list[Any]
    if prop_type == "object":
        return dict[str, Any]
    enum = prop_schema.get("enum")
    if enum:
        from typing import Literal

        return Literal[tuple(str(item) for item in enum)]  # type: ignore[valid-type]
    return _JSON_TYPES.get(prop_type, str)


def args_model_from_schema(tool_id: str, input_schema: dict[str, Any]) -> type[BaseModel]:
    """Build a Pydantic model from a tool definition's JSON Schema subset."""

    properties = dict((input_schema or {}).get("properties") or {})
    required = set((input_schema or {}).get("required") or [])
    if not properties:
        # Contract-light tool: accept a free-form arguments object.
        return create_model(
            sanitize_tool_name(tool_id) + "_args",
            arguments=(dict[str, Any], Field(default_factory=dict, description="工具参数对象")),
        )
    fields: dict[str, Any] = {}
    for prop_name, prop_schema in properties.items():
        prop_schema = prop_schema if isinstance(prop_schema, dict) else {}
        annotation = _python_type(prop_schema)
        description = str(prop_schema.get("description") or "")
        if prop_name in required:
            fields[prop_name] = (annotation, Field(..., description=description))
        else:
            fields[prop_name] = (annotation | None, Field(default=None, description=description))
    return create_model(sanitize_tool_name(tool_id) + "_args", **fields)


def _normalize_raw_result(raw: Any, tool_id: str) -> dict[str, Any]:
    """Mirror ``toolbox.validation.normalise_raw_result`` essentials."""

    if isinstance(raw, dict) and "success" in raw:
        return raw
    if isinstance(raw, dict):
        return {"success": True, "message": "", "data": raw}
    return {
        "success": False,
        "message": f"工具 {tool_id} 返回了不可解析的结果",
        "data": {},
    }


def wrap_tool_definition(
    definition: ToolDefinition,
    context: dict[str, Any],
    *,
    worker_id: str = "",
) -> BaseTool:
    """Create one LangChain StructuredTool bound to a legacy execution handler."""

    input_schema = dict(definition.input_schema or {})
    properties = dict(input_schema.get("properties") or {})
    # Private identities are supplied by trusted runtime context, never the model.
    binds_user = "user_id" in properties
    if binds_user:
        properties.pop("user_id")
        input_schema["properties"] = properties
        input_schema["required"] = [v for v in input_schema.get("required", []) if v != "user_id"]
    artifact_binding = bool(context.get("_harness_enabled")) and definition.name in {
        "evidence.search_news", "evidence.search_rag"
    } and "object_refs" in properties
    if artifact_binding:
        properties["portfolio_artifact_id"] = {
            "type": "string",
            "description": "可选：本轮持仓查询返回的 artifact_id，程序绑定持仓证券；与 object_refs 二选一。",
        }
        input_schema["properties"] = properties
        input_schema["required"] = [v for v in input_schema.get("required", []) if v != "object_refs"]
    args_model = args_model_from_schema(definition.name, input_schema)

    def _execute(**kwargs: Any) -> dict[str, Any]:
        # With a fielded args schema, StructuredTool passes fields as kwargs;
        # the contract-light fallback passes a single ``arguments`` object.
        if set(kwargs) == {"arguments"} and isinstance(kwargs["arguments"], dict):
            arguments = dict(kwargs["arguments"])
        else:
            arguments = {key: value for key, value in kwargs.items() if value is not None}
        try:
            if binds_user:
                arguments["user_id"] = str(context.get("user_id") or "")
                if not arguments["user_id"]:
                    raise PermissionError("authenticated_user_required")
            elif "user_id" in arguments and str(arguments["user_id"]) != str(context.get("user_id") or ""):
                raise PermissionError("owner_mismatch")
            if artifact_binding:
                artifact_id = arguments.pop("portfolio_artifact_id", None)
                if artifact_id:
                    if arguments.get("object_refs"):
                        raise ValueError("provide_object_refs_or_portfolio_artifact_not_both")
                    from agent_graph.tools.artifact_tools import bind_portfolio_refs
                    arguments["object_refs"] = bind_portfolio_refs(
                        context, artifact_id, as_of_time=str(arguments.get("as_of_time") or ""))
                elif not arguments.get("object_refs"):
                    raise ValueError("object_refs_or_portfolio_artifact_required")
            raw = definition.execution_handler(arguments, dict(context))
            result = _normalize_raw_result(raw, definition.name)
        except Exception as exc:  # noqa: BLE001 - tool failures flow back to the agent loop
            result = {
                "success": False,
                "message": f"工具 {definition.name} 执行失败",
                "data": {},
                "errors": [str(exc)[:500]],
            }
        # Keep tool payloads compact for the LLM context window.
        if isinstance(result.get("data"), dict):
            original = result["data"]
            large = len(json.dumps(result, ensure_ascii=False, default=str)) > _MAX_RESULT_JSON
            portfolio = definition.name == "internal.portfolio.get_state"
            reference = {}
            if (large or portfolio) and context.get("_harness_enabled") and definition.operation_type == OP_READ and result.get("success") is True:
                try:
                    from agent_graph.tools.artifact_tools import save_large_result
                    reference = save_large_result(context, definition, result)
                except Exception:
                    result["warnings"] = list(result.get("warnings") or []) + ["artifact_storage_unavailable"]
            if large:
                summary = {k: v for k, v in original.items() if isinstance(v, (bool, int, float)) or v is None}
                summary["entity_refs"] = extract_entity_refs(original)[:8]
                summary["available_fields"] = sorted(original)
                summary.update(reference)
                summary.update({"truncated": True, "note": "使用 read_artifact 按字段读取原始结果" if reference else "原始结果未能保存，不能推测缺失数据"})
                # Do not leak a second copy via top-level records/sources.
                result = {"success": result.get("success"), "message": str(result.get("message") or "")[:600],
                          "warnings": [str(v)[:200] for v in (result.get("warnings") or [])[:10]],
                          "errors": [str(v)[:200] for v in (result.get("errors") or [])[:10]],
                          "data": summary}
            elif reference:
                result = {**result, "data": {**original, **reference}}
        return result

    return StructuredTool.from_function(
        func=_execute,
        name=sanitize_tool_name(definition.name),
        description=str(definition.description or definition.display_name or definition.name).strip(),
        args_schema=args_model,
    )


__all__ = ["wrap_tool_definition", "sanitize_tool_name", "args_model_from_schema"]
