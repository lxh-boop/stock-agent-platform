"""Atomic administrator publication of shared prices, Alpha158, rankings and their files.

All public rows and the immutable generation pointer are committed together. Provider
downloads and resumable cache writes are confined to a private, unpublished directory.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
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
from database.alpha158_store import _Writer, read_market_context_rows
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
    for relative in (RAW, RAW.with_suffix(".alpha158-coverage.json"), RAW.with_suffix(".offsets.sqlite3"), PAPER, POOL):
        _seed(published / relative, stage / relative)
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


def _load_pool(stage: Path, token: str):
    from universe import (
        CSI300_POOL_CACHE_MAX_AGE_DAYS,
        load_cached_csi300_pool,
        read_csi300_from_tushare_index_weight,
    )

    path = stage / POOL
    if path.is_file() and time.time() - path.stat().st_mtime <= CSI300_POOL_CACHE_MAX_AGE_DAYS * 86400:
        try:
            return load_cached_csi300_pool(str(path))
        except (ValueError, KeyError, OSError):
            pass  # Recover an incomplete seed from the provider.
    return read_csi300_from_tushare_index_weight(
        token, cache_paths=(str(path), str(stage / "csi300_stock_pool.last_good.csv"))
    )


def _download(root, stage, signal, token, pro):
    from daily_incremental_update import merge_raw_data, normalize_raw_data
    from data_tushare import fetch_stock_pool_recent_daily_fast
    from factor_history_stream import sync_factor_history_streamed
    from portfolio.paper_market_data import merge_paper_market_ohlc
    from ranking_runtime.tushare_features import (
        _target_codes,
        refresh_ranker_features_for_date,
        summarize_feature_refresh_failure,
    )

    pool = _load_pool(stage, token)
    current_quotes = set()

    def fetch(**kwargs):
        frame = fetch_stock_pool_recent_daily_fast(**kwargs)
        adjustment = pd.to_numeric(frame.get("adj_factor", pd.Series(dtype=float)), errors="coerce")
        if len(adjustment) != len(frame) or not np.isfinite(adjustment).all() or not adjustment.gt(0).all():
            raise PublicationError("adjustment_factors_missing")
        if not frame.empty:
            current_quotes.update(frame.loc[pd.to_datetime(frame["date"]).eq(pd.Timestamp(signal)), "code"])
        return frame

    latest, _ = sync_factor_history_streamed(
        pro=pro,
        token=token,
        stock_pool=pool,
        as_of=signal,
        raw_path=stage / RAW,
        source_paths=[root / "train_raw_stock_data.csv", root / "raw_stock_data.csv"],
        fetcher=fetch,
        normalize=normalize_raw_data,
        merge=merge_raw_data,
        fetch_workers=1,
        indexed=True,
    )
    target = signal.replace("-", "")
    # Independently check the daily (OHLC) response against daily_basic, a separate
    # exchange-wide endpoint. Stock pool size alone cannot distinguish suspensions.
    basics = pro.daily_basic(trade_date=target, fields="ts_code,trade_date,close")
    prices = _verify_traded_universe(pool, target, basics, current_quotes, set(latest["code"]))
    feature_dir = stage / FEATURES
    report = refresh_ranker_features_for_date(
        token=token,
        signal_date=signal,
        stock_codes=set(pool),
        feature_dir=feature_dir,
        required_target_codes=prices,
    )
    if not report.get("ready"):
        raise PublicationError(summarize_feature_refresh_failure(report))
    # A cached trading date alone is insufficient: a partially returned cross-section
    # would otherwise be marked ready by the historic feature cache.
    for name in ("daily_basic.csv", "moneyflow.csv"):
        available = _target_codes(feature_dir / name, target)
        missing = prices - available
        if missing:
            raise PublicationError(f"target_feature_incomplete:{name}:{len(missing)}")
    merge_paper_market_ohlc(latest, source="shared_daily_update", cache_path=stage / PAPER)
    return prices


def _verify_traded_universe(pool, target, basics, current_quotes, merged_quotes):
    if basics is None or basics.empty or not {"ts_code", "trade_date", "close"}.issubset(basics.columns):
        raise PublicationError("target_traded_universe_unavailable")
    target_rows = basics.loc[basics["trade_date"].astype(str).eq(target)]
    codes = target_rows["ts_code"].astype(str).str[:6]
    target_rows = target_rows.loc[codes.isin(pool)]
    if not pd.to_numeric(target_rows["close"], errors="coerce").gt(0).all():
        raise PublicationError("target_traded_universe_invalid_prices")
    expected = set(target_rows["ts_code"].astype(str).str[:6])
    if not expected or current_quotes != expected or merged_quotes != expected:
        raise PublicationError("incomplete_target_price_universe")
    return expected


class _ReleaseFactorStore:
    def __init__(self, conn, schema):
        self.conn = conn
        self.table = sql.Identifier(schema, "alpha158_daily")
        self.state = sql.Identifier(schema, "alpha158_state")

    @contextmanager
    def update(self, as_of):
        yield _Writer(self.conn, self.table, self.state, as_of)


def _quotes_and_histories(conn, schema, path, signal):
    """Stream one stock into the database and factor calculator together."""
    from core.alpha158_contract import feature_version
    from factor_storage import StockQuoteWindow
    from raw_history_index import quote_windows

    table = sql.Identifier(schema, "market_data_daily")
    latest = conn.execute(sql.SQL("SELECT max(trade_date) AS d FROM {}").format(table)).fetchone()["d"]
    if latest and as_date(latest) > as_date(signal):
        raise PublicationError("market_prices_ahead_of_target")
    state = conn.execute(
        sql.SQL("SELECT latest_signal_date FROM {} WHERE feature_version=%s").format(sql.Identifier(schema, "alpha158_state")),
        (feature_version(),),
    ).fetchone()
    conn.execute(
        sql.SQL("CREATE TEMP TABLE shared_quote_stage (LIKE {} INCLUDING DEFAULTS) ON COMMIT DROP").format(
            table
        )
    )
    columns = "trade_date,stock_code,open,high,low,close,volume,amount,return_1d,turnover_rate"
    previous_signal = state['latest_signal_date'] if state and str(state['latest_signal_date']) == str(latest) else None
    for group, change in quote_windows(path, signal, previous_signal):
        # Pool changes and long gaps can introduce quotes far behind the last
        # release. Reconcile the snapshot when no trusted change index exists.
        cutoff = change or date.min
        frame = group.loc[
            group["date"].astype(str).ge(cutoff.isoformat()),
            ["date", "code", "open", "high", "low", "close", "volume", "amount", "pct_chg", "turnover"],
        ].copy()
        frame["pct_chg"] = pd.to_numeric(frame["pct_chg"], errors="coerce") / 100
        frame = frame.astype(object).where(frame.notna(), None)
        if len(frame):
            with conn.cursor().copy(f"COPY shared_quote_stage ({columns}) FROM STDIN") as sink:
                for row in frame.itertuples(index=False, name=None):
                    sink.write_row(row)
        yield StockQuoteWindow(group, change) if change else group
    fields = list(map(sql.Identifier, columns.split(",")[2:]))
    assignments = sql.SQL(", ").join(sql.SQL("{0}=EXCLUDED.{0}").format(c) for c in fields)
    previous = sql.SQL(", ").join(sql.SQL("published.{}").format(c) for c in fields)
    incoming = sql.SQL(", ").join(sql.SQL("EXCLUDED.{}").format(c) for c in fields)
    conn.execute(
        sql.SQL(
            "INSERT INTO {} AS published ({}) SELECT {} FROM shared_quote_stage WHERE true "
            "ON CONFLICT (trade_date,stock_code) DO UPDATE SET {}, updated_at=CURRENT_TIMESTAMP "
            "WHERE ({}) IS DISTINCT FROM ({})"
        ).format(table, sql.SQL(columns), sql.SQL(columns), assignments, previous, incoming)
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


def _commit_rows(conn, source, root, stage, prices, signal, prediction, generation):
    from database.repositories import PredictionRepository
    from factor_storage import refresh_alpha158_stocks
    from ranking_runtime import generate_active_ranking, prepare_active_ranking_factors

    store = _ReleaseFactorStore(conn, source)
    stats = refresh_alpha158_stocks(
        _quotes_and_histories(conn, source, stage / RAW, signal), as_of=signal, store=store
    )
    context = read_market_context_rows(conn, store.table, signal, sorted(prices))
    if set(context["code"]) != prices:
        raise PublicationError("target_alpha158_context_incomplete")
    factor_store = RankingFactorStore(conn, source)
    factor_rows = prepare_active_ranking_factors(
        signal_date=signal, store=factor_store, feature_dir=stage / FEATURES, candidate_codes=prices,
    )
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
        prices = _download(root, stage, signal, token, pro)
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("shared-market-install",))
            if source_schema(conn) != source:
                raise PublicationError("shared_market_source_changed")
            _normalize_legacy_dates(conn, source)
            latest = conn.execute(
                sql.SQL("SELECT max(trade_date) AS d FROM {} WHERE source_kind='ranking'").format(
                    sql.Identifier(source, "model_prediction")
                )
            ).fetchone()["d"]
            if latest and as_date(latest) > as_date(signal):
                raise PublicationError("model_ranking_ahead_of_target")
            generation = uuid4().hex
            result = _commit_rows(conn, source, root, stage, prices, signal, prediction, generation)
        try:
            _prune(root, {generation, published.name})
        except OSError:
            result["cleanup_pending"] = True
        return result
