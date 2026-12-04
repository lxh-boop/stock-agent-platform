"""Atomic administrator publication of shared prices, Alpha158, rankings and their files.

All public rows and the immutable generation pointer are committed together. Provider
downloads and resumable cache writes are confined to a private, unpublished directory.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

import numpy as np
import pandas as pd
from psycopg import sql

from core import tushare_cache
from core.alpha158_contract import as_date
from core.market_release import (
    FEATURES,
    PAPER,
    POOL,
    PUBLICATION,
    RAW,
    RELEASES,
    published_generation,
    release_directory,
)
from core.market_scope import SHARED_SCHEMA, shared_data_root, shared_market_enabled, validate_source_schema
from core.user_scope import current_owner
from database.alpha158_store import read_market_context_rows
from database.connection import get_connection
from database.postgres_config import PostgresSettings
from database.ranking_factor_store import RankingFactorStore

_WRITE_TABLES = ("market_data_daily", "alpha158_daily", "alpha158_state", "model_prediction")
_FEATURE_FILES = (
    "daily_basic.csv",
    "moneyflow.csv",
    "index_daily.csv",
    "margin_detail.csv",
    "moneyflow_hsgt.csv",
    "stock_basic.csv",
)


class PublicationError(RuntimeError):
    """Safe operational reason; does not contain provider responses or credentials."""


def source_schema(conn) -> str:
    rows = conn.execute(
        """
        SELECT DISTINCT u.view_name,u.table_schema,u.table_name
        FROM information_schema.view_table_usage u JOIN information_schema.tables t
          ON (t.table_schema,t.table_name)=(u.table_schema,u.table_name)
        WHERE u.view_schema=%s AND u.view_name=ANY(%s) AND t.table_type='BASE TABLE'
    """,
        (SHARED_SCHEMA, list(_WRITE_TABLES)),
    ).fetchall()
    schemas = {row["table_schema"] for row in rows}
    if (
        len(schemas) != 1
        or len(rows) != len(_WRITE_TABLES)
        or {row["view_name"] for row in rows} != set(_WRITE_TABLES)
        or any(row["view_name"] != row["table_name"] for row in rows)
    ):
        raise PublicationError("shared_market_source_views_missing_or_mixed")
    return validate_source_schema(schemas.pop())


def _configured_publication_token() -> str:
    """Resolve the publisher's deployment secret independently of account settings."""
    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if token:
        return token
    name = os.environ.get("STOCK_TUSHARE_TOKEN_FILE", "").strip()
    if name:
        path = Path(name)
        return path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    return ""


def _seed(source: Path, destination: Path):
    if destination.is_file() or not source.is_file():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Cache writers replace files atomically, so a hard link never dirties the old release.
    try:
        os.link(source, destination)
    except OSError:
        temporary = destination.with_suffix(".seed-tmp")
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)


def prepare_stage(root: Path, published: Path, signal: str, source: str):
    releases = root / RELEASES
    releases.mkdir(exist_ok=True)
    if releases.is_symlink():
        raise PublicationError("invalid_shared_release_directory")
    generation = (
        uuid5(NAMESPACE_URL, f"shared-market-seed:{source}").hex if published == root else published.name
    )
    stage = releases / f"pending-{signal}-{generation}"
    if stage.is_symlink():
        raise PublicationError("invalid_shared_release_directory")
    stage.mkdir(exist_ok=True)
    for relative in (RAW, RAW.with_suffix(".offsets.sqlite3"), PAPER, PAPER.with_suffix(".last-day.json"),
                     POOL, POOL.with_name("csi300_stock_pool.last_good.csv")):
        _seed(published / relative, stage / relative)
    if published == root and not (stage / RAW).is_file():
        for old_name in ("train_raw_stock_data.csv", "raw_stock_data.csv"):
            if (root / old_name).is_file():
                _seed(root / old_name, stage / RAW)
                break
    for name in _FEATURE_FILES:
        relative = FEATURES / name
        original = published / relative
        target = stage / relative
        if name == "stock_basic.csv":
            _seed(original, target)
            if published == root:
                _seed(Path("data") / relative, target)
            continue
        if target.is_file():  # Resume a pending generation created by the CSV-only writer.
            original = target
        elif published == root and not tushare_cache.source_exists(original):
            original = Path("data") / relative
        tushare_cache.seed_partitions(original, target)
    return stage


