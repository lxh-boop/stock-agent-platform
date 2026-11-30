"""Scoped Artifact access; model sees IDs and bounded structured pages only."""
from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from agent_graph.runtime.artifacts import ArtifactStore, save_tool_result_artifact

MAX_PAGE_CHARS = 16000


def scoped_artifact(context: dict, artifact_id: str) -> dict:
    store = ArtifactStore(db_path=context.get("db_path"), output_dir=context.get("output_dir"))
    artifact = store.read_scoped(artifact_id, user_id=str(context.get("user_id") or ""),
        conversation_id=str(context.get("session_id") or ""), run_id=str(context.get("run_id") or ""))
    if not artifact:
        raise ValueError("artifact_unavailable_or_forbidden")
    return artifact


def scoped_result(context: dict, artifact_id: str) -> dict:
    return dict(scoped_artifact(context, artifact_id).get("content", {}).get("result") or {})


def bind_portfolio_refs(context: dict, artifact_id: str, *, as_of_time: str = "") -> list[dict]:
    """Resolve a current-run portfolio snapshot into authoritative GraphRefs.

    No model-generated stock list, SQL, filesystem path or arbitrary field
    selector participates in this business binding.
    """
    from agent_graph.financial_graph.contracts import GraphNodeKind

    artifact = scoped_artifact(context, artifact_id)
    content = artifact.get("content") or {}
    provenance = content.get("provenance") or {}
    if (provenance.get("producer_id") != "internal.portfolio.get_state"
            or provenance.get("run_id") != str(context.get("run_id") or "")):
        raise ValueError("current_run_portfolio_artifact_required")
    result = content.get("result") or {}
    data = result.get("data") or {}
    positions = data.get("portfolio_positions")
    if result.get("success") is not True or not isinstance(positions, list):
        raise ValueError("invalid_portfolio_artifact_contract")
    codes: list[str] = []
    for row in positions:
        if not isinstance(row, dict):
            raise ValueError("invalid_portfolio_position")
        code = str(row.get("stock_code") or row.get("code") or "").strip().upper()
        if not re.fullmatch(r"[0-9]{6}(?:\.(?:SH|SZ|BJ))?", code):
            raise ValueError("portfolio_position_code_invalid")
        code = code.split(".")[0]
        if code not in codes:
            codes.append(code)
    if not codes:
        raise ValueError("portfolio_empty")
    if len(codes) > 20:
        raise ValueError("portfolio_binding_exceeds_20_entities_select_subset")
    provider = context.get("_provider")
    if provider is None:
        raise ValueError("graph_provider_unavailable")
    refs = []
    for code in codes:
        ref = provider.identity.require_one(code, as_of_time=as_of_time)
        if ref.node_kind != GraphNodeKind.OBJECT or provider.provider_symbol(ref) != code:
            raise ValueError("portfolio_identity_mismatch")
        refs.append(ref.to_dict())
    return refs


def page_result(result: dict, field: str = "", offset: int = 0, limit: int = 10) -> dict:
    data = result.get("data", result)
    if not isinstance(data, dict):
        data = {"value": data}
    if not field:
        return {"success": True, "fields": sorted(str(k) for k in data),
                "sizes": {k: len(v) for k, v in data.items() if isinstance(v, (list, dict, str))},
                "note": "指定字段及偏移量读取，不使用文件路径。"}
    value: Any = data
    for part in field.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise ValueError("artifact_field_not_found")
    if isinstance(value, list):
        page = []
        for row in value[offset:offset+limit]:
            if len(json.dumps([*page, row], ensure_ascii=False, default=str)) > MAX_PAGE_CHARS:
                break
            page.append(row)
        if not page and offset < len(value):
            return {"success": False, "error_type": "artifact_row_too_large",
                    "message": "使用更具体的字段路径（含行索引）读取。"}
        return {"success": True, "field": field, "items": page, "total": len(value),
                "next_offset": offset+len(page) if offset+len(page)<len(value) else None}
    if isinstance(value, str):
        part = value[offset:offset+min(MAX_PAGE_CHARS, limit*1000)]
        return {"success": True, "field": field, "value": part, "total": len(value),
                "next_offset": offset+len(part) if offset+len(part)<len(value) else None}
    if isinstance(value, dict):
        if len(json.dumps(value, ensure_ascii=False, default=str)) > MAX_PAGE_CHARS:
            return {"success": True, "field": field, "fields": sorted(value),
                    "message": "指定更具体的子字段读取。"}
    return {"success": True, "field": field, "value": value}


def build_artifact_tool(context: dict) -> StructuredTool:
    class Args(BaseModel):
        artifact_id: str = Field(description="工具真实返回的 artifact_id")
        field: str = Field(default="", description="data 下的字段路径，空表示列出字段；支持列表索引")
        offset: int = Field(default=0, ge=0)
        limit: int = Field(default=10, ge=1, le=30)

    def read(artifact_id: str, field: str = "", offset: int = 0, limit: int = 10) -> dict:
        try:
            return page_result(scoped_result(context, artifact_id), field, offset, limit)
        except (ValueError, OSError, TypeError):
            return {"success": False, "error_type": "artifact_unavailable_or_forbidden",
                    "message": "该产物或字段不可读、过期或不存在。"}

    return StructuredTool.from_function(func=read, name="read_artifact", args_schema=Args,
        description="按授权 artifact_id 分页读取工具原始数据；仅能读取本账号、本会话或本运行的有效产物。")


def save_large_result(context: dict, definition, result: dict) -> dict:
    ref = save_tool_result_artifact(db_path=context.get("db_path"), output_dir=context.get("output_dir"),
        user_id=str(context["user_id"]), run_id=str(context["run_id"]),
        conversation_id=str(context.get("session_id") or ""), tool_name=definition.name,
        output_contracts=definition.output_contracts, result=result)
    return {k: ref[k] for k in ("artifact_id", "artifact_type", "contract", "version", "schema_id") if k in ref}
