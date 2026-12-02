"""Compact point-in-time ranking reads for the main research agent."""
from __future__ import annotations

import json
import re
from typing import Annotated

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from application.research_data_service import normalize_security, parse_day
from core.user_scope import current_owner, user_scope, validate_owner
from database.repositories.prediction_repository import PredictionRepository


class RankingArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trade_date: str | None = Field(default=None, description="信号日 YYYY-MM-DD，按原榜精确查询")
    prediction_for_date: str | None = Field(default=None, description="预测目标交易日。只给预测日时请只传此字段")
    securities: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(
        default=None, min_length=1, max_length=10, description="用户点名的公司原文或六位证券代码；传两只时自动比较名次")
    rank_from: int | None = Field(default=None, ge=1, description="名次区间起点（含），如最后入选/第一落选取 15")
    rank_to: int | None = Field(default=None, ge=1, description="名次区间终点（含），上述例子取 16。每次最多 50 名")
    code_prefix: str | None = Field(default=None, pattern=r"^[0-9]{1,6}$", description="只保留指定名次区间内匹配该前缀的证券代码")
    model_name: str | None = Field(default=None, max_length=128, description="仅在用户指定或同日多个模型时填返回的确切模型名称")
    model_version: str | None = Field(default=None, max_length=128, description="仅在用户指定或同一模型多个版本时填返回的确切版本")


def lookup_ranking(repo, args: RankingArgs):
    names = list(dict.fromkeys(s.strip() for s in args.securities or []))
    if names and (not all(names) or args.rank_from is not None or args.rank_to is not None or args.code_prefix):
        raise ValueError("按证券查询时请只提供名称或代码；按名次范围查询时请省略 securities")
    start = end = None
    if not names:
        start = args.rank_from or 1
        end = args.rank_to or args.rank_from or 10
        if end < start or end - start >= 50:
            raise ValueError("名次终点须大于等于起点，每次最多返回连续 50 名")
    requested = [normalize_security(s) if re.match(r"^[0-9]{6}(?:\.|$)", s) else s for s in names]
    filters = {
        "trade_date": parse_day(args.trade_date).isoformat() if args.trade_date else None,
        "prediction_for_date": parse_day(args.prediction_for_date).isoformat() if args.prediction_for_date else None,
        "model_name": args.model_name, "model_version": args.model_version,
        "securities": requested, "rank_from": start, "rank_to": end, "code_prefix": args.code_prefix,
    }
    data = repo.lookup_ranking(**filters)
    if not data["snapshot_count"]:
        return {"success": False, "status": "snapshot_missing", "available_range": repo.ranking_date_range(),
                "message": "没有符合所给日期与模型条件的榜单。覆盖范围只表示首末日期，中间可能有缺口。"}
    if data["snapshot_count"] > 1:
        return {"success": False, "status": "snapshot_ambiguous", "snapshot_count": data["snapshot_count"],
                "candidates": data["snapshots"], "message": "有多套榜单符合条件，请按信号日、预测日、模型或版本进一步选择"}
    snapshot = data["snapshots"][0]
    rows = data["records"] or []
    result = {"source": "model_prediction.ranking", "snapshot": snapshot}

    # Historical names from this snapshot take precedence over modern company aliases.
    # Only a verified resolution may substitute a code for a name absent from the snapshot.
    wanted = requested.copy()
    for i, name in enumerate(requested):
        existing = [r for r in rows if name in (r["stock_code"], r["stock_name"])]
        if len(existing) > 1:
            return {**result, "success": False, "status": "security_ambiguous", "query": names[i],
                    "candidates": existing[:10], "message": "名称对应多只证券，请用户选择确切代码"}
        if existing or (name.isascii() and name.isdigit()):
            continue
        from application.security_lookup import resolve_security
        identity = resolve_security(name, as_of=snapshot["trade_date"])
        if identity["status"] == "ambiguous":
            return {**result, "success": False, "status": "security_ambiguous", "query": names[i],
                    "candidates": identity["candidates"], "message": "请用户选择具体证券再查名次"}
        if identity["status"] == "resolved":
            wanted[i] = identity["candidates"][0]["stock_code"]

    if wanted != requested:
        filters.update(securities=wanted, trade_date=snapshot["trade_date"], prediction_for_date=snapshot["prediction_for_date"],
                       model_name=snapshot["model_name"], model_version=snapshot["model_version"])
        data = repo.lookup_ranking(**filters)
        if data["snapshot_count"] != 1:
            return {"success": False, "status": "snapshot_changed", "message": "查询期间榜单已更新，请重新选择同一快照"}
        rows = data["records"] or []
        result["snapshot"] = data["snapshots"][0]

    if len(rows) > 50:
        return {**result, "success": False, "status": "too_many_rows", "message": "符合条件的记录过多，请缩小证券或名次范围"}
    matched = {value for row in rows for value in (row["stock_code"], row["stock_name"])}
    missing = [names[i] for i, name in enumerate(wanted) if name not in matched]
    result.update(success=not missing, status="securities_missing" if missing else "ok",
                  records=rows, returned_count=len(rows), missing_securities=missing)
    if not missing and len(wanted) == 2 and len(rows) == 2:
        a, b = rows
        if a["rank"] is not None and b["rank"] is not None:
            result["comparison"] = {"rank_gap": abs(a["rank"] - b["rank"]),
                                    "higher_ranked_code": a["stock_code"] if a["rank"] != b["rank"] else None}
        if a["score"] is not None and b["score"] is not None:
            result["equal_scores"] = a["score"] == b["score"]
    return result


def build_ranking_tool(context):
    owner = context.get("user_id", "")

    def read(**arguments):
        try:
            validate_owner(owner)
            if current_owner() and current_owner() != owner:
                raise ValueError("榜单查询用户上下文不一致")
            with user_scope(owner):
                result = lookup_ranking(PredictionRepository(), RankingArgs(**arguments))
        except ValueError as exc:
            result = {"success": False, "status": "invalid_query", "message": str(exc)[:300]}
        except Exception:
            result = {"success": False, "status": "unavailable", "message": "榜单数据暂时不可用"}
        return json.dumps(result, ensure_ascii=False, default=str, allow_nan=False, separators=(",", ":"))

    return StructuredTool.from_function(
        read, name="internal_ranking_lookup", args_schema=RankingArgs,
        description="按精确日期查平台模型榜、比较多只股票的名次与模型分、查第几名或前 N 名符合代码前缀的股票。"
                    "直接返回目标记录、信号日和预测目标日；不需分页，也不需要预先猜证券代码。只反映排序，不提供实际涨跌。",
    )
