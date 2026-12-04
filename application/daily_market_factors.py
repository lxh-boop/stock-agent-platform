"""Persist one market day, then calculate only that day's two factor sets."""
from pathlib import Path

from database.daily_quote_store import ensure_alpha_warmup, persist_daily_quotes
from database.ranking_raw_store import RankingRawStore
from factor_storage import refresh_daily_alpha158
import ranking_runtime


def persist_market_inputs(store, signal, quotes, frames, feature_dir, raw_path):
    """Import legacy warmup on first use. Subsequent writes contain only the target day."""
    conn, schema = store.conn, store.schema
    count = persist_daily_quotes(conn, schema, signal, quotes)
    migration = ensure_alpha_warmup(conn, schema, signal, set(quotes["code"]), legacy_raw_path=raw_path)
    raw = RankingRawStore(conn, schema).sync_day(signal, history_dir=Path(feature_dir), frames=frames)
    return {"quote_rows": count, "ranking_inputs": raw, **migration}


def calculate_market_factors(store, signal, prices, feature_dir):
    alpha = refresh_daily_alpha158(store.conn, store.schema, signal, prices)
    rows = ranking_runtime.prepare_active_ranking_factors(
        signal_date=signal, store=store, feature_dir=feature_dir, candidate_codes=prices,
    )
    return alpha, rows
