from __future__ import annotations

import argparse
import json
import os
from datetime import datetime

import numpy as np
import pandas as pd

from config import (
    ACTIVE_RANKING_MODEL_METRICS_PATH,
    LATEST_RAW_DATA_PATH,
    OUTPUT_DIR,
    RANKING_LATEST_PATH,
    ensure_dirs,
)
from data_tushare import (
    build_market_data_window,
    get_token,
    init_tushare_pro,
)
from database.repositories import PredictionRepository
from database.ranking_factor_store import open_ranking_factor_store
from ranking_runtime import (
    ACTIVE_MODEL_BACKEND,
    ACTIVE_MODEL_NAME,
    ACTIVE_MODEL_VERSION,
    generate_active_ranking,
)
from universe import get_stock_pool


DISCLAIMER = "本项目仅用于机器学习、金融数据分析和项目展示，不构成投资建议，不用于实盘交易。"
DEFAULT_EXTERNAL_MODEL_BACKEND = ACTIVE_MODEL_BACKEND


def _persist_runtime_ranking(ranking: pd.DataFrame, *, connection=None) -> int:
    records = ranking.where(pd.notna(ranking), None).to_dict(orient="records")
    db_path = os.environ.get("STOCK_AGENT_DB_PATH") or None
    persisted = PredictionRepository(db_path).replace_snapshot(
        records,
        source_kind="ranking",
        exclusive_scope=True,
        connection=connection,
    )
    if len(persisted) != len(records):
        raise RuntimeError(
            "runtime_ranking_persistence_count_mismatch:"
            f"source={len(records)}:persisted={len(persisted)}"
        )
    return len(persisted)


