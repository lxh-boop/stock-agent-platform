"""Resolve immutable market files from the generation committed with the shared DB rows."""

from __future__ import annotations

from pathlib import Path
import re

RELEASES = ".shared-market-releases"
RAW = Path("latest_raw_stock_data.csv")
PAPER = Path("paper_market_ohlc.csv")
FEATURES = Path("model_precision/tushare")
POOL = Path("csi300_stock_pool.csv")
PUBLICATION = "shared_market_publication"


def release_directory(root: Path, generation: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise ValueError("invalid_market_release_generation")
    directory = root / RELEASES / generation
    if not directory.resolve().is_relative_to(root.resolve()):
        raise ValueError("market_release_outside_shared_root")
    return directory


def published_generation(conn) -> dict | None:
    from psycopg import sql
    from database.postgres_config import PostgresSettings

    schema = PostgresSettings.from_env().app_schema
    table = sql.Identifier(schema, PUBLICATION)
    if not conn.execute("SELECT to_regclass(%s) AS name", (f"{schema}.{PUBLICATION}",)).fetchone()["name"]:
        return None
    return conn.execute(
        sql.SQL("SELECT generation, signal_date, source_schema FROM {} WHERE singleton").format(table)
    ).fetchone()


def published_path(root: Path, relative: Path) -> Path:
    if relative not in (RAW, PAPER, POOL) and relative != FEATURES and FEATURES not in relative.parents:
        return root / relative
    if not (root / RELEASES).is_dir():
        return root / relative
    from database.connection import get_connection

    with get_connection(scoped=False) as conn:
        state = published_generation(conn)
    if state is None:
        return root / relative
    return release_directory(root, state["generation"]) / relative