def _prune(root, protect, *, pending_only=False):
    folder = root / RELEASES
    for path in folder.iterdir():
        if (
            path.name in protect
            or (pending_only and not path.name.startswith("pending-"))
            or path.is_symlink()
            or not path.is_dir()
            or not re.fullmatch(
                r"(?:[0-9a-f]{32}|pending-\d{4}-\d{2}-\d{2}-(?:initial|[0-9a-f]{32}))", path.name
            )
        ):
            continue
        # Preserve two generations explicitly, plus a grace period for in-flight readers.
        if time.time() - path.stat().st_mtime > 72 * 3600:
            shutil.rmtree(path)


def _load_pool(stage, pro, signal):
    from ranking_runtime.daily_market_inputs import load_daily_stock_pool

    return load_daily_stock_pool(stage / POOL, pro=pro, signal_date=signal)


def _download(root, stage, signal, token, pro):
    from ranking_runtime.daily_market_inputs import download_market_day

    pool = _load_pool(stage, pro, signal)
    return download_market_day(
        pro=pro, signal_date=signal, stock_pool=pool, feature_dir=stage / FEATURES,
        raw_path=stage / RAW, paper_path=stage / PAPER, source="shared_daily_update",
    )


def _validate_ranking(frame, report, *, prices, signal, prediction):
    audit = report.get("data_audit") or {}
    if (
        frame.empty
        or set(frame["date"].astype(str)) != {signal}
        or set(frame["prediction_for_date"].astype(str)) != {prediction}
        or len(frame) != len(prices)
        or set(frame["code"]) != prices
        or list(frame["rank"]) != list(range(1, len(frame) + 1))
        or not np.isfinite(pd.to_numeric(frame["model_score"], errors="coerce")).all()
        or audit.get("duplicate_keys") != 0
        or audit.get("end_date") != signal
    ):
        raise PublicationError("ranking_snapshot_incomplete_or_stale")


def _normalize_legacy_dates(conn, source):
    """Old imports use compact text dates. Canonicalize in the same publication transaction."""
    quote, ranking = [sql.Identifier(source, name) for name in ("market_data_daily", "model_prediction")]
    # Formatting the date parses it as a real calendar date and rejects e.g. 20260230.
    iso = sql.SQL("to_char(a.trade_date::date,'YYYY-MM-DD')")
    compact = sql.SQL("length(a.trade_date)=8 AND a.trade_date ~ '^[0-9]+$'")
    clashes = conn.execute(
        sql.SQL(
            "SELECT 1 FROM {} a JOIN {} b ON b.trade_date={} AND b.stock_code=a.stock_code WHERE {} LIMIT 1"
        ).format(quote, quote, iso, compact)
    ).fetchone()
    if clashes:
        raise PublicationError("ambiguous_legacy_market_price_dates")
    clashes = conn.execute(
        sql.SQL(
            "SELECT 1 FROM {} a JOIN {} b ON b.trade_date={} AND b.stock_code=a.stock_code "
            "AND b.source_kind=a.source_kind AND b.model_name=a.model_name "
            "WHERE {} AND a.source_kind='ranking' LIMIT 1"
        ).format(ranking, ranking, iso, compact)
    ).fetchone()
    if clashes:
        raise PublicationError("ambiguous_legacy_ranking_dates")
    conn.execute(sql.SQL("UPDATE {} a SET trade_date={} WHERE {}").format(quote, iso, compact))
    conn.execute(
        sql.SQL("UPDATE {} a SET trade_date={} WHERE {} AND a.source_kind='ranking'").format(
            ranking, iso, compact
        )
    )
    conn.execute(
        sql.SQL(
            "UPDATE {} SET prediction_for_date=to_char(prediction_for_date::date,'YYYY-MM-DD') "
            "WHERE source_kind='ranking' AND length(prediction_for_date)=8 AND prediction_for_date ~ '^[0-9]+$'"
        ).format(ranking)
    )


