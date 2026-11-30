"""Deployment-owned shared market data policy; identities remain account scoped."""
from __future__ import annotations

import os
import re
from pathlib import Path

SHARED_SCHEMA = "stock_shared_market"
SHARED_TABLES = (
    "market_data_daily", "model_prediction", "stock_basic", "stock_alias",
    "news_event", "news_chunk", "news_embedding", "news_stock_mapping",
    "news_mapping_concept_stock_map", "news_mapping_news_items",
    "news_mapping_news_stock_links", "news_mapping_stock_alias", "news_mapping_stock_master",
    "alpha158_daily", "alpha158_state", "backtest_index_cache",
)


def shared_market_enabled() -> bool:
    mode = os.environ.get("STOCK_MARKET_DATA_MODE", "personal").strip()
    if mode not in {"personal", "shared"}:
        raise ValueError("invalid_market_data_mode")
    return mode == "shared"


def market_schema(owner: str) -> str:
    from core.user_scope import user_schema
    return SHARED_SCHEMA if shared_market_enabled() else user_schema(owner)


def shared_data_root() -> Path:
    root = os.environ.get("STOCK_SHARED_DATA_ROOT", "").strip()
    if not root or not Path(root).is_absolute():
        raise RuntimeError("shared_market_data_root_required")
    return Path(root).resolve()


def require_personal_market_download() -> None:
    if shared_market_enabled():
        raise ValueError("共享数据模式使用现有数据库，不再为个人下载行情；请联系管理员统一更新数据。")


def validate_source_schema(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value) or value == SHARED_SCHEMA:
        raise ValueError("invalid_shared_market_source_schema")
    return value
