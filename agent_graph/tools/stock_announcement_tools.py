"""Read-only security identity and announcement tools."""
from __future__ import annotations

import json

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from application.security_lookup import resolve_security, search_announcements, stock_research_brief
from core.user_scope import current_owner, user_scope, validate_owner


class SecurityArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    security: str = Field(min_length=2, max_length=100, description="用户点名的一家公司全名、简称或证券代码")
    as_of: str | None = Field(default=None, max_length=40, description="查询截止时点，收盘按当日北京时间15:00，留空为现在")


class AnnouncementArgs(SecurityArgs):
    query: str = Field(default="", max_length=400, description="用户关注的事项、产品或公告类型；留空按发布时间倒序")
    start_date: str | None = Field(default=None, max_length=10, description="可选的公告发布日期范围起点")
    limit: int = Field(default=4, ge=1, le=6, description="每类证据片段返回数")


def build_stock_announcement_tools(context):
    owner = str(context.get("user_id") or "")

    def read(fn, **kwargs):
        try:
            validate_owner(owner)
            if current_owner() and current_owner() != owner:
                raise ValueError("证券查询账号上下文不一致")
            with user_scope(owner):
                payload = {"success": True, "data": fn(**kwargs)}
        except ValueError as exc:
            payload = {"success": False, "message": str(exc)[:260]}
        except Exception:
            payload = {"success": False, "message": "证券资料查询暂时不可用"}
        return json.dumps(payload, ensure_ascii=False, default=str)

    def resolve(security: str, as_of: str | None = None):
        return read(resolve_security, mention=security, as_of=as_of)

    def announcements(**kwargs):
        return read(search_announcements, **kwargs)

    def brief(security: str, as_of: str | None = None):
        return read(stock_research_brief, security=security, as_of=as_of)

    return [
        StructuredTool.from_function(brief, name="get_stock_research_brief", args_schema=SecurityArgs,
            description="点名一只股票问怎么看、怎么样、表现如何或要求综合分析时首选。直接传用户给的公司名、简称或代码。"
                        "一次查询同股最近已入库的模型排名、风险和公告，返回信号日、预测目标日和出处；歧义返回候选。"),
        StructuredTool.from_function(resolve, name="resolve_stock_security", args_schema=SecurityArgs,
            description="按用户点名的公司、简称或代码查询证券身份。返回 ambiguous 时列出候选名称和代码询问用户。"),
        StructuredTool.from_function(announcements, name="search_stock_announcements", args_schema=AnnouncementArgs,
            description="点名公司核查公告、债券发行、注册、交易等事实时直接调用。按股票和截止时点返回公告及单列的同股报道。"
                        "用标题、片段编号逐项核对，只引用能支持所问事实的片段；同股相关材料可能不足。"
                        "ambiguous 时请用户选候选；scan_truncated 时可收窄日期。"),
    ]