def _commit_rows(conn, source, root, stage, downloaded, signal, prediction, generation):
    from application.daily_market_factors import calculate_market_factors, persist_market_inputs
    from database.repositories import PredictionRepository
    from ranking_runtime import generate_active_ranking

    prices, quotes, frames = downloaded
    if not prices or prices != set(quotes["code"]):
        raise PublicationError("incomplete_target_price_universe")
    factor_store = RankingFactorStore(conn, source)
    inputs = persist_market_inputs(factor_store, signal, quotes, frames, stage / FEATURES, stage / RAW)
    stats, factor_rows = calculate_market_factors(factor_store, signal, prices, stage / FEATURES)
    context = read_market_context_rows(conn, sql.Identifier(source, "alpha158_daily"), signal, sorted(prices))
    if set(context["code"]) != prices:
        raise PublicationError("target_alpha158_context_incomplete")
    ranking, report = generate_active_ranking(
        signal_date=signal,
        prediction_date=prediction,
        feature_data=context,
        feature_dir=stage / FEATURES,
        candidate_codes=prices,
        factor_store=factor_store,
    )
    _validate_ranking(ranking, report, prices=prices, signal=signal, prediction=prediction)
    # Only replace the target date. Prior reports and rankings remain intact.
    conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(source)))
    if conn.execute(
        "SELECT 1 FROM model_prediction WHERE source_kind='ranking' AND trade_date=%s AND model_name<>%s LIMIT 1",
        (signal, str(ranking["model_name"].iloc[0])),
    ).fetchone():
        raise PublicationError("other_ranking_model_already_published_for_target")
    repo = PredictionRepository()
    rows = repo.replace_snapshot(
        ranking.astype(object).where(ranking.notna(), None).to_dict("records"), connection=conn
    )
    if len(rows) != len(prices):
        raise PublicationError("ranking_database_count_mismatch")
    table = sql.Identifier(PostgresSettings.from_env().app_schema, PUBLICATION)
    conn.execute(
        sql.SQL("""CREATE TABLE IF NOT EXISTS {} (
        singleton boolean PRIMARY KEY CHECK(singleton), generation text NOT NULL,
        source_schema text NOT NULL, signal_date date NOT NULL, published_at timestamptz NOT NULL DEFAULT now())""").format(
            table
        )
    )
    conn.execute(
        sql.SQL("""INSERT INTO {} (singleton,generation,source_schema,signal_date) VALUES (true,%s,%s,%s)
        ON CONFLICT(singleton) DO UPDATE SET generation=EXCLUDED.generation,source_schema=EXCLUDED.source_schema,
        signal_date=EXCLUDED.signal_date,published_at=now()""").format(table),
        (generation, source, signal),
    )
    _seal_files(stage, release_directory(root, generation))
    return {
        "status": "published",
        "signal_date": signal,
        "prediction_date": prediction,
        "ranking_rows": len(rows),
        "model_factor_rows": factor_rows,
        "download_date": signal,
        "quote_rows": inputs["quote_rows"],
        "ranking_raw_rows": inputs["ranking_inputs"],
        "alpha_quote_rows_read": stats["raw_quote_rows_read"],
        "factors_recalculated": stats["calculated_rows"],
    }


def _ensure_published_factors(conn, source, published, signal):
    """Upgrade a pre-materialization release without rewriting its published ranking."""
    from ranking_runtime import ACTIVE_MODEL_NAME, generate_active_ranking, prepare_active_ranking_factors
    from ranking_runtime.settings import load_active_model_manifest, ranking_feature_contract

    store = RankingFactorStore(conn, source)
    contract = ranking_feature_contract(load_active_model_manifest())
    result = {"status": "already_published", "signal_date": signal}
    if store.has_day(signal, contract):
        return result
    with conn.transaction():
        existing = conn.execute(sql.SQL("""SELECT stock_code, pred_score, pred_rank, prediction_for_date
            FROM {} WHERE trade_date=%s AND source_kind='ranking' AND model_name=%s""").format(
                sql.Identifier(source, "model_prediction")), (signal, ACTIVE_MODEL_NAME)).fetchall()
        targets = {r["prediction_for_date"] for r in existing}
        if len(targets) != 1:
            raise PublicationError("published_ranking_unavailable_for_factor_upgrade")
        prediction = targets.pop()
        codes = {r["stock_code"] for r in existing}
        settings = {"signal_date": signal, "feature_dir": published / FEATURES, "candidate_codes": codes}
        from database.ranking_raw_store import RankingRawStore

        RankingRawStore(conn, source).sync_day(signal, history_dir=published / FEATURES)
        count = prepare_active_ranking_factors(store=store, **settings)
        context = read_market_context_rows(conn, sql.Identifier(source, "alpha158_daily"), signal, sorted(codes))
        ranking, report = generate_active_ranking(
            prediction_date=prediction, feature_data=context, factor_store=store, **settings,
        )
        _validate_ranking(ranking, report, prices=codes, signal=signal, prediction=prediction)
        old = {r["stock_code"]: (r["pred_score"], r["pred_rank"]) for r in existing}
        if any(old[r.code] != (r.model_score, r.rank) for r in ranking.itertuples()):
            raise PublicationError("stored_factors_change_published_ranking")
    return {**result, "model_factor_rows": count, "existing_ranking_verified": True}