def normalize_raw_data(df: pd.DataFrame, stock_pool: dict[str, str]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    frame = df.copy()
    frame["code"] = frame["code"].astype(str).str.zfill(6)
    frame["date"] = pd.to_datetime(frame["date"])
    frame = frame[frame["code"].isin(set(stock_pool))].copy()
    mapped_names = frame["code"].map(stock_pool)
    if "name" not in frame.columns:
        frame["name"] = mapped_names
    else:
        frame["name"] = mapped_names.fillna(frame["name"])
    if "pct_chg" not in frame.columns:
        frame["pct_chg"] = np.nan
    if "vwap" not in frame.columns:
        frame["vwap"] = frame["close"]
    if "turnover" not in frame.columns:
        frame["turnover"] = 0.0
    needed = [
        "date", "code", "name", "open", "close", "high", "low",
        "volume", "amount", "pct_chg", "vwap", "turnover", "adj_factor",
    ]
    frame = frame[[column for column in needed if column in frame.columns]]
    return (
        frame.dropna(subset=["open", "close", "high", "low"])
        .sort_values(["code", "date"])
        .reset_index(drop=True)
    )


def merge_raw_data(
    old_df: pd.DataFrame,
    new_df: pd.DataFrame,
    stock_pool: dict[str, str],
) -> pd.DataFrame:
    if old_df is None or old_df.empty:
        data = new_df.copy()
    elif new_df is None or new_df.empty:
        data = old_df.copy()
    else:
        data = pd.concat([old_df, new_df], ignore_index=True)
    data["code"] = data["code"].astype(str).str.zfill(6)
    data["date"] = pd.to_datetime(data["date"])
    data = data.drop_duplicates(["code", "date"], keep="last")
    return normalize_raw_data(data, stock_pool)


def _historical_validation(ranking_report: dict) -> dict:
    validation = dict(ranking_report.get("validation") or {})
    primary_split = str(validation.get("primary_split") or "")
    primary = dict(validation.get(primary_split) or {})
    training = dict(ranking_report.get("training") or {})
    baseline = float(primary.get("universe_up_rate") or 0.0)
    top5 = float(primary.get("top5_precision") or 0.0)
    top10 = float(primary.get("top10_precision") or 0.0)
    top15 = float(primary.get("top15_precision") or 0.0)
    return {
        "valid_test_days": int(primary.get("days") or 0),
        "test_start_date": str(primary.get("start_date") or ""),
        "test_end_date": str(primary.get("end_date") or ""),
        "train_end_date": str(training.get("trained_through") or ""),
        "best_epoch": None,
        "universe_next_day_up_probability": baseline,
        "top5_next_day_up_probability": top5,
        "top10_next_day_up_probability": top10,
        "top15_next_day_up_probability": top15,
        "top5_lift_vs_universe": top5 - baseline,
        "top10_lift_vs_universe": top10 - baseline,
        "top15_lift_vs_universe": top15 - baseline,
        "all_topk_above_universe": all(value > baseline for value in (top5, top10, top15)),
        "target_precision": float(validation.get("target_precision") or 0.55),
        "target_met": bool(validation.get("target_met", False)),
        "promotion_status": str(validation.get("promotion_status") or ""),
    }


def active_ranker_daily_update(
    token: str | None = None,
    fetch_workers: int | None = None,
    trade_date: str | None = None,
) -> tuple[pd.DataFrame, dict]:
    from core.market_scope import require_personal_market_download
    require_personal_market_download()
    token = get_token(token)
    ensure_dirs()
    print("=" * 80)
    print("[Active Ranker Daily Update]", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 80)
    pro = init_tushare_pro(token)
    market_window = build_market_data_window(pro)
    signal_date = str(trade_date or market_window["expected_signal_date"])
    if signal_date != str(market_window["expected_signal_date"]):
        raise ValueError(f"目标日期已过期或尚未就绪：requested={signal_date}, ready={market_window['expected_signal_date']}")
    prediction_date = str(market_window["prediction_target_date"])
    from application.daily_market_factors import calculate_market_factors, persist_market_inputs
    from config import ACTIVE_RANKING_FEATURE_DIR, CSI300_POOL_CACHE_PATH, PAPER_MARKET_OHLC_CACHE_PATH, UNIVERSE
    from core.user_scope import owned_path, current_owner, user_schema
    from database.alpha158_store import read_market_context_rows
    from ranking_runtime.daily_market_inputs import download_market_day, load_daily_stock_pool
    from psycopg import sql

    feature_dir = owned_path(ACTIVE_RANKING_FEATURE_DIR)
    raw_path = owned_path(LATEST_RAW_DATA_PATH)
    with open_ranking_factor_store() as store:
        if not current_owner() or store.schema != user_schema(current_owner()):
            raise ValueError("alpha158_user_schema_required")
        store.conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("personal-daily:" + store.schema,))
        pool = (load_daily_stock_pool(owned_path(CSI300_POOL_CACHE_PATH), pro=pro, signal_date=signal_date)
                if UNIVERSE == "csi300" else get_stock_pool(token=token))
        prices, quotes, frames = download_market_day(
            pro=pro, signal_date=signal_date, stock_pool=pool, feature_dir=feature_dir,
            raw_path=raw_path, paper_path=owned_path(PAPER_MARKET_OHLC_CACHE_PATH),
        )
        feature_refresh = persist_market_inputs(store, signal_date, quotes, frames, feature_dir, raw_path)
        alpha_stats, _ = calculate_market_factors(store, signal_date, prices, feature_dir)
        feature_data = read_market_context_rows(
            store.conn, sql.Identifier(store.schema, "alpha158_daily"), signal_date, sorted(prices),
        )
        ranking, ranking_report = generate_active_ranking(
            signal_date=signal_date, prediction_date=prediction_date, candidate_codes=prices,
            feature_data=feature_data, feature_dir=feature_dir, factor_store=store,
        )
        persisted_count = _persist_runtime_ranking(ranking, connection=store.conn)
    ranking.to_csv(RANKING_LATEST_PATH, index=False, encoding="utf-8-sig")
    date_text = signal_date.replace("-", "")[:8]
    dated_path = os.path.join(OUTPUT_DIR, f"ranking_{date_text}_{ACTIVE_MODEL_NAME}.csv")
    ranking.to_csv(dated_path, index=False, encoding="utf-8-sig")

    metrics = {
        "model_name": ACTIVE_MODEL_NAME,
        "model_backend": ACTIVE_MODEL_BACKEND,
        "model_version": ACTIVE_MODEL_VERSION,
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "update_type": "daily_registered_cross_sectional_ranking",
        "prediction_horizon": "next_trading_day_T_plus_1",
        "prediction_signal_date": signal_date,
        "prediction_date": prediction_date,
        "ranking_rows": int(len(ranking)),
        "database_ranking_rows": persisted_count,
        "runtime_data_authority": "database/model_prediction",
        "model_feature_source": "postgres_daily_ranking_factors",
        "model_native_output": "cross_sectional_rank_score",
        "ranking_basis": "two_member_daily_percentile_rank_fusion",
        "individual_up_probability_available": False,
        "feature_refresh": feature_refresh,
        "alpha158_storage": alpha_stats,
        "ranking": ranking_report,
        "historical_validation": _historical_validation(ranking_report),
        "disclaimer": DISCLAIMER,
    }
    metrics_path = os.path.abspath(ACTIVE_RANKING_MODEL_METRICS_PATH)
    os.makedirs(os.path.dirname(metrics_path), exist_ok=True)
    temporary = metrics_path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(metrics, file, ensure_ascii=False, indent=2)
        file.write("\n")
    os.replace(temporary, metrics_path)
    print(f"[Save] latest ranking -> {RANKING_LATEST_PATH}")
    print(f"[Save] dated ranking -> {dated_path}")
    print(f"[Save] active model metrics -> {metrics_path}")
    print(ranking.head(15)[["rank", "code", "name", "model_score"]])
    return ranking, metrics