def _seal_files(stage: Path, destination: Path) -> None:
    """On deployment Linux, make file contents and the rename durable before the SQL commit."""

    def sync_directory(path):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    if os.name == "posix":
        for path, _, files in os.walk(stage, topdown=False):
            for name in files:
                with (Path(path) / name).open("rb") as stream:
                    os.fsync(stream.fileno())
            sync_directory(path)
    stage.rename(destination)
    if os.name == "posix":
        sync_directory(destination.parent)
        sync_directory(destination.parent.parent)


def publish(*, trade_date: str | None = None, check: bool = False) -> dict:
    if current_owner() or not shared_market_enabled():
        raise PublicationError("shared_maintenance_process_required")
    root = shared_data_root()
    if not root.is_dir():
        raise PublicationError("shared_market_data_directory_missing")
    token = _configured_publication_token()
    with get_connection(scoped=False) as conn:
        # Session lock survives intermediate commits while downloads are performed. Closing
        # the connection releases it, including on worker termination.
        conn.commit()  # get_connection configured search_path inside its initial transaction.
        conn.autocommit = True
        if (
            not check
            and not conn.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS acquired",
                ("shared-market-publication",),
            ).fetchone()["acquired"]
        ):
            raise PublicationError("shared_market_update_already_running")
        source = source_schema(conn)
        state = published_generation(conn)
        if state and state["source_schema"] != source:
            raise PublicationError("shared_market_source_changed")
        published = release_directory(root, state["generation"]) if state else root
        if state and not (published / RAW).is_file():
            raise PublicationError("published_market_files_missing")
        if check:
            from ranking_runtime.settings import validate_active_model_assets

            return {
                "status": "checked",
                "token_configured": bool(token),
                "shared_root_writable": os.access(root, os.W_OK),
                "raw_seed_present": any(
                    (published / name).is_file()
                    for name in (RAW, "train_raw_stock_data.csv", "raw_stock_data.csv")
                ),
                "pool_seed_present": (published / POOL).is_file(),
                "feature_seed_present": any(
                    tushare_cache.source_exists(base / FEATURES / "daily_basic.csv")
                    for base in (published, Path("data"))
                ),
                "model_ready": bool(validate_active_model_assets().get("ready")),
                "last_managed_signal_date": str(state["signal_date"]) if state else None,
            }
        if not token:
            raise PublicationError("shared_market_tushare_token_missing")
        from data_tushare import build_market_data_window, init_tushare_pro

        pro = init_tushare_pro(token)
        window = build_market_data_window(
            pro, now=datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
        )
        signal, prediction = window["expected_signal_date"], window["prediction_target_date"]
        if trade_date is not None and trade_date != signal:
            raise PublicationError("requested_date_is_not_latest_ready_trading_date")
        if state and state["signal_date"] == as_date(signal):
            return _ensure_published_factors(conn, source, published, signal)
        if state and state["signal_date"] > as_date(signal):
            raise PublicationError("publication_date_would_regress")
        stage = prepare_stage(root, published, signal, source)
        _prune(root, {stage.name}, pending_only=True)
        downloaded = _download(root, stage, signal, token, pro)
        from database.daily_quote_store import initialize_quote_schema

        initialize_quote_schema(conn, source)
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("shared-market-install",))
            if source_schema(conn) != source:
                raise PublicationError("shared_market_source_changed")
            if state is None:
                _normalize_legacy_dates(conn, source)
            latest = conn.execute(
                sql.SQL("SELECT max(trade_date) AS d FROM {} WHERE source_kind='ranking'").format(
                    sql.Identifier(source, "model_prediction")
                )
            ).fetchone()["d"]
            if latest and as_date(latest) > as_date(signal):
                raise PublicationError("model_ranking_ahead_of_target")
            generation = uuid4().hex
            result = _commit_rows(conn, source, root, stage, downloaded, signal, prediction, generation)
        try:
            _prune(root, {generation, published.name})
        except OSError:
            result["cleanup_pending"] = True
        return result