def run_post_prediction_ai_adjustment(
    user_id: str = "default",
    top_k: int = 50,
    output_dir: str = OUTPUT_DIR,
    db_path: str | None = None,
    paper_trading_enabled: bool = False,
    dry_run: bool = False,
):
    from pipelines.daily_update_pipeline import run_daily_update_pipeline
    from pipelines.schemas import PipelineContext

    context = PipelineContext(
        user_id=user_id,
        trade_date="latest",
        top_k=int(top_k),
        output_dir=output_dir,
        db_path=db_path,
        dry_run=bool(dry_run),
        paper_trading_enabled=bool(paper_trading_enabled),
    )
    steps = ["prediction", "rag", "scoring"]
    if paper_trading_enabled:
        steps.append("paper")
    steps.append("report")
    return run_daily_update_pipeline(context, steps)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--token", type=str, default="", help="可选；默认读取本地配置或环境变量。")
    parser.add_argument("--base-version", type=str, default="latest", help="兼容参数。")
    parser.add_argument(
        "--model-backend",
        type=str,
        default=DEFAULT_EXTERNAL_MODEL_BACKEND,
        help="稳定的主动排名模型后端别名。",
    )
    parser.add_argument("--checkpoint-path", type=str, default="", help="兼容参数；模型资产由注册清单解析。")
    parser.add_argument("--fetch-workers", type=int, default=None)
    parser.add_argument("--trade-date", default=None, help="调度器确定的信号日；禁止子进程改成其他日期。")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    backend = str(args.model_backend or DEFAULT_EXTERNAL_MODEL_BACKEND).strip()
    if backend != ACTIVE_MODEL_BACKEND:
        raise ValueError(
            f"仅支持主动排名模型后端 {ACTIVE_MODEL_BACKEND}；actual={backend}"
        )
    active_ranker_daily_update(token=args.token or None, fetch_workers=args.fetch_workers, trade_date=args.trade_date)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
